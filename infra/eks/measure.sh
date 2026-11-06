#!/usr/bin/env bash
# EKS에서 kind와 같은 다섯 실행을 같은 순서로 돌리고, 실행마다 reports/<run-id>/를 만든다.
#   make eks-measure
#   EXPERIMENTS="hpa hpa-steps20" make eks-measure     # 일부만 다시 돌릴 때
# 실험 스크립트(scripts/run_grid.sh, run_hpa.sh)와 입력값은 kind 측정과 같다. 다른 점은 README의 EKS 절에 적었다.
set -euo pipefail
# shellcheck source=infra/eks/common.sh
source "$(dirname "$0")/common.sh"
cd "$ROOT"

EXPERIMENTS="${EXPERIMENTS:-grid-guaranteed grid-burstable hpa grid-guaranteed-repeat hpa-steps20}"
PROM_PORT="${PROM_PORT:-19090}"
IMAGE_REPO="${IMAGE_REPO:-$(state_get IMAGE_REPO)}"
IMAGE_TAG="${IMAGE_TAG:-$(state_get IMAGE_TAG)}"
if [[ -z "$IMAGE_REPO" || -z "$IMAGE_TAG" ]]; then
  echo ".eks/state.env에 IMAGE_REPO·IMAGE_TAG가 없다. make eks-up을 먼저 끝낸다." >&2
  exit 1
fi
use_eks_kubeconfig
ACCOUNT_ID="$(account_id)"
# kind용 values 덧붙이기는 쓰지 않는다. 노드가 두 대라 차트 기본값(메모리 3Gi, maxSurge 1, HPA maxReplicas 4)이 그대로 들어간다.
export IMAGE_REPO IMAGE_TAG PROM_URL="http://localhost:${PROM_PORT}" EXTRA_VALUES="" NAMESPACE
elapsed_banner

cleanup() {
  stop_prom_port_forward
  echo
  elapsed_banner
  echo "클러스터는 아직 켜져 있다. 더 돌릴 것이 없으면 make eks-down"
}
trap cleanup EXIT

# 격자 부하는 이 맥의 k6가 port-forward로 보낸다. 맥이 잠들면 k6와 port-forward가 함께 멈춘다.
if [[ "$(uname -s)" == Darwin ]]; then
  caffeinate -dims -w $$ &
fi
start_prom_port_forward "$PROM_PORT"

run() {
  local name="$1" kind="$2"
  shift 2
  local run_id
  run_id="eks-${name}-$(date -u +%Y%m%dT%H%MZ)"
  local out="results/${run_id}" rep="reports/${run_id}"
  local start end
  start="$(date -u +%Y-%m-%dT%H:%M:%S)"
  echo "== ${run_id} 시작 ${start}Z"
  mkdir -p "$out"
  env RUN_ID="$run_id" "$@" 2>&1 | tee "${out}/run.log"
  end="$(date -u +%Y-%m-%dT%H:%M:%S)"
  # 실행 조건에는 ECR 주소(계정 ID 포함)가 찍힌다. 리포트에 들어가기 전에 가린다.
  mask_account_id "$ACCOUNT_ID" "${out}/conditions.md"
  if [[ "$kind" == grid ]]; then
    uv run sllmbench-report --grid "${out}/grid.csv" --conditions "${out}/conditions.md" --out "$rep"
  else
    uv run sllmbench-report --timeline "${out}/timeline.csv" --steps "${out}/steps.csv" \
      --scale "${out}/scale.csv" --conditions "${out}/conditions.md" --out "$rep"
  fi
  if [[ "$(uname -s)" == Darwin ]]; then
    scripts/host_power.sh "$start" "$end" > "${rep}/host-power.txt"
  fi
  if grep -rq "$ACCOUNT_ID" "$rep"; then
    echo "${rep}에 계정 ID가 남아 있다. 커밋하기 전에 확인한다." >&2
    exit 1
  fi
  echo "== ${run_id} 끝 ${end}Z → ${rep}/REPORT.md"
  elapsed_banner
}

for e in $EXPERIMENTS; do
  case "$e" in
    grid-guaranteed) run "$e" grid env QOS=Guaranteed scripts/run_grid.sh ;;
    grid-burstable) run "$e" grid env QOS=Burstable scripts/run_grid.sh ;;
    hpa) run "$e" hpa scripts/run_hpa.sh ;;
    grid-guaranteed-repeat) run "$e" grid env QOS=Guaranteed THREADS="2 4" LIMITS="2 4" scripts/run_grid.sh ;;
    hpa-steps20) run "$e" hpa env STEPS=20,40,60,80 scripts/run_hpa.sh ;;
    *)
      echo "모르는 실험: ${e}" >&2
      exit 1
      ;;
  esac
done
echo "측정 끝. reports/eks-*/REPORT.md를 확인하고, 같은 날 make eks-down"
