#!/usr/bin/env bash
# 스레드 × CPU limit 격자. 칸마다 helm upgrade → 준비 대기 → 고정 동시성 부하 → grid.csv 한 줄.
# 전제: kubectl 컨텍스트가 측정 클러스터, kube-prometheus-stack 설치, 이미지가 ECR 또는 kind 노드에 있음.
#   IMAGE_REPO=<ecr-repo-uri> IMAGE_TAG=<tag> scripts/run_grid.sh
#   IMAGE_REPO=cpu-sllm-k8s IMAGE_TAG=kind EXTRA_VALUES=experiments/values-kind.yaml scripts/run_grid.sh
set -euo pipefail

: "${IMAGE_REPO:?이미지 저장소(ECR URI 또는 kind에 넣은 이미지 이름)를 IMAGE_REPO로 지정한다}"
: "${IMAGE_TAG:?이미지 태그를 IMAGE_TAG로 지정한다}"
NAMESPACE="${NAMESPACE:-llm}"
RELEASE="${RELEASE:-llm}"
DEPLOY="${RELEASE}-llama-server"
THREADS="${THREADS:-1 2 4 8}"
LIMITS="${LIMITS:-1 2 4}"
QOS="${QOS:-Guaranteed}"          # Guaranteed: requests=limits, Burstable: requests=REQUEST_CPU
REQUEST_CPU="${REQUEST_CPU:-500m}"
PARALLEL="${PARALLEL:-2}"
VUS="${VUS:-$PARALLEL}"
DURATION="${DURATION:-3m}"
PROM_URL="${PROM_URL:-http://localhost:9090}"
# 차트 기본값 위에 덧붙일 values 파일(공백 구분). kind에서는 experiments/values-kind.yaml을 준다.
EXTRA_VALUES="${EXTRA_VALUES:-}"
RUN_ID="${RUN_ID:-grid-$(date -u +%Y%m%dT%H%M%SZ)}"
OUT="results/${RUN_ID}"
# 수집기와 요약은 있는 CSV 뒤에 이어 쓴다. 이전 실행과 섞이지 않게 결과가 있는 폴더에는 돌리지 않는다.
if [[ -e "${OUT}/conditions.md" ]] || compgen -G "${OUT}/*.csv" >/dev/null; then
  echo "${OUT}에 이미 결과가 있다. 다른 RUN_ID를 쓰거나 폴더를 지운다." >&2
  exit 1
fi
mkdir -p "$OUT"
STARTED="$(date -u +%Y-%m-%dT%H:%M:%S)"

values=()
for f in $EXTRA_VALUES; do values+=(-f "$f"); done

cleanup() {
  if [[ -n "${PF_PID:-}" ]]; then
    kill "$PF_PID" 2>/dev/null || true
  fi
  # 부하가 실패해 스크립트가 중간에 끝나도 수집기가 남아 돌지 않게 한다.
  if [[ -n "${POLL_PID:-}" ]]; then
    kill "$POLL_PID" 2>/dev/null || true
  fi
}
trap cleanup EXIT

for t in $THREADS; do
  for l in $LIMITS; do
    req="$l"
    [[ "$QOS" == "Burstable" ]] && req="$REQUEST_CPU"
    cell="t${t}-l${l}"
    echo "== ${cell} (${QOS})"
    helm upgrade --install "$RELEASE" charts/llama-server -n "$NAMESPACE" --create-namespace \
      ${values[@]+"${values[@]}"} \
      --set image.repository="$IMAGE_REPO" --set image.tag="$IMAGE_TAG" \
      --set llama.threads="$t" --set llama.parallel="$PARALLEL" \
      --set resources.requests.cpu="$req" --set resources.limits.cpu="$l" \
      --set serviceMonitor.enabled=true --wait --timeout 10m
    # Helm 3의 --wait는 (replicas - maxUnavailable)개만 Ready여도 통과하므로 롤아웃을 한 번 더 확인한다.
    kubectl -n "$NAMESPACE" rollout status "deploy/${DEPLOY}" --timeout 10m
    if [[ ! -f "${OUT}/conditions.md" ]]; then
      scripts/run_conditions.sh "QOS=${QOS}" "THREADS=${THREADS}" "LIMITS=${LIMITS}" \
        "REQUEST_CPU=${REQUEST_CPU} (Burstable일 때만 적용)" "PARALLEL=${PARALLEL}" "VUS=${VUS}" \
        "DURATION=${DURATION}" "EXTRA_VALUES=${EXTRA_VALUES}" > "${OUT}/conditions.md"
    fi

    cleanup
    kubectl -n "$NAMESPACE" port-forward "svc/${DEPLOY}" 8080:8080 >/dev/null 2>&1 &
    PF_PID=$!
    sleep 3
    # 8080을 다른 프로세스가 쓰고 있으면 port-forward만 실패하고 부하는 그쪽으로 간다.
    if ! kill -0 "$PF_PID" 2>/dev/null; then
      echo "${cell}: port-forward가 붙지 못했다. 로컬 포트 8080을 다른 프로세스가 쓰는지 확인한다." >&2
      exit 1
    fi

    uv run sllmbench-collect poll --namespace "$NAMESPACE" --deployment "$DEPLOY" \
      --prom-url "$PROM_URL" --out "${OUT}/${cell}-cluster.csv" 2> "${OUT}/${cell}-collector.log" &
    POLL_PID=$!
    k6 run -q -e BASE_URL=http://localhost:8080 -e VUS="$VUS" -e DURATION="$DURATION" \
      -e SUMMARY_OUT="${OUT}/${cell}-k6-summary.json" \
      --out csv="${OUT}/${cell}-k6.csv" load/k6/constant.js
    # kill은 이미 끝난 프로세스에 실패한다. 수집기가 먼저 멈췄으면 남은 샘플만으로 요약하지 않는다.
    if ! kill "$POLL_PID" 2>/dev/null; then
      printf '\n- %s: 부하가 끝나기 전에 멈춘 기록: 수집기\n' "$cell" | tee -a "${OUT}/conditions.md" >&2
      cat "${OUT}/${cell}-collector.log" >&2
      exit 1
    fi
    wait "$POLL_PID" 2>/dev/null || true
    failed="$(grep -c '빈 값으로 기록' "${OUT}/${cell}-collector.log" || true)"
    if [[ "$failed" != 0 ]]; then
      printf '\n- %s: 답을 받지 못한 수집기 질의: %s건\n' "$cell" "$failed" | tee -a "${OUT}/conditions.md"
    fi
    empty="$(grep -c '빈 결과' "${OUT}/${cell}-collector.log" || true)"
    if [[ "$empty" != 0 ]]; then
      printf '\n- %s: Prometheus가 빈 결과를 준 질의: %s건(파드가 막 떠 지표가 없을 때도 생긴다)\n' "$cell" "$empty" \
        | tee -a "${OUT}/conditions.md"
    fi

    uv run sllmbench-collect summarize --threads "$t" --cpu-limit "$l" --qos "$QOS" \
      --cluster "${OUT}/${cell}-cluster.csv" --k6 "${OUT}/${cell}-k6.csv" --out "${OUT}/grid.csv"
  done
done

echo "결과: ${OUT}/grid.csv"
echo "리포트: uv run sllmbench-report --grid ${OUT}/grid.csv --conditions ${OUT}/conditions.md --out reports/${RUN_ID}"
echo "잠자기 기록(macOS): scripts/host_power.sh ${STARTED} $(date -u +%Y-%m-%dT%H:%M:%S) > reports/${RUN_ID}/host-power.txt"
