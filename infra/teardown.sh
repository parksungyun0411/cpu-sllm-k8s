#!/usr/bin/env bash
# 측정이 끝난 날 클러스터와 과금 자원을 지우고, 남은 자원이 없는지 확인한다.
# 기본은 클러스터만 지우고, --all을 주면 ECR 저장소(이미지 포함)와 GitHub 배포 역할도 지운다.
#   make eks-down        (= infra/teardown.sh)
#   make eks-down-all    (= infra/teardown.sh --all)
# 남은 자원 확인(infra/eks/leftovers.sh)에서 하나라도 나오면 0이 아닌 값으로 끝난다.
set -euo pipefail
# shellcheck source=infra/eks/common.sh
source "$(dirname "$0")/eks/common.sh"

# 자격 증명이 만료된 상태에서 "클러스터 없음"으로 잘못 읽고 건너뛰지 않게, 자격 증명부터 확인한다.
if ! aws sts get-caller-identity >/dev/null; then
  echo "AWS 자격 증명을 확인하지 못했다. 클러스터가 켜져 있을 수 있다. 다시 로그인한 뒤 실행한다." >&2
  exit 1
fi
elapsed_banner

if out="$(aws eks describe-cluster --region "$REGION" --name "$CLUSTER" --query cluster.status --output text 2>&1)"; then
  echo "클러스터 ${CLUSTER} (${out})를 지운다."
  # 사용자의 kubeconfig(kind 등)를 건드리지 않게 임시 kubeconfig로 이 클러스터에만 붙는다.
  KUBECONFIG="$(mktemp)"
  export KUBECONFIG
  trap 'rm -f "$KUBECONFIG"' EXIT
  if aws eks update-kubeconfig --region "$REGION" --name "$CLUSTER" --kubeconfig "$KUBECONFIG" --alias "$CONTEXT_ALIAS" >/dev/null \
    && kubectl get --raw /readyz >/dev/null 2>&1; then
    # LoadBalancer 서비스나 PVC가 남아 있으면 ELB·EBS가 클러스터 삭제 뒤에도 남는다. 먼저 정리한다.
    helm uninstall llm -n "$NAMESPACE" --wait 2>/dev/null || true
    helm uninstall kps -n monitoring --wait 2>/dev/null || true
    lbs="$(kubectl get svc -A -o jsonpath='{range .items[?(@.spec.type=="LoadBalancer")]}{.metadata.namespace} {.metadata.name}{"\n"}{end}' 2>/dev/null || true)"
    while read -r ns name; do
      if [[ -n "${name:-}" ]]; then kubectl -n "$ns" delete svc "$name" --wait=true || true; fi
    done <<<"$lbs"
    kubectl delete pvc --all -A --ignore-not-found --wait=true || true
  else
    echo "API 서버에 붙지 못해 쿠버네티스 쪽 정리를 건너뛴다. 남은 로드밸런서·볼륨은 아래 확인에서 본다."
  fi
  eksctl delete cluster --region "$REGION" --name "$CLUSTER" --wait
elif [[ "$out" == *ResourceNotFoundException* ]]; then
  echo "클러스터(${CLUSTER})가 없다. 삭제를 건너뛴다."
else
  echo "클러스터 상태를 읽지 못했다: ${out}" >&2
  exit 1
fi

if [[ "${1:-}" == "--all" ]]; then
  aws ecr delete-repository --region "$REGION" --repository-name "$ECR_REPO" --force >/dev/null 2>&1 || true
  aws iam delete-role-policy --role-name "$ROLE_NAME" --policy-name deploy 2>/dev/null || true
  aws iam delete-role --role-name "$ROLE_NAME" 2>/dev/null || true
  echo "ECR 저장소(${ECR_REPO})와 IAM 역할(${ROLE_NAME})을 지웠다."
  echo "GitHub OIDC 공급자(token.actions.githubusercontent.com)는 다른 저장소가 쓸 수 있어 남긴다(과금 없음)."
  echo "GitHub 저장소의 secret AWS_ROLE_ARN도 남는다: gh secret delete AWS_ROLE_ARN --repo ${GITHUB_REPO}"
fi

# 클러스터가 없어졌으니 켜짐 감시와 로컬 접속 정보를 정리한다.
pid="$(cat "$STATE_DIR/watchdog.pid" 2>/dev/null || true)"
if [[ -n "$pid" ]]; then kill "$pid" 2>/dev/null || true; fi
rm -f "$STATE_FILE" "$EKS_KUBECONFIG" "$STATE_DIR/watchdog.pid"

"$ROOT/infra/eks/leftovers.sh"
