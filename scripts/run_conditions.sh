#!/usr/bin/env bash
# 실행 환경을 명령 출력에서 읽어 Markdown으로 찍는다. 손으로 옮겨 적지 않으려고 둔 스크립트다.
# 실험 스크립트가 results/<run-id>/conditions.md로 저장하고, sllmbench-report --conditions 가 REPORT.md에 그대로 넣는다.
#   scripts/run_conditions.sh "THREADS=1 2 4 8" "LIMITS=1 2 4" > results/<run-id>/conditions.md
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
NAMESPACE="${NAMESPACE:-llm}"
RELEASE="${RELEASE:-llm}"
DEPLOY="${RELEASE}-llama-server"
CONTEXT="$(kubectl config current-context)"
# val <명령...>: 명령의 출력. 실패했거나 비어 있으면 빈칸 대신 "확인 불가"를 낸다.
val() {
  local out
  out="$("$@")" || out=""
  echo "${out:-확인 불가}"
}
k8s_version() { kubectl version -o json | python3 -c 'import json,sys; print(json.load(sys.stdin)["serverVersion"]["gitVersion"])'; }
pod_image() { kubectl -n "$NAMESPACE" get deploy "$DEPLOY" -o jsonpath='{.spec.template.spec.containers[0].image}'; }
image_id() { kubectl -n "$NAMESPACE" get pods -l "app.kubernetes.io/instance=${RELEASE}" -o jsonpath='{.items[0].status.containerStatuses[0].imageID}'; }
server_version() { kubectl -n "$NAMESPACE" exec "deploy/${DEPLOY}" -- /app/llama-server --version 2>&1 | tr '\n' ' '; }
dockerfile_arg() { sed -n "s/^ARG $1=//p" "$ROOT/Dockerfile" | head -1; }
colima_version() { colima version | awk 'NR==1 {print $3}'; }
colima_vm() { colima status --json | python3 -c 'import json,sys; s=json.load(sys.stdin); print(s["driver"], "vCPU", s["cpu"], "메모리", s["memory"] // 2**30, "GiB", "디스크", s["disk"] // 2**30, "GiB")'; }
second_word() { "$@" | awk 'NR==1 {print $2}'; }

echo "## 실행 조건"
echo
echo "- 기록 시각: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
for kv in "$@"; do echo "- 입력: \`${kv}\`"; done
echo "- kubectl 컨텍스트: \`${CONTEXT}\`"
echo "- Kubernetes: $(val k8s_version)"
kubectl get nodes -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.status.nodeInfo.architecture}{"\t"}{.status.nodeInfo.kernelVersion}{"\t"}{.status.nodeInfo.containerRuntimeVersion}{"\t"}{.status.allocatable.cpu}{"\t"}{.status.allocatable.memory}{"\n"}{end}' \
  | while IFS=$'\t' read -r name arch kernel runtime cpu mem; do
      policy="$(kubectl get --raw "/api/v1/nodes/${name}/proxy/configz" \
        | python3 -c 'import json,sys; c=json.load(sys.stdin)["kubeletconfig"]; print(c.get("cpuManagerPolicy"), c.get("cpuCFSQuotaPeriod"))')"
      echo "- 노드 \`${name}\`: ${arch}, 커널 ${kernel}, ${runtime}, allocatable cpu ${cpu} · memory ${mem}, kubelet cpuManagerPolicy·CFS 주기 ${policy}"
    done
echo "- 파드 이미지: \`$(val pod_image)\`, 노드의 imageID \`$(val image_id)\`"
echo "- llama-server: $(val server_version)"
# 클라우드 노드(인스턴스 타입 라벨이 있는 노드)에서는 인스턴스 타입·영역·OS 이미지와,
# 측정 파드 안에서 본 CPU 모델과 SIMD 관련 CPU 플래그를 남긴다. kind 노드에는 이 라벨이 없다.
# (b11347의 llama-server는 기본 로그와 /props에 CPU 기능 목록을 내지 않아 /proc/cpuinfo에서 읽는다.)
if [[ -n "$(kubectl get nodes -o jsonpath='{.items[0].metadata.labels.node\.kubernetes\.io/instance-type}')" ]]; then
  kubectl get nodes -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.metadata.labels.node\.kubernetes\.io/instance-type}{"\t"}{.metadata.labels.topology\.kubernetes\.io/zone}{"\t"}{.status.nodeInfo.osImage}{"\t"}{.status.nodeInfo.kubeletVersion}{"\n"}{end}' \
    | while IFS=$'\t' read -r name itype zone os kubelet; do
        echo "- 노드 \`${name}\`: 인스턴스 타입 ${itype}, 영역 ${zone}, ${os}, kubelet ${kubelet}"
      done
  pod="$(kubectl -n "$NAMESPACE" get pods -l "app.kubernetes.io/instance=${RELEASE}" -o jsonpath='{.items[0].metadata.name}')"
  cpu="$(kubectl -n "$NAMESPACE" exec "$pod" -- sh -c 'grep -m1 "model name" /proc/cpuinfo' 2>/dev/null | cut -d: -f2- | sed 's/^ *//' || true)"
  echo "- 측정 파드 \`${pod}\`: 노드 \`$(val kubectl -n "$NAMESPACE" get pod "$pod" -o jsonpath='{.spec.nodeName}')\`, CPU ${cpu:-확인 불가}"
  # x86은 flags 줄, arm64는 Features 줄에 있다.
  flags="$(kubectl -n "$NAMESPACE" exec "$pod" -- sh -c 'grep -m1 -E "^(flags|Features)" /proc/cpuinfo' 2>/dev/null \
    | tr ' ' '\n' | grep -E '^(avx2|avx512[a-z0-9_]*|avx_vnni|amx[a-z0-9_]*|asimd[a-z]*|sve[a-z0-9]*|i8mm)$' | paste -sd ' ' - || true)"
  echo "- CPU SIMD 플래그(/proc/cpuinfo): ${flags:-확인 불가}"
fi
echo "- 베이스 이미지(Dockerfile): \`$(val dockerfile_arg LLAMA_IMAGE)\`"
echo "- 모델(Dockerfile): $(val dockerfile_arg MODEL_REPO) \`$(val dockerfile_arg MODEL_FILE)\`, 커밋 \`$(val dockerfile_arg MODEL_REVISION)\`, sha256 \`$(val dockerfile_arg MODEL_SHA256)\`"
# 커밋하지 않은 변경이 측정 코드인지 문서인지 구분할 수 있게 경로를 함께 남긴다.
dirty="$(git -C "$ROOT" status --porcelain | awk '{print $2}' | head -10 | paste -sd ',' - | sed 's/,/, /g')"
echo "- 저장소 커밋: \`$(val git -C "$ROOT" rev-parse --short HEAD)\`$(if [[ -n "$dirty" ]]; then echo " (커밋하지 않은 변경: ${dirty})"; fi)"
echo "- 부하 발생 호스트: $(uname -sm), k6 $(val second_word k6 version)"
if [[ "$(uname -s)" == "Darwin" ]]; then
  echo "- 호스트 CPU: $(val sysctl -n machdep.cpu.brand_string), 성능 코어 $(val sysctl -n hw.perflevel0.physicalcpu) + 효율 코어 $(val sysctl -n hw.perflevel1.physicalcpu), 메모리 $(( $(sysctl -n hw.memsize) / 1073741824 ))GiB, macOS $(val sw_vers -productVersion)"
fi
if [[ "$CONTEXT" == kind-* ]]; then
  node="${CONTEXT#kind-}-control-plane"
  echo "- kind: $(val second_word kind version), 노드 이미지 \`$(val docker inspect -f '{{.Config.Image}}' "$node")\`"
  image="$(pod_image)"
  echo "- 로컬 이미지 ID(kind load 원본): \`$(val docker image inspect --format '{{.Id}}' "$image")\`"
  echo "- docker 엔진: $(val docker version --format '{{.Server.Version}}'), CPU $(val docker info --format '{{.NCPU}}')개, 메모리 $(( $(docker info --format '{{.MemTotal}}') / 1048576 ))MiB"
  if command -v colima >/dev/null && colima status >/dev/null 2>&1; then
    echo "- colima: $(val colima_version), $(val colima_vm)"
  fi
fi
echo
echo "Helm 릴리스:"
echo
echo '```text'
helm list -A --time-format '2006-01-02T15:04Z07:00' | awk -F'\t' '{print $1 "\t" $2 "\t" $6 "\t" $7}' | sed 's/[[:space:]]*$//'
echo '```'
echo
echo "\`helm get values ${RELEASE}\` (기록 시점의 배포 값. 격자 실험에서는 첫 칸의 값이며 threads와 CPU는 칸마다 바뀐다):"
echo
echo '```yaml'
helm get values "$RELEASE" -n "$NAMESPACE" | sed '1d'
echo '```'
