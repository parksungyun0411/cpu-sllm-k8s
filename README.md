# CPU 전용 쿠버네티스 소형 LLM 서빙

[![CI](https://github.com/parksungyun0411/cpu-sllm-k8s/actions/workflows/ci.yml/badge.svg)](https://github.com/parksungyun0411/cpu-sllm-k8s/actions/workflows/ci.yml) ![Python](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white) ![Kubernetes](https://img.shields.io/badge/kubernetes-1.37%20%28kind%29-326CE5?logo=kubernetes&logoColor=white) [![License](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

GPU가 없는 쿠버네티스 노드에서 4bit 양자화 소형 LLM을 llama.cpp 서버로 서빙하고, CPU limit·스레드 수·CFS 스로틀링이 생성 처리량을 얼마나 줄이는지, HPA가 계단식 부하에 어떻게 반응하는지 로컬 kind 클러스터에서 측정한 프로젝트입니다.

- CPU limit을 1로 둔 채 스레드를 1개에서 8개로 늘리자 생성 처리량이 28.16에서 7.10 tokens/s로 떨어졌고, CFS 스로틀 비율은 0.219에서 0.999로 올랐습니다(Guaranteed. Burstable은 27.19 → 7.23 tokens/s).
- 분당 6~24요청 계단에서는 파드 CPU가 평균 0.84코어 이하에 머물러 HPA(목표 70%, requests 2코어)가 레플리카를 늘리지 않았습니다.
- 분당 20~80요청으로 올린 실행에서는 레플리카가 1개에서 3개로 늘었고, HPA가 목표를 바꾼 뒤 새 파드가 Ready가 되기까지 5초와 15초가 걸렸습니다. 3개가 모두 떠 있던 분당 80 계단에서는 완료가 분당 55.5요청, 처리량이 50.74 tokens/s에 그쳤습니다.

> **측정은 EKS가 아니라 로컬 kind 클러스터에서 했습니다.** Apple M4 MacBook Air의 colima VM(8 vCPU, 8GiB) 위 kind 단일 노드에서 같은 Dockerfile·차트·실험 스크립트로 격자 실험(Guaranteed·Burstable)과 HPA 계단 부하 실험을 실행했고, 결과는 [평가](#평가)에 있습니다. EKS 경로(eksctl 클러스터, ECR 푸시, IAM·OIDC 스크립트, 배포 워크플로)는 실행 순서와 비용표, 오프라인 점검, kind 리허설까지 마쳤고 EKS 실측은 하지 않았습니다. 실행 순서는 [docs/eks.md](docs/eks.md)에 있습니다.

CPU 추론은 GPU 서빙과 쿠버네티스 설정이 맞물리는 방식이 다릅니다. 추론이 CPU에 묶여 있으므로 HPA의 기본 지표인 CPU 사용률이 실제 부하를 따라가는지 확인할 수 있고, CPU limit을 스레드 수보다 낮게 주면 CFS 쿼터를 소진한 스레드가 주기 끝까지 멈추기 때문에 requests·limits 설정이 처리량 차이로 드러납니다. HPA의 반응과 requests·limits 설정, 이 두 가지를 같은 이미지에서 수치로 확인하는 것이 목표입니다. 모델 적재에도 시간이 걸려 startup·readiness 프로브와 롤링 업데이트도 설정했지만, 설정별 차이는 비교하지 않았습니다.

## 구현 범위

- 멀티스테이지 Dockerfile: 1단계에서 GGUF 모델을 Hugging Face 고정 커밋에서 받아 sha256을 검증하고, 2단계에서 llama.cpp 공식 CPU 서버 이미지(digest 고정)에 넣어 외부 네트워크 없이 기동되는 이미지 구성
- Helm 차트 `charts/llama-server`: Deployment, Service, ConfigMap(`LLAMA_ARG_*`), requests·limits, 모델 적재 시간을 고려한 startup·readiness·liveness 프로브, `autoscaling/v2` HPA, 선택형 ServiceMonitor
- eksctl 클러스터 설정(관리형 노드 그룹 1개, NAT 게이트웨이 없음, metrics-server 애드온)과 정리 스크립트, 서울 리전 단가를 적은 과금 메모(2026-11-06 확인)
- EKS 실행 순서 `make eks-preflight` → `eks-up` → `eks-measure` → `eks-down`(`Makefile`, `infra/eks/`): 사전 점검, 켜진 시간 기록과 경고, kind와 같은 다섯 실행, 삭제 뒤 남은 과금 자원 확인. 2026-11-06에 AI 도구(Claude)로 보완했고 EKS에서는 실행하지 않았습니다
- GitHub OIDC 역할·ECR 저장소·EKS 접근 항목 생성 스크립트(계정 ID는 실행 시 조회, 저장소에 기록하지 않음)
- GitHub Actions: push마다 도는 CI(pytest, ruff, `helm lint`, `helm template | kubeconform`, hadolint, shellcheck, actionlint, `k6 inspect`)와 수동 실행 전용 배포 워크플로(빌드 → ECR 푸시 → Helm 배포)
- k6 부하 스크립트: 격자 실험용 고정 동시성(`constant.js`), HPA 실험용 계단식 도착률(`stepped.js`)
- 측정 수집기 `sllmbench-collect`: kubectl 레플리카 상태와 Prometheus 질의(CFS 스로틀 비율, CPU 사용량, 서버 측 생성 토큰 처리량, 대기 요청 수)를 주기적으로 기록하고 k6 결과와 시간축으로 병합해 CSV 생성
- 리포트 생성기 `sllmbench-report`: CSV를 히트맵·시계열 그림과 Markdown 표로 변환해 `reports/<run-id>/`에 저장
- 스레드 × CPU limit 격자 실험과 HPA 계단 부하 실험 실행 스크립트, 실행 조건(버전·노드·이미지·배포 값)을 명령 출력에서 읽어 리포트에 넣는 `scripts/run_conditions.sh`, macOS 호스트의 잠자기 기록을 남기는 `scripts/host_power.sh`
- 로컬 측정 경로: kind 단일 노드 설정, 이미지 빌드·`kind load`·metrics-server·Prometheus 설치 스크립트, 노드 크기에 맞춘 values 덧붙이기(`experiments/values-kind.yaml`)

## 아키텍처

<img src="docs/diagrams/architecture.png" alt="cpu-sllm-k8s 빌드·배포·측정 흐름" width="900">

다이어그램 원본은 [docs/diagrams/architecture.html](docs/diagrams/architecture.html)입니다. 다이어그램은 EKS 배포를 기준으로 그린 설계이며, 실제 측정은 같은 Dockerfile로 빌드한 이미지와 같은 차트·스크립트를 kind 단일 노드에서 돌려 얻었습니다.

| 단계 | 구성 | 근거 파일 |
|---|---|---|
| 이미지 | Qwen2.5-1.5B-Instruct Q4_K_M + `ghcr.io/ggml-org/llama.cpp:server-b11347` | [Dockerfile](Dockerfile) |
| 배포 | Helm 차트, 릴리스 이름 `llm`, 네임스페이스 `llm` | [charts/llama-server/](charts/llama-server/) |
| 클러스터(측정) | kind 단일 노드, macOS(Apple M4)의 colima VM(8 vCPU, 8GiB) | [infra/kind/](infra/kind/) |
| 클러스터(미실행) | EKS 1.35, 서울 리전, `c7i.2xlarge` 관리형 노드 그룹(최대 2대) | [infra/eksctl/cluster.yaml](infra/eksctl/cluster.yaml) |
| 부하 | k6 고정 동시성(port-forward) · 계단식 도착률(클러스터 내부 파드 → Service) | [load/k6/](load/k6/) |
| 수집 | cAdvisor `container_cpu_cfs_*`, llama-server `llamacpp:*`, kubectl 레플리카 | [src/sllmbench/prom.py](src/sllmbench/prom.py) |

## 기술 스택

| 영역 | 기술 |
|---|---|
| 추론 런타임 | ![llama.cpp](https://img.shields.io/badge/llama.cpp-server-5B6770) ![GGUF](https://img.shields.io/badge/GGUF-Q4__K__M-5B6770) |
| 컨테이너·오케스트레이션 | ![Docker](https://img.shields.io/badge/Docker-2496ED?logo=docker&logoColor=white) ![Kubernetes](https://img.shields.io/badge/Kubernetes-326CE5?logo=kubernetes&logoColor=white) ![Helm](https://img.shields.io/badge/Helm-0F1689?logo=helm&logoColor=white) ![kind](https://img.shields.io/badge/kind-0.33.0-326CE5?logo=kubernetes&logoColor=white) ![colima](https://img.shields.io/badge/colima-0.10.3-5B6770) |
| 클라우드(실행 준비까지, EKS 실측 안 함) | ![Amazon EKS](https://img.shields.io/badge/Amazon_EKS-FF9900?logo=amazoneks&logoColor=white) ![Amazon ECR](https://img.shields.io/badge/Amazon_ECR-FF9900?logo=amazonaws&logoColor=white) ![eksctl](https://img.shields.io/badge/eksctl-5B6770) |
| CI/CD | ![GitHub Actions](https://img.shields.io/badge/GitHub_Actions-2088FF?logo=githubactions&logoColor=white) |
| 부하·관측 | ![k6](https://img.shields.io/badge/k6-7D64FF?logo=k6&logoColor=white) ![Prometheus](https://img.shields.io/badge/Prometheus-E6522C?logo=prometheus&logoColor=white) |
| 분석·리포트 | ![Python](https://img.shields.io/badge/Python-3776AB?logo=python&logoColor=white) ![pandas](https://img.shields.io/badge/pandas-150458?logo=pandas&logoColor=white) ![Matplotlib](https://img.shields.io/badge/Matplotlib-11557C) |
| 코드 품질 | ![pytest](https://img.shields.io/badge/pytest-0A9EDC?logo=pytest&logoColor=white) ![Ruff](https://img.shields.io/badge/Ruff-D7FF64?logo=ruff&logoColor=black) ![kubeconform](https://img.shields.io/badge/kubeconform-5B6770) ![hadolint](https://img.shields.io/badge/hadolint-5B6770) |

## 실행 방법

### 로컬 검증

클러스터 없이 확인할 수 있는 범위입니다. 필요한 도구는 uv, helm, kubeconform, hadolint, k6입니다.

```bash
uv sync
uv run pytest -q
helm lint charts/llama-server --strict
helm template llm charts/llama-server | kubeconform -strict -summary -kubernetes-version 1.35.0
hadolint Dockerfile
k6 inspect load/k6/constant.js
```

테스트는 `tests/fixtures/`의 합성 CSV로 수집기와 리포트 생성기의 계산을 검증하고, 실험 스크립트를 가짜 kubectl·k6로 돌려 실패한 부하나 도중에 끊긴 수집이 요약까지 가지 않는지 봅니다. EKS 스크립트는 가짜 aws·eksctl로 돌려 실패한 호출을 "없음"이나 "지웠다"로 읽지 않는지 봅니다. 합성 데이터는 손으로 검산할 수 있게 만든 값이며 측정 결과가 아닙니다.

### kind 측정 (로컬, 이 저장소의 결과를 낸 경로)

필요한 것은 docker 엔진(macOS는 colima), kind, kubectl, helm, k6, uv입니다. 아래 평가의 결과는 이 경로로 얻었습니다.

```bash
# 1. VM과 클러스터. kind 노드 하나가 VM의 vCPU·메모리를 그대로 씁니다.
colima start --cpu 8 --memory 8 --disk 40 --vm-type vz
infra/kind/setup.sh        # kind 클러스터 → 이미지 빌드·kind load → metrics-server → kube-prometheus-stack
                           # Prometheus는 NodePort로 http://localhost:9090 에 열립니다

# 2. 실험. experiments/values-kind.yaml이 레지스트리 없이 노드 이미지를 쓰고 노드 크기에 맞춥니다.
#    macOS가 잠자기에 들어가면 VM과 k6가 함께 멈추므로 caffeinate로 막습니다.
#    Guaranteed 1회차와 Burstable 격자는 caffeinate를 쓰기 전에 돌았습니다(아래 실행하면서 고친 것).
export IMAGE_REPO=cpu-sllm-k8s IMAGE_TAG=kind EXTRA_VALUES=experiments/values-kind.yaml
QOS=Guaranteed RUN_ID=grid-guaranteed-<UTC 시각> caffeinate -dims scripts/run_grid.sh
QOS=Burstable  RUN_ID=grid-burstable-<UTC 시각>  caffeinate -dims scripts/run_grid.sh
caffeinate -dims scripts/run_hpa.sh                          # 기본 STEPS=6,12,18,24
STEPS=20,40,60,80 RUN_ID=hpa-steps20-<UTC 시각> caffeinate -dims scripts/run_hpa.sh

# 3. 리포트 (스크립트가 끝에 정확한 명령을 출력합니다)
uv run sllmbench-report --grid results/<run>/grid.csv --conditions results/<run>/conditions.md --out reports/<run>
uv run sllmbench-report --timeline results/<run>/timeline.csv --steps results/<run>/steps.csv \
  --scale results/<run>/scale.csv --conditions results/<run>/conditions.md --out reports/<run>

# 4. 정리
kind delete cluster --name cpu-sllm
colima stop
```

`experiments/values-kind.yaml`이 차트 기본값에서 바꾸는 것은 네 가지입니다. 이미지를 `kind load`로 넣으므로 `pullPolicy: Never`, 노드 메모리가 8GiB라 3Gi 요청 파드는 2개까지만 스케줄되므로 메모리 요청·제한을 2Gi로, 4코어 파드 둘이 한 노드에 함께 뜰 수 없어 롤링 업데이트를 `maxSurge: 0`, `maxUnavailable: 1`로, 2코어 파드 4개(8코어)는 시스템 파드 요청을 뺀 노드에 들어가지 않아 HPA `maxReplicas`를 4에서 3으로 줄였습니다. `maxReplicas`를 4로 두면 네 번째 파드는 Pending으로 남고, 곡선은 그 지점에서 노드 크기에 막힙니다.

### EKS 측정 (실행 준비까지, 실측 안 함)

EKS에서는 한 번도 실행하지 않았습니다. `make eks-preflight` → `eks-up` → `eks-measure` → `eks-down` 순서의 스크립트를 만들고, AWS 없이 할 수 있는 점검과 kind 리허설까지 마쳤습니다. 실행 순서, 켜 둔 채 잊지 않게 둔 장치, kind 측정과 다른 점, 점검에서 찾아 고친 것은 [docs/eks.md](docs/eks.md)에, 단가와 예상 비용은 [infra/COST.md](infra/COST.md)에 있습니다.

### 실험 입력

kind와 EKS 모두 격자 범위와 부하 조건을 환경변수로 바꿉니다.

| 실험 | 환경변수 |
|---|---|
| 격자 | `THREADS`, `LIMITS`, `QOS`, `REQUEST_CPU`, `PARALLEL`, `VUS`, `DURATION` |
| HPA | `STEPS`(분당 요청 수), `STEP_DURATION` |

스크립트의 기본값은 부하 모양을 정하는 입력이며, 처리 가능량을 예상한 값이 아닙니다.

## 평가

모든 값은 아래 환경에서 실행해 얻었고(격자는 칸마다 한 번, 그중 네 칸은 재실행), 각 표 아래에 출처 `reports/<run-id>/REPORT.md`를 적었습니다. EKS가 아니라 노트북 한 대 위의 kind 클러스터에서 낸 값이므로 클라우드 노드의 절대 성능으로 읽으면 안 됩니다.

**측정 환경**: kind v0.33.0 단일 노드(Kubernetes v1.37.0, containerd 2.3.4, arm64, 커널 6.8.0-117-generic), colima 0.10.3 VM(macOS Virtualization.Framework, vCPU 8, 메모리 8GiB), 호스트 MacBook Air(Mac16,13, Apple M4 성능 코어 4 + 효율 코어 6, 메모리 16GiB, macOS 26.6.2). kubelet `cpuManagerPolicy`는 `none`, CFS 주기 100ms입니다. 이미지는 `ghcr.io/ggml-org/llama.cpp:server-b11347@sha256:970168341efe…`(llama-server build 11347, commit 5fc4f3c8c)에 Qwen2.5-1.5B-Instruct Q4_K_M을 넣은 것이고, Prometheus는 kube-prometheus-stack 92.3.1, metrics-server는 차트 3.14.0(0.9.0), 부하는 같은 Mac에서 k6 v2.3.0으로 걸었습니다. 버전과 배포 값의 원문은 각 `REPORT.md`의 실행 조건에, 실행 구간에 호스트가 잠자기에 들어가지 않았다는 기록은 같은 폴더의 `host-power.txt`에 있습니다.

### 스레드 × CPU limit 격자

칸마다 3분 동안 동시 요청 2개(`VUS=2`, 슬롯 `PARALLEL=2`)를 유지했습니다. Guaranteed는 requests = limits, Burstable은 requests 500m에 같은 limit입니다. 표의 각 칸은 `Guaranteed / Burstable` 순서입니다. 12칸 × 2회 모두 오류율은 0이었습니다.

생성 tokens/s(k6가 받은 `usage.completion_tokens` 합 ÷ 실행 시간):

| threads \ CPU limit | 1 | 2 | 4 |
|---|---:|---:|---:|
| 1 | 28.16 / 27.19 | 27.77 / 27.34 | 27.51 / 26.79 |
| 2 | 26.50 / 26.04 | 42.59 / 39.55 | 40.27 / 40.01 |
| 4 | 16.44 / 16.15 | 37.09 / 36.72 | 50.88 / 52.02 |
| 8 | 7.10 / 7.23 | 22.06 / 21.34 | 45.27 / 45.62 |

CFS 스로틀 비율(스로틀된 주기 ÷ 전체 주기, 부하 시작 1분 뒤부터의 샘플 평균):

| threads \ CPU limit | 1 | 2 | 4 |
|---|---:|---:|---:|
| 1 | 0.219 / 0.194 | 0.000 / 0.000 | 0.000 / 0.000 |
| 2 | 0.878 / 0.883 | 0.182 / 0.200 | 0.000 / 0.000 |
| 4 | 0.999 / 1.000 | 0.995 / 1.000 | 0.021 / 0.100 |
| 8 | 0.999 / 0.997 | 0.988 / 0.995 | 0.983 / 0.997 |

요청 p95 지연(ms):

| threads \ CPU limit | 1 | 2 | 4 |
|---|---:|---:|---:|
| 1 | 7612 / 7886 | 7575 / 7407 | 7975 / 8335 |
| 2 | 7903 / 8222 | 5313 / 5583 | 5389 / 5585 |
| 4 | 12875 / 13407 | 5348 / 5944 | 4218 / 4258 |
| 8 | 28228 / 30802 | 9738 / 10409 | 4706 / 4691 |

출처: [reports/grid-guaranteed-20261014T0334Z/REPORT.md](reports/grid-guaranteed-20261014T0334Z/REPORT.md), [reports/grid-burstable-20261014T0413Z/REPORT.md](reports/grid-burstable-20261014T0413Z/REPORT.md)

표에서 읽을 수 있는 것은 다음과 같습니다. 아래 [같은 칸 재실행](#같은-칸-재실행)에서 같은 설정의 처리량이 최대 15.5% 달라졌으므로, 그보다 큰 차이만 결론으로 삼고 그 안의 차이는 잡음 범위라고 적었습니다.

- 스레드 수가 CPU limit을 넘으면 스로틀 비율이 0.878~1.000으로 올라갔고, limit 1·2에서 스레드 수가 limit의 4배 이상인 칸은 처리량이 뚜렷이 줄었습니다. limit 1에서 1·2·4·8 스레드가 Guaranteed 28.16 → 26.50 → 16.44 → 7.10, Burstable 27.19 → 26.04 → 16.15 → 7.23 tokens/s였고, p95는 1 → 8 스레드에서 Guaranteed 7612 → 28228ms였습니다. 스레드 수가 limit의 2배인 칸의 감소는 limit 1의 1 → 2 스레드가 5.9% / 4.2%, limit 2의 2 → 4 스레드가 12.9% / 7.2%로 잡음 범위 안이라 결론으로 삼지 않았습니다(limit 2의 같은 구간은 재실행에서 41.68 → 31.34로 24.8% 줄어, 폭이 실행마다 달랐습니다). limit 2에서도 8 스레드는 2 스레드의 절반 수준이었습니다(22.06 / 21.34 대 42.59 / 39.55). limit 4에서는 8 스레드가 4 스레드보다 낮았지만 차이가 잡음 범위 안이었습니다(아래 셋째 항목).
- 1 스레드는 limit을 1·2·4로 늘려도 26.79~28.16 tokens/s로 거의 같았습니다. limit을 올려도 스레드를 늘리지 않으면 처리량이 늘지 않았습니다.
- 2 스레드에 limit 2 이상을 주면 1 스레드보다 높았습니다(36.37~42.59, 재실행 포함). 4 스레드·limit 4는 1회차(50.88)와 Burstable(52.02)에서는 2 스레드보다 높았지만 재실행(43.08)에서는 2 스레드·limit 2(41.68)와 거의 같아, 4 스레드로 얼마나 더 오르는지는 이 측정으로 말할 수 없습니다. limit 4에서 8 스레드가 4 스레드보다 낮았던 것(45.27 대 50.88, 45.62 대 52.02)도 차이가 잡음 범위 안입니다.
- 스레드 수와 limit이 같은 칸에서도 스로틀이 0이 아니었습니다(1·1에서 0.219 / 0.194, 2·2에서 0.182 / 0.200). 생성 스레드 외의 서버 스레드(HTTP 처리 등)가 같은 쿼터를 쓰기 때문으로 보이지만 확인하지는 않았습니다.
- Guaranteed와 Burstable의 tokens/s 차이는 가장 큰 칸이 2 스레드·limit 2(42.59 / 39.55)로 약 7%였고, 어느 쪽이 높은지도 칸마다 달랐습니다. 이 실험에서 같은 노드에는 측정 파드 외에 kind 컨트롤 플레인과 Prometheus·metrics-server 같은 시스템 파드만 돌았고, 경합을 만들려고 넣은 CPU 부하는 없었으며, 두 QoS가 같은 CFS 쿼터(limit)를 받았습니다. 따라서 이 결과는 "경합을 일부러 만들지 않은 조건에서 QoS 클래스에 따른 차이가 측정 잡음보다 작았다"까지만 말하며, 경합 상황의 차이는 측정하지 않았습니다.

### 같은 칸 재실행

격자의 각 칸은 한 번씩만 돌렸기 때문에, 처리량이 높은 네 칸(Guaranteed, threads 2·4 × limit 2·4)을 1회차보다 약 2시간 45분 뒤에 같은 스크립트로 다시 돌렸습니다. 생성 tokens/s:

| threads · limit | 1회차 | 재실행 |
|---|---:|---:|
| 2 · 2 | 42.59 | 41.68 |
| 2 · 4 | 40.27 | 36.37 |
| 4 · 2 | 37.09 | 31.34 |
| 4 · 4 | 50.88 | 43.08 |

출처: [reports/grid-guaranteed-20261014T0334Z/REPORT.md](reports/grid-guaranteed-20261014T0334Z/REPORT.md), [reports/grid-guaranteed-repeat-20261014T0619Z/REPORT.md](reports/grid-guaranteed-repeat-20261014T0619Z/REPORT.md)

같은 설정인데 재실행 값이 최대 15.5% 낮았습니다(4·2에서 37.09 → 31.34, 4·4에서 50.88 → 43.08은 15.3%). 호스트는 팬이 없는 MacBook Air(Mac16,13)이고, pmset 로그상 1회차와 Burstable 격자는 덮개를 닫고 전원을 연결한 상태(Clamshell Sleep 뒤 DarkWake)에서, 재실행은 덮개를 연 뒤에 돌았습니다(각 리포트 폴더의 `host-power.txt`). 그 사이인 14:28(+0900)에는 pmset에 'Thermal Emergency Sleep'(900초) 기록이 한 번 있지만(`reports/hpa-20261014T0555Z/host-power.txt`), 측정 구간의 클럭 변화는 측정하지 않아 원인을 가리지 못했습니다. 따라서 위 격자에서 이보다 작은 차이(2 스레드에서 limit 2와 4의 차이, Guaranteed와 Burstable의 차이 등)는 이 측정으로 구분할 수 없고, limit 1에서 스레드를 1개에서 8개로 늘렸을 때 처리량이 약 4분의 1로 떨어진 것처럼 큰 차이만 말할 수 있습니다.

### HPA 계단 부하

`experiments/values-hpa.yaml`(threads 2, 슬롯 2, CPU requests = limits = 2, 목표 사용률 70%)에 kind 덧붙이기(`maxReplicas` 3)로 배포하고, 클러스터 안의 k6 파드가 Service로 분당 요청 수를 계단식으로 올렸습니다. 계단마다 10초 램프 뒤 4분을 유지하고, 마지막에 첫 계단 부하로 6분을 둡니다. 표의 값은 램프를 뺀 각 계단 구간에 완료된 요청 기준이고, CPU는 그 구간 수집기 샘플의 평균(파드 합)입니다.

**기본 계단(분당 6, 12, 18, 24 요청)**

| 계단(분당 요청) | 완료(분당) | Ready 레플리카(시작 → 끝) | CPU(코어) | p95(ms) | tokens/s | 오류율 |
|---|---:|---:|---:|---:|---:|---:|
| 6 | 6.2 | 1 → 1 | 0.22 | 2204 | 6.56 | 0.000 |
| 12 | 12.0 | 1 → 1 | 0.49 | 2308 | 11.43 | 0.000 |
| 18 | 18.2 | 1 → 1 | 0.66 | 2264 | 15.83 | 0.000 |
| 24 | 23.8 | 1 → 1 | 0.84 | 2284 | 19.70 | 0.000 |
| 6(마무리) | 6.0 | 1 → 1 | 0.31 | 2196 | 5.96 | 0.000 |

출처: [reports/hpa-20261014T0555Z/REPORT.md](reports/hpa-20261014T0555Z/REPORT.md)

가장 높은 계단에서도 CPU가 평균 0.84코어로 requests(2코어)의 70%에 못 미쳐, HPA는 레플리카를 한 번도 늘리지 않았습니다. 기본 계단은 부하 모양을 정하려고 측정 전에 정한 입력이었고, 이 구성에서는 스케일아웃을 일으키지 못하는 부하였습니다.

**계단을 올린 실행(분당 20, 40, 60, 80 요청)**

기본 계단에서 스케일아웃이 일어나지 않아, 위 CPU 사용량을 보고 계단만 높여 한 번 더 돌렸습니다(`STEPS=20,40,60,80`, 나머지 입력과 배포 값 같음). 실험 스크립트는 기본 계단 실행 뒤에 넣은 레플리카 대기 단계(884ddee)가 들어간 버전이었습니다([실행하면서 고친 것](#실행하면서-고친-것)). 이 값도 부하 모양을 정한 입력이며 처리 가능량을 예측한 값이 아닙니다. 모든 계단에서 오류율은 0이었습니다.

| 계단(분당 요청) | 완료(분당) | 건너뜀 | Ready 레플리카(시작 → 끝) | CPU(코어) | p95(ms) | tokens/s | 대기 요청 최대 |
|---|---:|---:|---:|---:|---:|---:|---:|
| 20 | 20.0 | 0 | 1 → 1 | 0.76 | 2420 | 19.29 | 0 |
| 40 | 40.0 | 0 | 1 → 3 | 2.62 | 7330 | 35.40 | 0 |
| 60 | 54.0 | 3 | 3 → 3 | 4.79 | 29855 | 49.20 | 15 |
| 80 | 55.5 | 49 | 3 → 3 | 5.74 | 77693 | 50.74 | 64 |
| 20(마무리) | 32.0 | 0 | 3 → 3 | 3.12 | 109774 | 29.86 | 67 |

스케일 시점(부하 시작 기준, HPA `lastScaleTime`과 파드 생성·Ready 시각으로 계산):

| 부하 시작 후(초) | 레플리카 | HPA 목표 변경 → 파드 생성(초) | HPA 목표 변경 → 파드 Ready(초) |
|---:|---:|---:|---:|
| 308 | 1 → 2 | 0 | 5 |
| 413 | 2 → 3 | 0 | 15 |

출처: [reports/hpa-steps20-20261014T0634Z/REPORT.md](reports/hpa-steps20-20261014T0634Z/REPORT.md)

- 두 번의 스케일아웃 모두 분당 40 계단에서 일어났습니다. 첫 번째는 40 계단 램프가 시작된 250초에서 58초 뒤였고, HPA가 목표를 바꾼 뒤 새 파드가 Ready가 되기까지 5초와 15초가 걸렸습니다. 시각이 모두 초 단위라 값마다 1초 안팎의 오차가 있습니다. kind에서는 이미지를 노드에 미리 넣어 두었으므로(`pullPolicy: Never`) 이 시간에는 이미지 내려받기가 들어 있지 않습니다.
- 분당 60·80 계단에서는 레플리카 3개(최대)가 모두 Ready였는데도 완료가 분당 54.0, 55.5에 그쳤고, 대기 요청이 쌓여 p95가 29855ms, 77693ms까지 올랐습니다. 80 계단에서는 k6가 요청 49건을 보낼 VU를 제때 만들지 못해 건너뛰었으므로(`dropped_iterations`), 실제로 보낸 부하도 분당 80보다 적었습니다.
- 이때 세 파드의 총 생성 처리량(49.20, 50.74 tokens/s)은 같은 설정(2 스레드·limit 2)인 파드 하나의 격자 값(42.59 / 39.55, 재실행 41.68)보다 15.5~28.3% 높았지만 레플리카 수만큼 늘지는 않았고, 격자에서 파드 하나가 4 스레드·limit 4로 낸 값(50.88 / 52.02)과 비슷했습니다. 격자는 동시 요청 2개를 유지한 부하라 계단 부하와 조건이 같지 않습니다. 같은 구간에 세 파드가 쓴 CPU는 합쳐 4.79, 5.74코어로 limit 합계(6코어)보다 적었고, 스로틀 비율은 0.050, 0.026이었습니다. 노드 전체 CPU 사용량은 수집하지 않았으므로, 처리량이 레플리카 수만큼 늘지 않은 원인이 vCPU 부족인지, 성능 코어 수나 메모리 대역폭인지, 같은 노드의 k6 파드 때문인지는 확인하지 않았습니다.
- 마무리 구간(분당 20)에서는 쌓인 요청을 처리하느라 완료가 분당 32.0으로 보낸 양보다 많았고, 6분 동안 축소는 일어나지 않았습니다(축소 안정화 시간 300초).

### 산출물 규칙

측정 한 번이 `reports/<run-id>/` 폴더 하나가 됩니다. k6·수집기 원자료는 `results/<run-id>/`에 남고 커밋하지 않습니다. 표를 만든 요약 CSV(`grid.csv`, `steps.csv`, `scale.csv`, `timeline.csv`)는 `reports/<run-id>/`에 함께 커밋해, 아래처럼 표와 그림을 다시 만들 수 있습니다. 자세한 규칙은 [reports/README.md](reports/README.md)에 있습니다.

```bash
uv run sllmbench-report --grid reports/grid-guaranteed-20261014T0334Z/grid.csv --out /tmp/grid-check
```

| 파일 | 내용 |
|---|---|
| `results/<run-id>/*-k6.csv` | k6 `--out csv` 원자료 |
| `results/<run-id>/*-cluster.csv` | 수집기 샘플: 레플리카, HPA 목표, CPU 코어, 스로틀 비율, 서버 tokens/s, 대기 요청 |
| `results/<run-id>/*collector.log` | 수집기의 재시도와 실패 기록 |
| `reports/<run-id>/grid.csv` | 격자 한 칸당 한 줄: threads, cpu_limit, qos, tokens/s, 스로틀 비율, p95, 오류율 |
| `reports/<run-id>/timeline.csv` | 15초 구간별: Ready 레플리카, HPA 목표, req/s, p95, tokens/s, 스로틀 비율 |
| `reports/<run-id>/steps.csv` | HPA 계단마다 한 줄: 완료 요청 수, p95, tokens/s, 레플리카, CPU, 스로틀 비율 |
| `results/<run-id>/hpa-watch.txt`, `pods-watch.txt` | HPA·파드 상태 변화 기록 |
| `reports/<run-id>/scale.csv` | 위 기록으로 계산한 스케일 시점과 파드 Ready까지 걸린 시간 |
| `results/<run-id>/conditions.md` | `scripts/run_conditions.sh`가 남긴 실행 조건 |
| `reports/<run-id>/REPORT.md` | 실행 조건과 위 CSV로 만든 표·그림 |
| `reports/<run-id>/host-power.txt` | 실행 구간 앞뒤의 macOS 잠자기·깨어남 기록(`pmset -g log` 발췌) |

스로틀 비율은 `container_cpu_cfs_throttled_periods_total`과 `container_cpu_cfs_periods_total`의 1분 rate 비율, CPU 사용량은 `container_cpu_usage_seconds_total`의 1분 `deriv`, 서버 측 처리량은 `llamacpp:tokens_predicted_total`의 rate입니다. 질의 원문은 [src/sllmbench/prom.py](src/sllmbench/prom.py)에 있습니다.

## 프로젝트 구조

```text
cpu-sllm-k8s/
├── Dockerfile              모델 내장 멀티스테이지 이미지
├── Makefile                EKS 실행 순서(make eks-*)
├── charts/llama-server/    Helm 차트
├── experiments/            실험별 values 덮어쓰기
├── infra/
│   ├── kind/               로컬 측정용 kind 클러스터 설정과 셋업 스크립트
│   ├── eks/                EKS 사전 점검·생성·측정·켜짐 감시·남은 자원 확인(EKS 미실행)
│   ├── eksctl/             EKS 클러스터 설정(미실행)
│   ├── iam/                GitHub OIDC 역할·ECR·접근 항목 생성
│   ├── monitoring/         kube-prometheus-stack 값(공통, kind·EKS 덧붙이기)
│   ├── teardown.sh         정리 스크립트(끝에 남은 자원 확인)
│   └── COST.md             과금 항목, 서울 리전 단가와 출처
├── load/                   k6 스크립트와 부하용 질문
├── scripts/                격자·HPA 실험 실행, 실행 조건 기록
├── src/sllmbench/          수집기와 리포트 생성기
├── tests/                  단위 테스트와 합성 픽스처
├── reports/                측정 리포트(실행 하나당 폴더 하나)
├── docs/                   EKS 실행 순서와 점검 기록(eks.md), 아키텍처 다이어그램(diagrams/)
└── .github/workflows/      ci.yml, deploy.yml
```

## 구현하면서 신경 쓴 점

- 모델은 런타임 다운로드 대신 이미지에 넣었습니다. 망이 분리된 환경에서는 파드 기동 시 외부에서 모델을 받을 수 없기 때문입니다. 이미지 크기가 커지는 비용을 감수하고, 같은 파일이 들어가도록 Hugging Face 커밋과 sha256을 고정했습니다. 베이스 이미지 digest는 `server-b11347` 태그의 멀티 아키텍처 인덱스 digest와 같고 linux/amd64·linux/arm64 매니페스트를 모두 담고 있음을 `docker buildx imagetools inspect`로 확인했으며, 빌드 때 모델 sha256 검사를 통과했습니다.
- llama-server 설정은 ConfigMap의 `LLAMA_ARG_*` 환경변수로 넘깁니다. 격자 실험에서 스레드 수만 바꿔 재배포할 수 있고, ConfigMap 체크섬을 파드 어노테이션에 넣어 값이 바뀌면 파드가 새로 뜹니다. 환경변수 이름은 고정한 빌드(`b11347`)의 `common/arg.cpp`에서 확인했고 빌드한 이미지의 `llama-server --help`로 다시 확인했으며, `--threads-batch`는 대응하는 환경변수가 없어 컨테이너 인자로 넘깁니다.
- 프로브는 역할을 나눴습니다. llama-server의 `/health`는 모델 적재 중 503, 준비 후 200을 반환합니다. startupProbe가 `values.yaml` 기준 최대 300초(5초 × 60회)까지 기다린 뒤 liveness가 넘겨받고, 생성 중 HTTP 응답이 늦어 파드가 재시작되지 않도록 liveness의 타임아웃과 실패 허용 횟수를 readiness보다 넉넉하게 잡았습니다.
- 롤링 업데이트는 `maxSurge: 1`, `maxUnavailable: 0`으로 두어 새 파드가 Ready가 되기 전에 기존 파드를 내리지 않습니다. kind 단일 노드에서는 4코어 파드 둘이 함께 뜰 자리가 없어 `experiments/values-kind.yaml`이 이를 `maxSurge: 0`, `maxUnavailable: 1`로 바꿉니다.
- HPA 실험의 기본 설정은 requests와 limits를 같게 둔 Guaranteed입니다. HPA 사용률은 requests 대비 비율이라 requests를 낮추면 같은 부하에서도 사용률이 높게 계산되므로, Burstable 비교는 별도 실행으로 분리했습니다.
- 배포 워크플로는 `workflow_dispatch`로만 실행됩니다. 클러스터가 떠 있는 시간에만 비용이 생기기 때문입니다. 장기 액세스 키 대신 GitHub OIDC로 IAM 역할을 맡고, 신뢰 정책은 이 저장소의 `main` 브랜치로, 쿠버네티스 권한은 `llm` 네임스페이스의 edit으로 제한했습니다. secret이 없으면 첫 job에서 이유를 출력하고 중단합니다.
- 서비스는 ClusterIP로 두고 LoadBalancer를 만들지 않았습니다. port-forward는 파드 하나에만 연결되므로, 레플리카가 늘어나는 HPA 실험은 클러스터 안에서 k6 파드를 띄워 Service로 요청을 보냅니다.

## 실행하면서 고친 것

작성만 해 두었던 스크립트를 처음 실행하면서 다음 문제를 찾아 고쳤습니다. 결과로 쓴 측정값은 고친 뒤의 코드로 냈습니다. 예외는 기본 계단 HPA 실행(`hpa-20261014T0555Z`)으로, 아래 레플리카 대기 단계(884ddee)를 넣기 전의 스크립트(5267ba7)로 돌았습니다. 이 실행은 리포트의 곡선 표에서 Ready 레플리카가 처음부터 끝까지 1이었고 HPA 목표도 1을 넘지 않아, 그 수정이 막으려던 상태로 시작하지는 않았습니다. 또 Guaranteed 1회차와 Burstable 격자는 `caffeinate`를 쓰기 전에 돌았습니다(마지막 항목).

- 수집기의 격자 요약이 부하 시작 직후 샘플까지 평균했습니다. 그 샘플의 1분 rate 창에는 부하 전 유휴 구간이 섞여 스로틀 비율과 CPU 사용량이 낮게 나옵니다. rate 창이 부하 구간 안에 다 들어온 샘플만 쓰도록 바꿨습니다.
- CPU 사용 코어 수를 `rate()`로 구했는데, cAdvisor 샘플이 10~20초 간격으로 고르지 않아 창 끝 외삽이 줄어들면서 limit까지 쓰던 파드의 사용량이 실제보다 낮게 찍혔습니다. 창 안 샘플의 기울기인 `deriv()`로 바꿨습니다. 스로틀 비율은 분자·분모가 같은 샘플 시각을 쓰므로 영향이 없었습니다.
- HPA 실험의 k6 파드에서 `workingDir`를 emptyDir 아래로 잡아 런타임이 그 디렉터리를 root 소유로 만들었고, k6 사용자가 스크립트를 복사하지 못했습니다. 결과 파일을 기다리는 루프에는 빠져나갈 조건이 없어 스크립트가 끝나지 않았습니다. `cd`로 옮기고, k6 종료 코드 파일을 기다리며, 파드가 먼저 끝나면 로그를 남기고 중단하게 했습니다. 2026-12-30부터는 k6 종료 코드를 실행 조건에 남기고 0이 아니면 요약을 만들지 않고 중단합니다. 이 부분은 가짜 kubectl을 쓴 테스트로만 확인했고, 공개한 HPA 두 실행의 종료 코드는 기록에 없습니다.
- 격자 스크립트가 부하 중 실패하면 수집기 프로세스가 남아 돌았습니다. 종료 시 함께 정리합니다.
- 수집기는 kubectl이 한 번만 실패해도 멈췄고, 실험 스크립트는 그 사실을 알리지 않은 채 멈추기 전 샘플로 요약했습니다. 2026-12-30부터는 kubectl을 세 번까지 시도하고, 그래도 답이 없으면 그 값만 비워 두고 계속 기록합니다. 비워 둔 질의 수와 부하 도중 멈춘 기록(수집기, HPA·파드 watch)은 실행 조건에 남기며, 기록이 멈췄으면 요약을 만들지 않고 중단합니다. Prometheus가 오류 없이 빈 결과를 준 질의는 파드가 막 떴을 때도 생기므로 따로 세어 적습니다. 이 부분은 가짜 명령을 쓴 테스트와 로컬 모의 API로만 확인했고 클러스터에서 다시 돌리지는 않았습니다. 공개한 실행(격자 28칸, HPA 두 번)은 이 문제를 겪지 않았습니다. 커밋하지 않은 수집기 원자료를 다시 보니 부하 시작부터 끝까지 샘플 간격이 16.1초를 넘지 않았고, HPA가 없는 격자의 HPA 목표를 빼면 빈 값도 없었습니다.
- 같은 `RUN_ID`로 실험을 다시 돌리면 이전 실행의 CSV 뒤에 이어 써 두 실행이 섞였고, 격자 실험은 port-forward가 실패해도 로컬 8080에서 답하는 다른 프로세스에 부하를 보낼 수 있었습니다. 2026-12-30부터는 결과가 있는 폴더나 port-forward 실패를 만나면 부하를 보내기 전에 멈춥니다. 요청이 한 건도 없는 k6 원자료와 빈 watch 기록은 오류로 처리하고, 실행 조건에서 읽지 못한 항목은 빈칸 대신 "확인 불가"로 적습니다. 공개한 다섯 실행은 둘 다 겪지 않았습니다. 커밋하지 않은 원자료를 다시 보니 같은 칸이 두 번 나오거나 샘플 간격이 벌어진 곳이 없었고, 격자 28칸에서 파드가 센 생성 토큰 처리량(부하 시작 60초 뒤부터의 평균)과 k6가 센 값(`grid.csv`의 `tokens_per_s`)의 차이는 3.3% 이내였습니다. 고친 코드로 원자료를 다시 계산한 CSV도 공개한 것과 같습니다.
- 리포트에 HPA 계단별 요약과 스케일아웃 소요 시간이 없어 평가 표를 채울 수 없었습니다. 수집기에 `steps`, `scale`을 추가했고, 15초 샘플로는 파드가 Ready가 되는 시각을 잡을 수 없어 HPA와 파드의 상태 변화를 `kubectl --watch`로 따로 기록합니다.
- 실행 조건을 `REPORT.md`에 손으로 덧붙이던 규칙을 바꿔, `scripts/run_conditions.sh`가 명령 출력에서 읽어 남기고 리포트 생성기가 그대로 넣게 했습니다.
- 격자 실험 직후 HPA 실험을 시작하면 직전 파드의 CPU 사용량이 메트릭에 남아 HPA가 부하 전에 레플리카를 2개로 늘려 두었습니다. 레플리카와 HPA 목표가 `minReplicas`로 돌아온 뒤에 부하를 시작하도록 했고, 그 상태로 시작한 실행(`hpa-steps20-20261014T0632Z`)은 부하 시작 직후 중단해 버리고 다시 돌렸습니다.
- 첫 HPA 실행(`hpa-20261014T0452Z`) 도중 macOS가 잠자기에 들어가 VM과 k6가 몇 분씩 멈췄습니다. 멈춘 시간이 요청 지연과 HPA의 반응에 그대로 섞여 이 실행은 결과에서 뺐습니다. 이후 실행(`hpa-20261014T0555Z`부터)은 `caffeinate`로 잠자기를 막았습니다. 그보다 앞서 돈 Guaranteed 1회차와 Burstable 격자는 `caffeinate` 없이 실행했고, pmset 로그상 그 구간에는 잠자기 기록이 없습니다. 각 리포트 폴더의 `host-power.txt`(pmset 로그 발췌)로 실행 구간에 잠자기가 없었음을 남겼습니다. 다만 Burstable 격자의 마지막 42초는 발췌 범위에 들어 있지 않고, 그 구간은 k6 원자료가 1초 넘게 끊기지 않은 것으로만 확인했습니다.

## 한계

- EKS 경로는 실행 준비(오프라인 점검, 로컬 모의 API로 명령 확인, kind 리허설)까지 했고 EKS에서는 실행하지 않았습니다. eksctl 클러스터 생성, ECR 푸시, GitHub OIDC 역할 생성(`infra/iam/setup-github-oidc.sh`), 배포 워크플로(`deploy.yml`), 측정(`make eks-measure`), 정리(`make eks-down`)는 실제 AWS에서 한 번도 돌지 않았습니다. `c7i.2xlarge`의 서울 리전 온디맨드 단가는 2026-11-06에 AWS 요금 데이터로 확인했고([infra/COST.md](infra/COST.md)), 영역별 제공 여부와 계정의 vCPU 한도는 `make eks-preflight`가 실행할 때 확인합니다. 이 저장소의 측정값은 EKS 노드 성능을 대신하지 않습니다.
- 측정은 노트북 한 대 위의 kind 단일 노드에서 했습니다. VM의 vCPU 8개는 물리 코어에 고정되지 않고 macOS가 성능 코어 4개와 효율 코어 6개 사이에서 스케줄합니다. 4개를 넘는 vCPU가 동시에 바쁘면 일부는 효율 코어에서 돌 수 있어, 4·8 스레드 칸과 레플리카 3개 구간은 코어 종류가 섞인 결과일 수 있습니다.
- CPU는 arm64(Apple M4)이고 llama.cpp는 NEON 경로로 돌았습니다. x86 노드(AVX2·AVX-512)에서는 절대 처리량과 스레드별 증가 폭이 다를 수 있습니다.
- 부하 발생기도 같은 머신에서 돌았습니다. 격자는 macOS의 k6가 `kubectl port-forward`로, HPA는 같은 노드의 k6 파드(BestEffort)가 Service로 요청을 보냈습니다. 측정 중 macOS에서 브라우저 등 다른 앱이 계속 실행 중이었고 이를 통제하지 않았습니다.
- 격자의 각 칸은 한 번씩만 실행했습니다. 네 칸을 다시 돌렸을 때 같은 설정에서 처리량이 최대 15.5% 달라졌으므로, 그보다 작은 차이는 측정 잡음과 구분되지 않습니다. 호스트가 팬 없는 노트북이라 발열에 따른 클럭 변화가 섞였을 수 있으나 측정하지 않았습니다(`powermetrics`는 관리자 권한이 필요해 쓰지 않았습니다).
- 격자는 스레드와 limit을 늘 작은 값부터 같은 순서로 돌렸습니다. 발열로 느려졌다면 그 영향이 뒤에 돈 8 스레드 칸에 몰렸을 수 있습니다. 질문은 시드 없이 무작위로 골라 칸마다 답 길이도 다릅니다. 요청당 평균 생성 토큰은 칸에 따라 51.3~65.6개였고, 같은 4 스레드·limit 2도 1회차 52.4개, 재실행 65.6개라 두 실행의 p95(5348ms, 6551ms) 차이에는 답 길이 차이가 섞여 있습니다. 다시 잰다면 질문을 정해진 순서로 보내고 칸 순서를 섞어야 합니다.
- Guaranteed와 Burstable은 시스템 파드 외에 다른 CPU 부하를 넣지 않은 상태에서만 비교했습니다. requests(CPU 가중치)는 경합이 있을 때만 작용하므로, 경합 상황에서 QoS 클래스가 만드는 차이는 이 저장소가 보여 주지 않습니다. Guaranteed 파드도 kubelet `cpuManagerPolicy: none`이라 전용 코어를 받지 않았습니다.
- 부하는 직접 작성한 질문 12개를 `temperature: 0`, `max_tokens: 128`로 보낸 것입니다. 질문 종류가 적고 시스템 프롬프트가 같아 프롬프트 캐시가 재사용될 수 있으므로, 긴 입력이나 다양한 입력에서의 처리량과는 다를 수 있습니다. 응답 품질은 평가하지 않았습니다.
- 수집기는 15초 간격 샘플과 1분 rate 창을 씁니다. 그보다 짧은 변화는 표와 그림에 드러나지 않습니다.
- HPA 실험은 노드 하나 안에서 레플리카를 늘린 것입니다. 레플리카를 3개로 늘려도 총 처리량은 레플리카 수만큼 늘지 않았고 그 원인은 확인하지 않았으므로, 노드를 늘리는 Cluster Autoscaler·Karpenter와 함께 쓸 때의 효과는 이 측정이 보여 주지 않습니다. 계단 실행도 기본값과 높인 값 각각 한 번씩입니다.
- 스케일아웃 소요 시간에는 이미지 내려받기가 들어 있지 않습니다. ECR에서 모델이 들어간 큰 이미지를 처음 받는 노드라면 더 오래 걸립니다.
- HPA 실험의 k6 파드는 requests가 없는(BestEffort) 파드로 측정 대상과 같은 노드에서 돌았고, 높은 계단(분당 60·80)에서 요청 일부를 보내지 못했습니다(리포트의 `dropped` 열).
- HPA는 CPU 사용률 기준 한 종류만 구현했습니다. 대기 요청 수(`llamacpp:requests_deferred`) 기준 HPA는 Prometheus Adapter나 KEDA가 필요해 포함하지 않았습니다.
- kind용 Prometheus는 수집기가 쓰지 않는 수집 대상(kube-state-metrics, node-exporter, 컨트롤 플레인)과 기본 규칙을 끈 구성입니다.
- 롤링 업데이트 중 실패 요청 수, 메모리·OOM 경계, EC2·ECS와의 비교는 범위에 넣지 않았습니다.

## AI 도구 사용

이 저장소의 코드와 문서를 작성하고 고치는 데 AI 코딩 도구(Claude Code)를 썼습니다. 측정값은 `reports/` 아래 실행별 CSV에서 다시 확인할 수 있습니다.

## 라이선스

코드는 [MIT](LICENSE) 라이선스를 따릅니다. 이미지 빌드 시 받는 모델 [Qwen/Qwen2.5-1.5B-Instruct-GGUF](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF)는 Apache-2.0이며 저장소에는 포함하지 않습니다. 런타임 llama.cpp는 MIT 라이선스입니다.
