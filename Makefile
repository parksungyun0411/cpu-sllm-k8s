# EKS 측정 순서. 비용은 eks-up부터 eks-down까지 붙는다(infra/COST.md).
#   make eks-preflight     도구·자격 증명·리전·노드 타입·vCPU 한도·EKS 버전·예산 알림·GitHub 권한 확인
#   make eks-up            클러스터 → OIDC 역할·ECR → Prometheus → 이미지 빌드·ECR 푸시 (먼저 eks-preflight를 돈다)
#   make eks-measure       kind와 같은 다섯 실행 → reports/eks-<실험>-<UTC 시각>/
#   make eks-down          클러스터 삭제 → 남은 과금 자원 확인
#   make eks-down-all      위에 더해 ECR 저장소와 GitHub 배포 역할까지 삭제
#   make eks-status        켜진 시간과 노드 수
#   make eks-leftovers     남은 과금 자원만 다시 확인
#   make eks-offline-check AWS 없이 하는 정적 검사(docker 이미지로 shellcheck·actionlint·kubeconform, eksctl 스키마)

.PHONY: eks-preflight eks-up eks-measure eks-down eks-down-all eks-status eks-leftovers eks-offline-check

eks-preflight:
	infra/eks/preflight.sh

eks-up: eks-preflight
	infra/eks/up.sh

eks-measure:
	infra/eks/measure.sh

eks-down:
	infra/teardown.sh

eks-down-all:
	infra/teardown.sh --all

eks-status:
	infra/eks/status.sh

eks-leftovers:
	infra/eks/leftovers.sh

eks-offline-check:
	infra/eks/offline-check.sh
