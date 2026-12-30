#!/usr/bin/env bash
# EKS 클러스터를 만들기 전에 확인할 것을 모두 확인한다. 하나라도 실패하면 0이 아닌 값으로 끝나고, make eks-up이 멈춘다.
# AWS에는 읽기 호출만 한다(자원을 만들지 않는다).
#   make eks-preflight
set -euo pipefail
# shellcheck source=infra/eks/common.sh
source "$(dirname "$0")/common.sh"
cd "$ROOT"

FAILED=0
ok() { echo "  [통과] $*"; }
warn() { echo "  [주의] $*"; }
fail() {
  echo "  [실패] $*"
  FAILED=1
}

minor_of() { sed -E 's/^v?([0-9]+)\.([0-9]+).*/\1 \2/'; }

echo "설정: 리전 ${REGION}, 클러스터 ${CLUSTER}, Kubernetes ${K8S_MINOR}, 노드 ${INSTANCE_TYPE} 최대 ${NODE_MAX}대 (infra/eksctl/cluster.yaml)"
elapsed_banner

echo "1. 로컬 도구"
for c in aws eksctl kubectl helm k6 uv gh python3 curl lsof; do
  if command -v "$c" >/dev/null; then ok "$c"; else fail "$c 없음"; fi
done
if command -v aws >/dev/null; then
  v="$(aws --version 2>&1)"
  if [[ "$v" == aws-cli/2.* ]]; then ok "$v"; else fail "aws CLI v2가 필요하다: $v"; fi
fi
if command -v eksctl >/dev/null; then ok "eksctl $(eksctl version)"; fi
if command -v kubectl >/dev/null; then
  read -r cmaj cmin < <(kubectl version --client -o json | python3 -I -c 'import json,sys; print(json.load(sys.stdin)["clientVersion"]["gitVersion"])' | minor_of)
  read -r smaj smin < <(echo "$K8S_MINOR" | minor_of)
  skew=$(( cmin > smin ? cmin - smin : smin - cmin ))
  if [[ "$cmaj" == "$smaj" ]] && (( skew <= 1 )); then
    ok "kubectl ${cmaj}.${cmin} (서버 ${K8S_MINOR})"
  else
    warn "kubectl ${cmaj}.${cmin}는 서버 ${K8S_MINOR}와 마이너 버전이 ${skew} 차이 난다. 지원 범위는 ±1이다. 실험 명령(get·apply·port-forward·exec)이 실패하면 kubectl ${K8S_MINOR}를 받아 PATH 앞에 둔다."
  fi
fi
if command -v helm >/dev/null; then ok "helm $(helm version --template '{{.Version}}')"; fi
if uv run --frozen sllmbench-report --help >/dev/null 2>&1; then ok "sllmbench-report (uv)"; else fail "uv sync를 먼저 실행한다"; fi
if [[ "$(uname -s)" == Darwin ]]; then
  if pmset -g batt | grep -q "AC Power"; then ok "전원 어댑터 연결"; else warn "배터리로 돌고 있다. 측정은 몇 시간 걸린다."; fi
fi
for p in 8080 19090; do
  if lsof -nP -iTCP:"$p" -sTCP:LISTEN >/dev/null 2>&1; then fail "로컬 포트 ${p}를 이미 쓰고 있다(격자 port-forward 8080, Prometheus 19090)"; else ok "로컬 포트 ${p} 비어 있음"; fi
done

echo "2. AWS 자격 증명과 리전"
if ! ACCOUNT_ID="$(account_id 2>/dev/null)"; then
  fail "aws sts get-caller-identity 실패. aws configure 또는 aws sso login 뒤 다시 실행한다."
  echo "자격 증명 없이는 나머지를 확인할 수 없어 여기서 멈춘다."
  exit 1
fi
arn="$(aws sts get-caller-identity --query Arn --output text)"
ok "자격 증명: ${arn//${ACCOUNT_ID}/<account-id>}"
if [[ "$arn" == *:root ]]; then warn "루트 사용자 자격 증명이다. 관리자 권한 IAM 사용자나 SSO 역할을 권한다."; fi
optin="$(aws ec2 describe-regions --region "$REGION" --region-names "$REGION" --query 'Regions[0].OptInStatus' --output text 2>/dev/null || echo error)"
case "$optin" in
  opt-in-not-required | opted-in) ok "리전 ${REGION} 사용 가능 (${optin})" ;;
  *) fail "리전 ${REGION} 상태: ${optin}" ;;
esac

echo "3. 노드 타입과 vCPU 한도"
azs="$(aws ec2 describe-instance-type-offerings --region "$REGION" --location-type availability-zone \
  --filters "Name=instance-type,Values=${INSTANCE_TYPE}" --query 'InstanceTypeOfferings[].Location' --output text 2>/dev/null | tr '\t' ' ' || true)"
naz="$(wc -w <<<"$azs" | tr -d ' ')"
if (( naz >= 2 )); then ok "${INSTANCE_TYPE} 제공 영역: ${azs}"; else fail "${INSTANCE_TYPE}를 제공하는 영역이 ${naz}개다(EKS는 2개 이상 필요): ${azs}"; fi
vcpu="$(aws ec2 describe-instance-types --region "$REGION" --instance-types "$INSTANCE_TYPE" \
  --query 'InstanceTypes[0].VCpuInfo.DefaultVCpus' --output text 2>/dev/null || true)"
[[ "$vcpu" =~ ^[0-9]+$ ]] || vcpu=0
need=$(( vcpu * NODE_MAX ))
# Running On-Demand Standard (A, C, D, H, I, M, R, T, Z) instances
quota="$(aws service-quotas get-service-quota --region "$REGION" --service-code ec2 --quota-code L-1216C47A \
  --query 'Quota.Value' --output text 2>/dev/null || true)"
# 이 클러스터의 노드는 필요한 양(최대 노드 수)에 이미 들어 있어 사용량에서 뺀다. 빼지 않으면 eks-up을 다시 돌릴 때 막힌다.
if (( need == 0 )); then
  fail "${INSTANCE_TYPE}의 vCPU 수를 읽지 못해 한도와 견줄 수 없다"
elif [[ -z "$quota" || "$quota" == None ]]; then
  fail "vCPU 한도(L-1216C47A)를 읽지 못했다. 콘솔 Service Quotas > Amazon EC2 > 'Running On-Demand Standard (A, C, D, H, I, M, R, T, Z) instances'에서 ${need} 이상인지 확인한다."
elif ! instances="$(aws ec2 describe-instances --region "$REGION" --filters Name=instance-state-name,Values=pending,running \
  --query "Reservations[].Instances[].[InstanceType, Tags[?Key=='eks:cluster-name'].Value | [0]]" --output text 2>&1)"; then
  fail "실행 중인 인스턴스를 읽지 못해 사용 중인 vCPU를 알 수 없다: ${instances}"
else
  # 같은 한도를 쓰는 표준 계열(A·C·D·H·I·M·R·T·Z) 인스턴스의 vCPU를 인스턴스 타입 기본값으로 더한다.
  used=0
  while read -r n t; do
    [[ -n "${t:-}" && "$t" =~ ^[acdhimrtz] ]] || continue
    v="$(aws ec2 describe-instance-types --region "$REGION" --instance-types "$t" --query 'InstanceTypes[0].VCpuInfo.DefaultVCpus' --output text)"
    used=$(( used + n * v ))
  done < <(awk -F'\t' -v own="$CLUSTER" 'NF && $2 != own {print $1}' <<<"$instances" | sort | uniq -c)
  quota="${quota%.*}"
  if (( quota - used >= need )); then
    ok "vCPU 한도 ${quota}, 사용 중 ${used}, 필요 ${need} (${INSTANCE_TYPE} ${vcpu} vCPU × ${NODE_MAX}대)"
  else
    fail "vCPU 한도 ${quota}, 사용 중 ${used}로 필요한 ${need}를 채우지 못한다. Service Quotas에서 L-1216C47A 증가를 요청한다."
  fi
fi

echo "4. EKS 버전과 애드온"
vstatus="$(aws eks describe-cluster-versions --region "$REGION" --cluster-versions "$K8S_MINOR" \
  --query 'clusterVersions[0].versionStatus' --output text 2>/dev/null || echo error)"
if [[ "$vstatus" == STANDARD_SUPPORT ]]; then
  ok "EKS ${K8S_MINOR}: 표준 지원"
else
  fail "EKS ${K8S_MINOR} 상태: ${vstatus}. 연장 지원이면 컨트롤 플레인 단가가 달라진다(infra/COST.md). cluster.yaml의 version을 표준 지원 버전으로 바꾼다."
fi
ms="$(aws eks describe-addon-versions --region "$REGION" --addon-name metrics-server --kubernetes-version "$K8S_MINOR" \
  --query 'addons[0].addonVersions[0].addonVersion' --output text 2>/dev/null || true)"
if [[ -n "$ms" && "$ms" != None ]]; then ok "metrics-server 애드온 ${ms}"; else fail "EKS ${K8S_MINOR}용 metrics-server 애드온을 찾지 못했다"; fi
if out="$(aws eks describe-cluster --region "$REGION" --name "$CLUSTER" 2>&1)"; then
  warn "클러스터(${CLUSTER})가 이미 있다. make eks-up은 새로 만들지 않고 이어서 쓴다."
elif [[ "$out" != *ResourceNotFoundException* ]]; then
  fail "클러스터 상태를 읽지 못했다: ${out}"
fi

echo "5. 예산 알림"
budgets="$(aws budgets describe-budgets --region us-east-1 --account-id "$ACCOUNT_ID" --query 'Budgets[].BudgetName' --output text 2>/dev/null || true)"
with_alert=""
for b in $budgets; do
  n="$(aws budgets describe-notifications-for-budget --region us-east-1 --account-id "$ACCOUNT_ID" --budget-name "$b" \
    --query 'length(Notifications)' --output text 2>/dev/null || echo 0)"
  if (( n > 0 )); then with_alert+="${b} "; fi
done
if [[ -n "$with_alert" ]]; then
  ok "알림이 걸린 예산: ${with_alert}"
else
  fail "알림이 걸린 AWS Budgets 예산이 없다(예산 이름에 공백이 있으면 이 검사가 놓친다). 만드는 방법은 infra/COST.md의 '예산 알림'에 있다."
fi

echo "6. GitHub (이미지 빌드·ECR 푸시는 deploy.yml이 한다)"
if [[ "$(gh api "repos/${GITHUB_REPO}" --jq .permissions.admin 2>/dev/null)" == true ]]; then
  ok "gh 계정이 ${GITHUB_REPO} 관리자다(secret·variable 등록 가능)"
else
  fail "gh 활성 계정에 ${GITHUB_REPO} 관리자 권한이 없다. gh auth status로 계정을 보고 gh auth switch -u ${GITHUB_REPO%%/*}로 바꾼다."
fi
if gh api "repos/${GITHUB_REPO}/contents/.github/workflows/deploy.yml?ref=main" >/dev/null 2>&1; then
  ok "main 브랜치에 deploy.yml 있음"
else
  fail "main 브랜치에서 .github/workflows/deploy.yml을 찾지 못했다"
fi

echo "7. eksctl dry-run (설정 검증, 아무것도 만들지 않는다)"
mkdir -p "$STATE_DIR"
if eksctl create cluster -f "$CLUSTER_CONFIG" --dry-run > "$STATE_DIR/dryrun.yaml" 2> "$STATE_DIR/dryrun.err"; then
  ok "eksctl dry-run 통과. 펼친 설정: .eks/dryrun.yaml (영역 $(sed -n '/^availabilityZones:/,/^[a-z]/p' "$STATE_DIR/dryrun.yaml" | grep -c '^- ')개)"
else
  fail "eksctl dry-run 실패: $(tail -3 "$STATE_DIR/dryrun.err")"
fi

echo "8. 비용 메모"
if grep -q '확인 전' infra/COST.md; then
  warn "infra/COST.md에 '확인 전' 칸이 남아 있다. 단가를 채운 뒤 예산 금액과 맞춘다."
else
  ok "infra/COST.md 단가 칸이 채워져 있다(확인 날짜를 보고 오래됐으면 다시 확인한다)"
fi

echo
if (( FAILED )); then
  echo "사전 점검 실패. 위 [실패] 항목을 고친 뒤 다시 실행한다."
  exit 1
fi
echo "사전 점검 통과. 다음: make eks-up"
