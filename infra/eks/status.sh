#!/usr/bin/env bash
# 클러스터가 켜져 있는지, 켜진 지 얼마나 됐는지, 노드가 몇 대인지 본다. AWS에는 읽기 호출만 한다.
#   make eks-status
set -euo pipefail
# shellcheck source=infra/eks/common.sh
source "$(dirname "$0")/common.sh"

out="$(aws eks describe-cluster --region "$REGION" --name "$CLUSTER" \
  --query 'cluster.[status,createdAt]' --output text 2>&1)" || {
  if [[ "$out" == *ResourceNotFoundException* ]]; then
    echo "클러스터 ${CLUSTER} 없음(리전 ${REGION}). 남은 자원 확인: make eks-leftovers"
    exit 0
  fi
  echo "클러스터 상태를 읽지 못했다: ${out}" >&2
  exit 1
}
read -r status created <<<"$out"
s=$(( $(date +%s) - $(python3 -I -c 'import datetime,sys; print(int(datetime.datetime.fromisoformat(sys.argv[1]).timestamp()))' "$created") ))
echo "클러스터 ${CLUSTER}: ${status}, 생성 ${created}, 켜진 지 $(( s / 3600 ))시간 $(( s % 3600 / 60 ))분"
aws eks list-nodegroups --region "$REGION" --cluster-name "$CLUSTER" --query 'nodegroups' --output text \
  | tr '\t' '\n' | while read -r ng; do
    [[ -n "$ng" ]] || continue
    aws eks describe-nodegroup --region "$REGION" --cluster-name "$CLUSTER" --nodegroup-name "$ng" \
      --query 'nodegroup.[nodegroupName,status,scalingConfig.desiredSize,instanceTypes[0]]' --output text
  done
if [[ -f "$EKS_KUBECONFIG" ]]; then
  KUBECONFIG="$EKS_KUBECONFIG" kubectl get nodes -L node.kubernetes.io/instance-type || echo "노드 목록을 읽지 못했다."
fi
pid="$(cat "$STATE_DIR/watchdog.pid" 2>/dev/null || true)"
if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
  echo "켜짐 감시: 동작 중(pid ${pid}, 경고 기준 ${WARN_HOURS}시간)"
else
  echo "켜짐 감시: 꺼짐. 클러스터를 계속 쓸 거면 make eks-up을 다시 실행하면 감시가 다시 켜진다."
fi
if (( s >= WARN_HOURS * 3600 )); then
  echo "!! 경고 기준 ${WARN_HOURS}시간을 넘었다. 측정이 끝났으면 make eks-down"
fi
