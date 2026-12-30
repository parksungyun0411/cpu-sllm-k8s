#!/usr/bin/env bash
# 측정 환경을 EKS에 만든다: 클러스터 → GitHub OIDC 역할·ECR·접근 항목 → kube-prometheus-stack → 이미지 빌드·ECR 푸시.
# 이 스크립트가 끝나는 순간부터 과금이 이어진다. 끝나면 make eks-measure, 그다음 make eks-down.
#   make eks-up   (make가 먼저 make eks-preflight를 돈다)
# 중간에 실패하면 같은 명령으로 다시 실행한다. 이미 있는 클러스터·역할·이미지는 다시 만들지 않는다.
set -euo pipefail
# shellcheck source=infra/eks/common.sh
source "$(dirname "$0")/common.sh"
cd "$ROOT"
mkdir -p "$STATE_DIR"

start_watchdog() {
  local pid
  pid="$(cat "$STATE_DIR/watchdog.pid" 2>/dev/null || true)"
  if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
    return 0
  fi
  nohup "$ROOT/infra/eks/watchdog.sh" >> "$STATE_DIR/watchdog.log" 2>&1 &
  echo $! > "$STATE_DIR/watchdog.pid"
  echo "켜짐 감시 시작(pid $!): ${WARN_HOURS}시간이 지나면 30분마다 알린다. 기록: .eks/watchdog.log"
}

echo "== 1. EKS 클러스터"
if ! status="$(aws eks describe-cluster --region "$REGION" --name "$CLUSTER" --query cluster.status --output text 2>&1)"; then
  if [[ "$status" != *ResourceNotFoundException* ]]; then
    echo "클러스터 상태를 읽지 못했다: ${status}" >&2
    exit 1
  fi
  status=""
fi
if [[ -z "$status" ]]; then
  # 과금은 컨트롤 플레인이 만들어지는 동안에도 붙는다. 생성 명령을 내리기 전에 시각을 남기고 감시를 켠다.
  state_set CREATED_AT "$(date +%s)"
  state_set CREATED_AT_SOURCE local-before-create
  start_watchdog
  if ! eksctl create cluster -f "$CLUSTER_CONFIG" --write-kubeconfig=false; then
    echo "eksctl create cluster가 실패했다. CloudFormation 스택·VPC가 일부 남았을 수 있다." >&2
    echo "원인을 고쳐 make eks-up을 다시 돌리거나, make eks-down으로 지운다." >&2
    exit 1
  fi
elif [[ "$status" == ACTIVE ]]; then
  echo "클러스터(${CLUSTER})가 이미 있다(ACTIVE). 이어서 쓴다."
else
  echo "클러스터 ${CLUSTER} 상태가 ${status}다. ACTIVE가 된 뒤 다시 실행하거나 make eks-down으로 지운다." >&2
  exit 1
fi

# 켜진 시각의 기준은 AWS가 기록한 클러스터 생성 시각이다.
created_iso="$(aws eks describe-cluster --region "$REGION" --name "$CLUSTER" --query cluster.createdAt --output text)"
state_set CREATED_AT "$(python3 -I -c 'import datetime,sys; print(int(datetime.datetime.fromisoformat(sys.argv[1]).timestamp()))' "$created_iso")"
state_set CREATED_AT_ISO "$created_iso"
state_set CREATED_AT_SOURCE eks-describe-cluster
state_set VPC_ID "$(aws eks describe-cluster --region "$REGION" --name "$CLUSTER" --query cluster.resourcesVpcConfig.vpcId --output text)"
start_watchdog
elapsed_banner

aws eks update-kubeconfig --region "$REGION" --name "$CLUSTER" --kubeconfig "$EKS_KUBECONFIG" --alias "$CONTEXT_ALIAS" >/dev/null
chmod 600 "$EKS_KUBECONFIG"
use_eks_kubeconfig
kubectl wait --for=condition=Ready nodes --all --timeout 10m
kubectl get nodes -L node.kubernetes.io/instance-type,topology.kubernetes.io/zone

echo "== 2. GitHub OIDC 역할, ECR 저장소, 네임스페이스, EKS 접근 항목"
"$ROOT/infra/iam/setup-github-oidc.sh"

echo "== 3. kube-prometheus-stack ${KPS_VERSION}"
helm upgrade --install kps kube-prometheus-stack \
  --repo https://prometheus-community.github.io/helm-charts --version "$KPS_VERSION" \
  -n monitoring --create-namespace \
  -f "$ROOT/infra/monitoring/kube-prometheus-stack-values.yaml" \
  -f "$ROOT/infra/monitoring/kube-prometheus-stack-values-eks.yaml" --wait --timeout 10m
kubectl -n monitoring rollout status statefulset/prometheus-kps-kube-prometheus-stack-prometheus --timeout 5m

echo "== 4. 이미지 (deploy.yml: 빌드 → ECR 푸시 → Helm 배포)"
ACCOUNT_ID="$(account_id)"
IMAGE_REPO="${ACCOUNT_ID}.dkr.ecr.${REGION}.amazonaws.com/${ECR_REPO}"
main_sha="$(gh api "repos/${GITHUB_REPO}/commits/main" --jq .sha)"
if aws ecr describe-images --region "$REGION" --repository-name "$ECR_REPO" --image-ids "imageTag=${main_sha}" >/dev/null 2>&1; then
  echo "ECR에 main ${main_sha:0:7} 이미지가 이미 있다. 빌드를 건너뛴다."
  IMAGE_TAG="$main_sha"
else
  role_arn="$(aws iam get-role --role-name "$ROLE_NAME" --query Role.Arn --output text)"
  echo "GitHub ${GITHUB_REPO}에 secret AWS_ROLE_ARN, variable AWS_REGION·EKS_CLUSTER_NAME·ECR_REPOSITORY를 등록한다."
  gh secret set AWS_ROLE_ARN --repo "$GITHUB_REPO" --body "$role_arn"
  gh variable set AWS_REGION --repo "$GITHUB_REPO" --body "$REGION"
  gh variable set EKS_CLUSTER_NAME --repo "$GITHUB_REPO" --body "$CLUSTER"
  gh variable set ECR_REPOSITORY --repo "$GITHUB_REPO" --body "$ECR_REPO"
  # 로컬과 GitHub 시계가 어긋나도 방금 만든 실행을 찾게 1분 앞에서부터 찾는다.
  since="$(python3 -I -c 'import datetime as d; print((d.datetime.now(d.UTC) - d.timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"))')"
  gh workflow run deploy.yml --repo "$GITHUB_REPO" --ref main -f namespace="$NAMESPACE"
  run_id=""
  for _ in $(seq 1 24); do
    run_id="$(gh run list --repo "$GITHUB_REPO" --workflow deploy.yml --event workflow_dispatch --limit 5 \
      --json databaseId,createdAt --jq "[.[] | select(.createdAt >= \"${since}\")][0].databaseId // empty")"
    [[ -n "$run_id" ]] && break
    sleep 5
  done
  if [[ -z "$run_id" ]]; then
    echo "2분 안에 deploy.yml 실행을 찾지 못했다. gh run list --workflow deploy.yml로 확인한다." >&2
    exit 1
  fi
  echo "deploy.yml 실행 ${run_id}: https://github.com/${GITHUB_REPO}/actions/runs/${run_id}"
  gh run watch "$run_id" --repo "$GITHUB_REPO" --exit-status --interval 20
  IMAGE_TAG="$(gh run view "$run_id" --repo "$GITHUB_REPO" --json headSha --jq .headSha)"
  aws ecr describe-images --region "$REGION" --repository-name "$ECR_REPO" --image-ids "imageTag=${IMAGE_TAG}" \
    --query 'imageDetails[0].[imagePushedAt,imageSizeInBytes]' --output text
fi
state_set IMAGE_REPO "$IMAGE_REPO"
state_set IMAGE_TAG "$IMAGE_TAG"
kubectl -n "$NAMESPACE" get pods -o wide || true

echo
elapsed_banner
echo "준비 완료(이미지 ${IMAGE_TAG:0:7}). 다음: make eks-measure. 측정이 끝나면 같은 날 make eks-down."
