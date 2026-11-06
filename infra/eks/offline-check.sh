#!/usr/bin/env bash
# AWS 자격 증명 없이 할 수 있는 EKS 경로 점검. 도구는 버전을 고정한 docker 이미지로 돌린다(전역 설치 없음).
# 필요한 것: docker, helm, eksctl, uv. 저장소가 docker에 마운트되는 경로(colima 기본값은 홈 디렉터리 아래)에 있어야 한다.
#   make eks-offline-check
set -euo pipefail
# shellcheck source=infra/eks/common.sh
source "$(dirname "$0")/common.sh"
cd "$ROOT"

SHELLCHECK_IMAGE=koalaman/shellcheck:v0.11.0
ACTIONLINT_IMAGE=rhysd/actionlint:1.7.12
KUBECONFORM_IMAGE=ghcr.io/yannh/kubeconform:v0.8.0
CRDS='https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json'
# 계정 ID 자리에 문서용 예시 값을 넣는다.
FAKE_ECR="123456789012.dkr.ecr.${REGION}.amazonaws.com/${ECR_REPO}"

kubeconform() {
  docker run --rm -i "$KUBECONFORM_IMAGE" -strict -summary -kubernetes-version "${K8S_MINOR}.0" \
    -schema-location default -schema-location "$CRDS" -
}

echo "== shellcheck"
# shellcheck disable=SC2046
docker run --rm -v "$ROOT:/mnt" -w /mnt "$SHELLCHECK_IMAGE" -x $(git ls-files -co --exclude-standard '*.sh')
echo "통과"

echo "== actionlint"
docker run --rm -v "$ROOT:/repo" -w /repo "$ACTIONLINT_IMAGE" -color=false
echo "통과"

echo "== eksctl 설정 스키마 (eksctl utils schema)"
schema="$(mktemp)"
trap 'rm -f "$schema"' EXIT
eksctl utils schema > "$schema"
uv run --no-project -q --with jsonschema==4.26.0 --with pyyaml==6.0.3 python -I -c '
import json, sys, yaml, jsonschema
v = jsonschema.Draft7Validator(json.load(open(sys.argv[1])))
errs = list(v.iter_errors(yaml.safe_load(open(sys.argv[2]))))
for e in errs:
    print("  ", list(e.path), e.message)
sys.exit(1 if errs else 0)
' "$schema" "$CLUSTER_CONFIG"
echo "통과 ($(eksctl version))"

echo "== helm lint, helm template | kubeconform (EKS에서 쓰는 값)"
helm lint charts/llama-server --strict -f experiments/values-hpa.yaml >/dev/null
base=(llm charts/llama-server -n "$NAMESPACE" --set image.repository="$FAKE_ECR" --set image.tag=0000000)
echo "-- deploy.yml (차트 기본값)"
helm template "${base[@]}" | kubeconform
echo "-- 격자 칸 threads 1 · limit 1, Guaranteed"
helm template "${base[@]}" --set llama.threads=1 --set resources.requests.cpu=1 --set resources.limits.cpu=1 \
  --set serviceMonitor.enabled=true | kubeconform
echo "-- 격자 칸 threads 8 · limit 4, Burstable"
helm template "${base[@]}" --set llama.threads=8 --set resources.requests.cpu=500m --set resources.limits.cpu=4 \
  --set serviceMonitor.enabled=true | kubeconform
echo "-- HPA (experiments/values-hpa.yaml)"
helm template "${base[@]}" -f experiments/values-hpa.yaml | kubeconform
echo "-- kube-prometheus-stack ${KPS_VERSION} (공통 값 + EKS 값)"
helm template kps kube-prometheus-stack --repo https://prometheus-community.github.io/helm-charts \
  --version "$KPS_VERSION" -n monitoring --skip-crds \
  -f infra/monitoring/kube-prometheus-stack-values.yaml \
  -f infra/monitoring/kube-prometheus-stack-values-eks.yaml | kubeconform

echo "오프라인 점검 통과. AWS 쪽(자격 증명·한도·버전 지원·eksctl dry-run)은 make eks-preflight가 확인한다."
