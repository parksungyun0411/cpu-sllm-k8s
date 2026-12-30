# EKS 측정 (실행 준비까지, 실측 안 함)

이 경로는 EKS에서 한 번도 실행하지 않았습니다. 2026-11-06에 AI 도구(Claude)로 `make` 실행 순서, 사전 점검, 켜짐 시간 기록과 경고, 삭제 뒤 남은 자원 확인을 보완했고, AWS 없이 할 수 있는 점검([실행 전에 한 점검](#실행-전에-한-점검-2026-11-06))과 [kind 리허설](#kind-리허설-2026-11-06)을 마쳤습니다. [README의 평가](../README.md#평가)에 있는 수치는 모두 kind에서 낸 것이며 EKS 값은 없습니다.

필요한 것은 AWS 계정과 관리자 자격 증명, aws CLI v2, eksctl, kubectl, helm, k6, uv, 이 저장소의 관리자 권한이 있는 gh 로그인, 알림이 걸린 AWS Budgets 예산입니다. 단가와 예상 비용(켜져 있는 동안 시간당 약 $0.92)은 [infra/COST.md](../infra/COST.md)에 있습니다.

```bash
make eks-preflight   # 확인만 한다(AWS에는 읽기 호출만). [실패]가 있으면 멈춘다
make eks-up          # 과금 시작. 클러스터 → OIDC 역할·ECR·접근 항목 → Prometheus → deploy.yml로 이미지 빌드·ECR 푸시
make eks-measure     # kind와 같은 다섯 실행 → reports/eks-<실험>-<UTC 시각>/
make eks-down        # 같은 날. 클러스터 삭제 → 남은 과금 자원 확인
make eks-down-all    # 다음 측정 계획이 없을 때. ECR 저장소와 배포 역할까지 삭제
```

| 단계 | 하는 일 |
|---|---|
| `eks-preflight` | CLI와 버전(kubectl과 서버의 마이너 버전 차이는 경고만), 자격 증명, 리전 사용 가능 여부, `c7i.2xlarge`를 제공하는 영역 2개 이상, 온디맨드 표준 vCPU 한도(L-1216C47A)에서 사용 중인 vCPU(이 클러스터의 노드는 제외)를 뺀 값이 16 이상, EKS 1.35가 표준 지원인지, metrics-server 애드온, 알림이 걸린 예산, gh 계정의 저장소 관리자 권한과 main의 `deploy.yml`, 로컬 포트 8080·19090, `eksctl create cluster --dry-run`. 하나라도 실패하면 0이 아닌 값으로 끝나고 `eks-up`도 멈춥니다 |
| `eks-up` | `eksctl create cluster`(명령 전에 시각을 남기고 켜짐 감시를 켬), 전용 kubeconfig `.eks/kubeconfig`(컨텍스트 `eks-cpu-sllm`), `infra/iam/setup-github-oidc.sh`, kind와 같은 kube-prometheus-stack 92.3.1(공통 값 + `kube-prometheus-stack-values-eks.yaml`), GitHub secret·variable 등록 → `gh workflow run deploy.yml` → 실행 완료와 ECR 이미지 확인. 다시 돌리면 이미 있는 클러스터·역할·이미지는 건너뜁니다 |
| `eks-measure` | 격자 Guaranteed, 격자 Burstable, HPA 기본 계단, 격자 4칸 재실행, HPA 높인 계단(`STEPS=20,40,60,80`)을 kind와 같은 순서·입력으로 돌리고, 실행마다 `REPORT.md`와 `host-power.txt`를 만듭니다. `EXPERIMENTS="hpa hpa-steps20" make eks-measure`처럼 일부만 돌릴 수 있습니다 |
| `eks-down` | 자격 증명 확인 → 임시 kubeconfig로 Helm 릴리스·LoadBalancer 서비스·PVC 정리 → `eksctl delete cluster --wait` → 남은 자원 확인. `eks-down-all`은 ECR 저장소와 배포 역할도 지우고, 지우지 못한 것이 있으면 0이 아닌 값으로 끝납니다 |
| `eks-status`, `eks-leftovers` | 켜진 시간과 노드 그룹 상태 / 남은 자원만 다시 확인 |
| `eks-offline-check` | AWS 없이 하는 정적 검사(아래) |

켜 둔 채 잊지 않게 둔 장치:

- 켜진 시각은 AWS의 클러스터 생성 시각(`createdAt`)을 `.eks/state.env`에 남깁니다. `eks-preflight`, `eks-up`, `eks-measure`, `eks-down`은 이 기록이 있으면 켜진 시간을 출력하고, `eks-status`는 AWS에 물어 출력합니다. 4시간(`WARN_HOURS`)이 지나면 경고 문구와 터미널 벨을 냅니다.
- `eks-up`이 백그라운드 감시(`infra/eks/watchdog.sh`)를 띄워, 4시간이 지나면 30분마다 macOS 알림을 띄웁니다. 측정 도중일 수 있어 클러스터를 자동으로 지우지는 않습니다. 맥을 재부팅하면 감시도 끝나므로 `make eks-status`로 확인합니다.
- `eks-down`은 끝에 남은 자원을 확인합니다. EKS 클러스터·노드 그룹, 태그로 찾은 EC2 인스턴스와 EBS 볼륨, eksctl VPC와 그 안의 로드밸런서(ELBv2·Classic)·ENI·NAT 게이트웨이, `eksctl-cpu-sllm-*` CloudFormation 스택, `/aws/eks/cpu-sllm` 로그 그룹 중 하나라도 남거나 조회에 실패하면 0이 아닌 값으로 끝납니다. VPC는 태그와 `eks-up`이 `.eks/state.env`에 적어 둔 ID로 찾고, 이 파일은 확인을 통과한 뒤에 지웁니다. 리전 전체의 연결 안 된 EBS 볼륨·Elastic IP, ECR 이미지 수와 크기, 배포 역할은 참고로 출력합니다. ECR 이미지가 남아 있으면 저장 용량만큼 과금된다고 마지막 줄에 적습니다.

kind 측정과 다른 점:

| 항목 | kind | EKS |
|---|---|---|
| 노드 | Apple M4(arm64) 위 VM 노드 1개(8 vCPU) | x86 `c7i.2xlarge`(8 vCPU, 16GiB) 2대 |
| 차트 덧붙이기 | `experiments/values-kind.yaml`(메모리 2Gi, `maxSurge: 0`, `maxReplicas: 3`, `pullPolicy: Never`) | 없음. 차트 기본값(메모리 3Gi, `maxSurge: 1`, `maxReplicas: 4`), 이미지는 ECR에서 받음 |
| Prometheus 접근 | NodePort를 `localhost:9090`으로 연결 | ClusterIP를 `localhost:19090`으로 port-forward(끊기면 다시 붙음) |
| 격자 부하 경로 | 같은 맥의 k6 → port-forward → 파드 | 맥의 k6 → 인터넷 → EKS API 서버를 거치는 port-forward → 파드. 왕복 지연이 p95에 더해집니다 |
| HPA 부하 경로 | 클러스터 안 k6 파드 → Service | 같음 |
| 실행 조건 기록 | kind·colima 버전 | 노드별 인스턴스 타입·영역·OS 이미지·kubelet, 측정 파드의 CPU 모델과 SIMD 플래그(`scripts/run_conditions.sh`). ECR 주소의 계정 ID는 리포트에 넣기 전에 `<account-id>`로 바꾸고, 남아 있으면 멈춥니다 |
| 스케일아웃 | 이미지가 노드에 이미 있음 | 처음 파드가 뜨는 노드는 ECR에서 이미지를 받는 시간이 들어갑니다 |

## 실행 전에 한 점검 (2026-11-06)

AWS에는 아무 요청도 보내지 않았습니다.

- `make eks-offline-check`: shellcheck 0.11.0(모든 셸 스크립트), actionlint 1.7.12(`ci.yml`, `deploy.yml`), `eksctl utils schema`로 `cluster.yaml` 스키마 검사, `helm lint`, EKS에서 쓰는 값(배포 기본값, 격자 양 끝 칸, HPA)과 kube-prometheus-stack 92.3.1(공통 값 + EKS 값)의 `helm template | kubeconform`(Kubernetes 1.35.0). 모두 통과했습니다.
- AWS CLI와 eksctl 명령: 실제 AWS로 나가는 연결을 막고 로컬 모의 API(moto 5.1.4. EKS 버전·애드온·접근 항목·vCPU 한도 응답은 직접 만든 가짜 값)에 `eksctl create cluster --dry-run`, `make eks-preflight`, `infra/iam/setup-github-oidc.sh`, `make eks-leftovers`(남은 자원을 일부러 만들어 두고 찾는지 확인), `make eks-status`, `infra/teardown.sh`(자격 증명 없음, 클러스터 없음, `--all`)를 돌려 명령 형식과 분기를 확인했습니다. 가짜 값은 실제 지원 여부를 증명하지 않으므로 버전·한도·영역은 `make eks-preflight`가 실제 계정에서 다시 확인합니다. 이 모의 환경은 저장소에 넣지 않았습니다.
- `deploy.yml`이 쓰는 액션 태그(`aws-actions/configure-aws-credentials@v6`, `aws-actions/amazon-ecr-login@v2`, `docker/setup-buildx-action@v4`, `docker/build-push-action@v7`, `azure/setup-helm@v5`)가 있는지, 쓰는 입력·출력 이름이 각 태그의 `action.yml`에 있는지 GitHub API로 확인했습니다.

이 점검에서 찾아 고친 것:

- `infra/teardown.sh`가 자격 증명이 만료된 상태에서 `describe-cluster` 실패를 "클러스터 없음"으로 읽고 삭제를 건너뛰었습니다. 자격 증명을 먼저 확인하고, `ResourceNotFoundException`일 때만 없음으로 봅니다.
- `infra/teardown.sh`가 현재 kubectl 컨텍스트에서 `helm uninstall`과 서비스 삭제를 했습니다. 컨텍스트가 kind면 kind의 릴리스를 지웁니다. 이 클러스터만 가리키는 임시 kubeconfig를 씁니다.
- `infra/teardown.sh`의 `kubectl get svc | while` 파이프가 `pipefail`로 실패하면 `eksctl delete cluster` 전에 스크립트가 끝났습니다. 조회와 반복을 나눴습니다.
- 남은 자원 확인이 클러스터 목록·인스턴스·연결 안 된 볼륨·스택만 출력하고, 무엇이 남아도 0으로 끝났습니다. 로드밸런서·ENI·VPC·NAT 게이트웨이·로그 그룹을 더했고, 남으면 0이 아닌 값으로 끝납니다(`infra/eks/leftovers.sh`).
- 이전 실행 순서는 kube-prometheus-stack을 버전 없이 설치해 kind(92.3.1)와 다른 버전이 들어갈 수 있었고, Prometheus port-forward가 끊겨도 다시 붙지 않았습니다. 버전을 고정하고 끊기면 다시 붙게 했습니다.
- 실행 조건(`conditions.md`)에 ECR 주소가 찍혀 계정 ID가 공개 리포트에 들어갈 수 있었습니다. eksctl이 쓰는 kubeconfig 컨텍스트 이름에는 IAM 사용자 이름이 들어갑니다. 계정 ID를 가리고, 컨텍스트는 별칭 `eks-cpu-sllm`을 씁니다.
- `setup-github-oidc.sh`의 EKS 접근 항목은 API 인증 모드가 필요합니다. dry-run에서 eksctl 기본값이 `API_AND_CONFIG_MAP`인 것을 보고 `cluster.yaml`에 명시했습니다.
- gh 활성 계정이 저장소 관리자가 아니면 `eks-up`의 secret 등록이 실패합니다(점검한 맥의 활성 계정이 그랬습니다). `make eks-preflight`가 관리자 권한을 확인하고 `gh auth switch`를 안내합니다.

2026-12-30에 스크립트를 다시 검토해 고친 것(가짜 `aws`·`eksctl`·`kubectl`을 쓴 테스트 `tests/test_eks_scripts.py`로만 확인했습니다):

- `make eks-down-all`이 ECR 저장소나 배포 역할을 지우지 못해도 "지웠다"고 적고 0으로 끝났습니다. 지운 것, 원래 없던 것, 지우지 못한 것을 나눠 적습니다.
- `infra/teardown.sh`가 `.eks/state.env`를 먼저 지워 `eks-up`이 적어 둔 VPC를 확인하지 못했고, `infra/eks/leftovers.sh`는 VPC·노드 그룹·ECR 조회가 실패해도 "없음"으로 적었습니다.
- `make eks-preflight`가 이 클러스터의 노드까지 사용 중인 vCPU로 세어, 한도가 16이면 `eks-up`을 다시 돌릴 때 막혔습니다. 인스턴스 목록이나 노드 타입의 vCPU 수를 읽지 못했을 때는 0으로 계산해 통과했습니다.
- `make eks-up`이 클러스터 조회 실패를 "클러스터 없음"으로 읽고 생성을 시작했습니다. `ResourceNotFoundException`일 때만 만듭니다.
- `make eks-measure`의 Prometheus port-forward가 실패해도 같은 포트에서 다른 Prometheus가 답하면 그 값을 읽었습니다. 이미 응답하는 포트면 멈춥니다.

## kind 리허설 (2026-11-06)

EKS용 값 중 kind에서도 쓸 수 있는 부분을 별도 kind 클러스터(colima 4 vCPU·8GiB, 노드 1개)에 적용해 동작만 확인하고 클러스터를 지웠습니다. 측정은 다시 하지 않았고, 이미지는 kind 측정에 쓴 `cpu-sllm-k8s:kind`를 새로 빌드하지 않고 넣었습니다.

| 확인한 것 | 결과 |
|---|---|
| kube-prometheus-stack 92.3.1, 공통 값 + EKS 값 | 설치 완료, Prometheus·operator Running, 서비스 ClusterIP |
| 차트 기본값(`deploy.yml`이 배포하는 값: CPU 2, 메모리 3Gi, `pullPolicy: IfNotPresent`) | 파드 Ready(`helm --wait` 약 31초), `/health` 200, `/v1/chat/completions` 200, `/metrics`에 `llamacpp:tokens_predicted_total` |
| `experiments/values-hpa.yaml`로 올림 | HPA가 metrics-server에서 CPU 사용률을 읽음, ServiceMonitor 생성 |
| `infra/eks/common.sh`의 Prometheus port-forward | 준비 확인과 `container_cpu_cfs_periods_total` 확인 통과, kubectl port-forward를 죽인 뒤 다시 붙음, 정지하면 남은 프로세스 없음 |
| 수집기 PromQL(`src/sllmbench/prom.py`) | 다섯 질의 모두 숫자를 돌려줌, 수집 대상 llama-server·kubelet up |
| `scripts/run_conditions.sh`의 클라우드 노드 줄 | 노드에 인스턴스 타입 라벨을 임시로 붙여 출력 확인(arm64에는 `model name`이 없어 CPU 모델은 "확인 불가", SIMD 플래그는 출력). 라벨이 없으면 출력하지 않음 |
| `infra/iam/setup-github-oidc.sh` | 네임스페이스 생성은 kind에, AWS 호출은 모의 API에 보내 끝까지 통과 |
| EKS 가드 | kind kubeconfig를 넣으면 `make eks-measure`가 "EKS가 아니다"로 멈춤 |

리허설에서 빠진 것과 이유: eksctl 클러스터·관리형 노드 그룹·EKS 애드온(vpc-cni, coredns, kube-proxy, metrics-server 애드온. kind는 kindnet과 Helm으로 설치한 metrics-server `--kubelet-insecure-tls`를 씀), IAM OIDC 역할과 EKS 접근 항목, ECR 푸시·풀, `deploy.yml` 실행(OIDC와 ECR이 필요), x86 노드, 노드 두 대 사이의 스케줄링, 인터넷을 거치는 port-forward, k6 부하(측정은 다시 하지 않음).
