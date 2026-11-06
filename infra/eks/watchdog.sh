#!/usr/bin/env bash
# make eks-up이 백그라운드로 띄우는 켜짐 감시. 클러스터가 켜진 지 WARN_HOURS(기본 4)가 지나면
# 30분마다 macOS 알림을 띄우고 .eks/watchdog.log에 남긴다. 측정 도중일 수 있어 클러스터를 지우지는 않는다.
# make eks-down이 .eks/state.env를 지우면 끝난다. 맥을 재부팅하면 감시도 끝나므로 make eks-status로 확인한다.
set -euo pipefail
# shellcheck source=infra/eks/common.sh
source "$(dirname "$0")/common.sh"

INTERVAL="${WATCHDOG_INTERVAL:-60}"
REPEAT="${WATCHDOG_REPEAT:-1800}"
last=0

notify() {
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $1"
  if [[ "$(uname -s)" == Darwin ]]; then
    osascript -e "display notification \"$1\" with title \"cpu-sllm-k8s EKS\" sound name \"Basso\"" >/dev/null 2>&1 || true
  fi
}

while [[ -f "$STATE_FILE" ]]; do
  s="$(elapsed_seconds)"
  now="$(date +%s)"
  if [[ -n "$s" ]] && (( s >= WARN_HOURS * 3600 && now - last >= REPEAT )); then
    notify "클러스터(${CLUSTER})가 켜진 지 $(( s / 3600 ))시간 $(( s % 3600 / 60 ))분. 측정이 끝났으면 make eks-down"
    last="$now"
  fi
  sleep "$INTERVAL"
done
echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) state.env가 없어 감시를 끝낸다."
