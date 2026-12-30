# 비용 메모

이 저장소는 AWS에서 실행한 적이 없다. 아래 단가는 2026-11-06에 AWS 공식 요금 페이지와, 그 페이지가 표를 그릴 때 읽는 AWS 요금 데이터 파일에서 확인한 서울 리전(ap-northeast-2) 온디맨드 값이다. 요금은 바뀌므로 클러스터를 만들기 전에 아래 "다시 확인하는 방법"으로 다시 본다.

| 과금 항목 | 이 구성에서 생기는 것 | 단가 (USD, 2026-11-06 확인) | 출처 | 시간당 |
|---|---|---|---|---:|
| EKS 컨트롤 플레인 | 클러스터 1개 (표준 지원 버전 1.35) | 표준 지원 $0.10/클러스터·시간, 연장 지원 $0.60 | [EKS 요금](https://aws.amazon.com/eks/pricing/) | $0.10 |
| EC2 노드 | `c7i.2xlarge` × 2 (Linux 온디맨드) | $0.4032/시간 | [EC2 온디맨드 요금](https://aws.amazon.com/ec2/pricing/on-demand/), 데이터 ① (게시 2026-11-05T16:26:28Z) | $0.8064 |
| EBS | 노드 루트 볼륨 gp3 30GiB × 2 (eksctl 기본 IOPS 3000, 처리량 125MB/s) | gp3 $0.0912/GB·월 | [EBS 요금](https://aws.amazon.com/ebs/pricing/), 데이터 ② (게시 2026-11-05T16:26:28Z) | $0.0075 (60GB, 월 730시간으로 환산) |
| 퍼블릭 IPv4 | 노드마다 퍼블릭 IP 1개 | 사용 중·유휴 모두 $0.005/시간 | [VPC 요금](https://aws.amazon.com/vpc/pricing/) | $0.01 |
| ECR | 모델 내장 이미지 저장 용량 | $0.10/GB·월 | [ECR 요금](https://aws.amazon.com/ecr/pricing/) 예시 1, 데이터 ③의 `EC2 Container Registry` 항목 (게시 2026-09-11T12:44:25Z) | 용량에 비례(아래) |
| 데이터 전송 | ECR → 같은 리전 노드, 인터넷 → 노드(k6 이미지), 노드 → 인터넷(port-forward 응답) | ECR과 같은 리전 서비스 사이 $0.00/GB, 인터넷 수신 $0.00/GB, 인터넷 송신 $0.126/GB(데이터 ④의 `Next 10 TB` 구간) | [ECR 요금](https://aws.amazon.com/ecr/pricing/), 데이터 ④ (게시 2026-11-03T13:31:47Z) | 송신량에 비례 |
| **합계** | 클러스터가 켜져 있는 동안 | | | **$0.9239 (약 $0.92)** |

요금 데이터 파일(AWS 요금 페이지가 표를 채울 때 내려받는 파일, gzip 압축 JSON):

1. `https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/ec2/USD/current/ec2-ondemand-without-sec-sel/Asia%20Pacific%20(Seoul)/Linux/index.json`의 `c7i 2xlarge Asia Pacific Seoul Linux`
2. `https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/ec2/USD/current/ebs.json`의 `Asia Pacific (Seoul)` → `Storage General Purpose gp3 GB Mo`
3. `https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/ecr/USD/current/ecr.json`의 `Asia Pacific (Seoul)` → `EC2 Container Registry`
4. `https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/datatransfer/USD/current/datatransfer.json`의 `Asia Pacific (Seoul)` → `DataTransfer External Inbound`, `DataTransfer External Outbound Next 10 TB`

넣지 않은 것과 확인하지 못한 것:

- EKS 공개 엔드포인트가 이 계정의 퍼블릭 IPv4 요금에 잡히는지는 확인하지 못해 합계에 넣지 않았다. 실행 뒤 청구서에서 본다.
- 프리 티어나 크레딧은 빼지 않았다.
- 노드 → 인터넷 송신량은 측정하지 않았다. k6가 받는 응답은 요청마다 생성 토큰 128개 이하의 JSON이다.
- ECR 저장 용량: kind용 arm64 이미지를 `docker save`로 묶은 파일이 1.39GB였다. ECR의 amd64 이미지 크기는 `make eks-leftovers`가 바이트로 출력한다. 1.4GB를 한 달 두면 약 $0.14다.
- GitHub Actions 실행(공개 저장소)과 IAM·CloudFormation은 과금 항목이 아니다.

일부러 만들지 않는 것: NAT 게이트웨이(`vpc.nat.gateway: Disable`), LoadBalancer 서비스(서비스는 `ClusterIP`, 접근은 `kubectl port-forward`), CloudWatch 컨트롤 플레인 로그, EBS CSI 드라이버(동적 볼륨 없음).

## 얼마나 켜 두게 되는가

kind에서 같은 다섯 실행에 걸린 시간은 각 리포트의 `host-power.txt`에 적힌 실행 구간 합계로 2시간 17분 44초다(격자 Guaranteed 38분 48초, Burstable 38분 35초, HPA 기본 23분 42초, 격자 재실행 12분 49초, HPA 높인 계단 23분 50초). EKS에서는 여기에 클러스터 생성, 이미지 빌드·푸시, 노드마다 처음 받는 이미지 내려받기, HPA 실험 전 레플리카가 줄어들기를 기다리는 시간(실행마다 최대 15분), 삭제 시간이 더해진다. 이 시간들은 실행하면서 기록한다.

예산은 5시간으로 잡는다: 5 × $0.9239 ≈ $4.62. 켜진 지 4시간(`WARN_HOURS`)이 지나면 `make eks-up`이 띄운 감시가 30분마다 알린다.

## 쓰는 방식

1. `make eks-preflight`: EKS 버전이 표준 지원인지(연장 지원이면 컨트롤 플레인이 시간당 $0.60), vCPU 한도, 예산 알림이 있는지 확인한다.
2. 위 표의 단가가 오래됐으면 다시 확인한다.
3. 예산 알림을 걸어 둔다(아래).
4. `make eks-up` → `make eks-measure` → 같은 날 `make eks-down`. `make eks-down`이 끝에 남은 자원을 확인하고, 남은 것이 있으면 0이 아닌 값으로 끝난다.
5. 다음 측정 계획이 없으면 `make eks-down-all`로 ECR 저장소까지 지운다.

## 예산 알림

`make eks-preflight`는 알림이 하나 이상 걸린 AWS Budgets 예산이 없으면 멈춘다. 콘솔에서 만드는 순서:

1. Billing and Cost Management → Budgets → Create budget
2. 비용 예산(Cost budget), 월 단위, 금액은 위 예산(예: $10)
3. 알림: 실제 비용(Actual)이 금액의 80%를 넘으면 이메일
4. 만든 뒤 `make eks-preflight`의 "5. 예산 알림"이 통과하는지 본다.

예산 알림은 비용이 쌓인 뒤에 오고 몇 시간 늦을 수 있다. 클러스터를 지우는 일은 알림을 기다리지 않고 `make eks-down`으로 한다.

## 다시 확인하는 방법

- EKS: 요금 페이지의 "per cluster per hour" 문장을 본다.
- EC2·EBS·ECR·데이터 전송: 위 데이터 파일을 받아 해당 항목의 `price`를 본다. 파일은 gzip 압축 JSON이다.

```bash
curl -fsS 'https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/ec2/USD/current/ec2-ondemand-without-sec-sel/Asia%20Pacific%20(Seoul)/Linux/index.json' \
  | gunzip | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["manifest"]["hawkFilePublicationDate"], d["regions"]["Asia Pacific (Seoul)"]["c7i 2xlarge Asia Pacific Seoul Linux"]["price"])'
```
