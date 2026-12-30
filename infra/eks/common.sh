# infra/eks/*.sh와 infra/teardown.sh가 source로 읽는 공통 설정과 함수. 혼자 실행하지 않는다.
# 리전과 클러스터 이름은 infra/eksctl/cluster.yaml 한 곳에서 읽어, 스크립트마다 값이 달라지지 않게 한다.
# shellcheck shell=bash
# 여기서 정한 변수는 이 파일을 source하는 스크립트가 쓴다.
# shellcheck disable=SC2034

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CLUSTER_CONFIG="$ROOT/infra/eksctl/cluster.yaml"

REGION="$(sed -n 's/^  region: *//p' "$CLUSTER_CONFIG" | head -1)"
CLUSTER="$(sed -n 's/^  name: *//p' "$CLUSTER_CONFIG" | head -1)"
K8S_MINOR="$(sed -n 's/^  version: *"\{0,1\}\([0-9.]*\)"\{0,1\}/\1/p' "$CLUSTER_CONFIG" | head -1)"
INSTANCE_TYPE="$(sed -n 's/^ *instanceType: *//p' "$CLUSTER_CONFIG" | head -1)"
NODE_MAX="$(sed -n 's/^ *maxSize: *//p' "$CLUSTER_CONFIG" | head -1)"

ECR_REPO="${ECR_REPOSITORY:-cpu-sllm-k8s}"
ROLE_NAME="${ROLE_NAME:-cpu-sllm-k8s-github-deploy}"
NAMESPACE="${NAMESPACE:-llm}"
GITHUB_REPO="${GITHUB_REPO:-parksungyun0411/cpu-sllm-k8s}"
# kind 측정과 같은 kube-prometheus-stack 차트 버전
KPS_VERSION="${KPS_VERSION:-92.3.1}"
# 클러스터가 켜진 지 이 시간이 지나면 경고한다. 다섯 실행이 kind에서 약 2시간 20분 걸렸다.
WARN_HOURS="${WARN_HOURS:-4}"

STATE_DIR="$ROOT/.eks"
STATE_FILE="$STATE_DIR/state.env"
EKS_KUBECONFIG="$STATE_DIR/kubeconfig"
# 컨텍스트 이름에 계정 ID나 IAM 사용자 이름이 들어가지 않게 별칭을 쓴다(run_conditions.sh가 리포트에 남긴다).
CONTEXT_ALIAS="eks-${CLUSTER}"

# 하위 스크립트(setup-github-oidc.sh 등)도 같은 값을 쓰게 내보낸다.
export AWS_REGION="$REGION" EKS_CLUSTER_NAME="$CLUSTER" ECR_REPOSITORY="$ECR_REPO" \
  ROLE_NAME NAMESPACE GITHUB_REPO AWS_PAGER=""

state_get() {
  [[ -f "$STATE_FILE" ]] || return 0
  sed -n "s/^$1=//p" "$STATE_FILE" | tail -1
}

state_set() {
  mkdir -p "$STATE_DIR"
  touch "$STATE_FILE"
  local tmp
  tmp="$(mktemp)"
  grep -v "^$1=" "$STATE_FILE" > "$tmp" || true
  echo "$1=$2" >> "$tmp"
  mv "$tmp" "$STATE_FILE"
}

# 클러스터가 켜진 시간(초). 기록이 없으면 빈 값.
elapsed_seconds() {
  local created
  created="$(state_get CREATED_AT)"
  [[ -n "$created" ]] || return 0
  echo $(( $(date +%s) - created ))
}

elapsed_banner() {
  local s
  s="$(elapsed_seconds)"
  [[ -n "$s" ]] || return 0
  local h=$(( s / 3600 )) m=$(( s % 3600 / 60 ))
  if (( s >= WARN_HOURS * 3600 )); then
    printf '\a'
    echo "!! EKS 클러스터(${CLUSTER})가 켜진 지 ${h}시간 ${m}분이다(경고 기준 ${WARN_HOURS}시간). 측정이 끝났으면 make eks-down"
  else
    echo "-- EKS 클러스터(${CLUSTER})가 켜진 지 ${h}시간 ${m}분. 정리는 make eks-down"
  fi
}

# kubectl·helm이 이 클러스터만 보게 한다. kind 컨텍스트에 잘못 배포하거나 지우는 일을 막는다.
use_eks_kubeconfig() {
  if [[ ! -f "$EKS_KUBECONFIG" ]]; then
    echo "${EKS_KUBECONFIG}가 없다. make eks-up으로 클러스터를 만들거나 다음으로 다시 만든다:" >&2
    echo "  aws eks update-kubeconfig --region ${REGION} --name ${CLUSTER} --kubeconfig ${EKS_KUBECONFIG} --alias ${CONTEXT_ALIAS}" >&2
    return 1
  fi
  export KUBECONFIG="$EKS_KUBECONFIG"
  local server
  server="$(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}')"
  if [[ "$server" != *.eks.amazonaws.com ]]; then
    echo "kubeconfig의 API 서버(${server})가 EKS가 아니다. 멈춘다." >&2
    return 1
  fi
}

account_id() {
  aws sts get-caller-identity --query Account --output text
}

# 파일 안의 계정 ID를 <account-id>로 바꾼다. ECR 주소가 실행 조건에 찍히기 때문이다.
mask_account_id() {
  local id="$1" f tmp
  shift
  for f in "$@"; do
    [[ -f "$f" ]] || continue
    tmp="$(mktemp)"
    sed "s/${id}/<account-id>/g" "$f" > "$tmp"
    mv "$tmp" "$f"
  done
}

# Prometheus를 로컬 포트로 연다. 몇 시간 이어지는 실험 중에 port-forward가 끊겨도 다시 붙는다.
# PROM_PF_FLAG 파일을 지우면 반복이 끝난다(stop_prom_port_forward).
start_prom_port_forward() {
  local port="$1" svc="${PROM_SERVICE:-kps-kube-prometheus-stack-prometheus}"
  # 다른 Prometheus가 이 포트에서 답하면 port-forward가 실패해도 준비된 것으로 보인다.
  if curl -fsS "http://localhost:${port}/-/ready" >/dev/null 2>&1; then
    echo "localhost:${port}에서 이미 다른 Prometheus가 응답한다. 끄거나 PROM_PORT를 바꾼다." >&2
    return 1
  fi
  PROM_PF_FLAG="$(mktemp)"
  (
    while [[ -f "$PROM_PF_FLAG" ]]; do
      kubectl -n monitoring port-forward "svc/${svc}" "${port}:9090" >/dev/null 2>&1 || true
      sleep 2
    done
  ) 2>/dev/null &
  PROM_PF_LOOP=$!
  disown "$PROM_PF_LOOP"
  local deadline=$(( $(date +%s) + 120 ))
  until curl -fsS "http://localhost:${port}/-/ready" >/dev/null 2>&1; do
    if (( $(date +%s) > deadline )); then
      echo "2분 안에 Prometheus(localhost:${port})가 응답하지 않았다." >&2
      return 1
    fi
    sleep 3
  done
  # 수집기가 읽는 cAdvisor CFS 지표가 들어오는지 먼저 본다.
  local n
  n="$(curl -fsS "http://localhost:${port}/api/v1/query" --data-urlencode 'query=count(container_cpu_cfs_periods_total)' \
    | python3 -I -c 'import json,sys; r=json.load(sys.stdin)["data"]["result"]; print(r[0]["value"][1] if r else 0)')"
  if [[ "$n" == 0 ]]; then
    echo "Prometheus에 container_cpu_cfs_periods_total이 없다. kubelet cAdvisor 수집을 확인한다." >&2
    return 1
  fi
  echo "Prometheus 준비: http://localhost:${port} (container_cpu_cfs_periods_total 시계열 ${n}개)"
}

stop_prom_port_forward() {
  [[ -n "${PROM_PF_FLAG:-}" ]] && rm -f "$PROM_PF_FLAG"
  if [[ -n "${PROM_PF_LOOP:-}" ]]; then
    pkill -P "$PROM_PF_LOOP" 2>/dev/null || true
    kill "$PROM_PF_LOOP" 2>/dev/null || true
  fi
}
