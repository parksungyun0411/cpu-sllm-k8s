#!/usr/bin/env bash
# 클러스터를 지운 뒤 과금될 수 있는 자원이 남았는지 확인한다. AWS에는 읽기 호출만 한다.
# 이 프로젝트에 속한 자원(이름·태그·클러스터 VPC로 찾는 것)이 하나라도 남으면 0이 아닌 값으로 끝난다.
# 리전 전체를 훑는 항목(연결 안 된 EBS 볼륨·Elastic IP)은 다른 용도의 자원도 보일 수 있어 참고로만 출력한다.
#   make eks-leftovers   (make eks-down이 끝에 자동으로 돈다)
set -euo pipefail
# shellcheck source=infra/eks/common.sh
source "$(dirname "$0")/common.sh"

LEFT=0
r() { aws --region "$REGION" "$@"; }
# check <설명> <명령...>: 출력이 비어 있으면 통과, 아니면 남은 자원으로 센다. 명령이 실패해도 확인 실패로 센다.
check() {
  local what="$1" out
  shift
  if ! out="$("$@" 2>&1)"; then
    echo "  [확인 실패] ${what}: ${out}"
    LEFT=1
    return 0
  fi
  out="$(tr '\t' ' ' <<<"$out" | sed '/^ *$/d; /^None$/d')"
  if [[ -z "$out" ]]; then
    echo "  [없음] ${what}"
  else
    echo "  [남음] ${what}:"
    while IFS= read -r line; do echo "      ${line}"; done <<<"$out"
    LEFT=1
  fi
}
info() {
  local what="$1" out
  shift
  out="$("$@" 2>&1 | tr '\t' ' ' | sed '/^ *$/d; /^None$/d' || true)"
  echo "  [참고] ${what}: ${out:-없음}"
}

# unless_missing <오류 이름> <명령...>: 자원이 없다는 오류면 빈 출력으로 통과하고, 다른 오류면 실패한다.
unless_missing() {
  local missing="$1" out
  shift
  if out="$("$@" 2>&1)"; then
    echo "$out"
  elif [[ "$out" != *"$missing"* ]]; then
    echo "$out" >&2
    return 1
  fi
}

echo "남은 자원 확인 (리전 ${REGION}, 클러스터 ${CLUSTER})"
check "EKS 클러스터" unless_missing ResourceNotFoundException \
  r eks describe-cluster --name "$CLUSTER" --query 'cluster.[name,status]' --output text
check "EKS 노드 그룹" unless_missing ResourceNotFoundException \
  r eks list-nodegroups --cluster-name "$CLUSTER" --query nodegroups --output text
check "EC2 인스턴스(태그 eks:cluster-name=${CLUSTER})" \
  r ec2 describe-instances --filters "Name=instance-state-name,Values=pending,running,stopping,stopped" \
  "Name=tag:eks:cluster-name,Values=${CLUSTER}" --query 'Reservations[].Instances[].[InstanceId,InstanceType,State.Name]' --output text
check "EC2 인스턴스(태그 project=cpu-sllm-k8s)" \
  r ec2 describe-instances --filters "Name=instance-state-name,Values=pending,running,stopping,stopped" \
  "Name=tag:project,Values=cpu-sllm-k8s" --query 'Reservations[].Instances[].[InstanceId,InstanceType,State.Name]' --output text

# eksctl이 만든 VPC가 남아 있으면 그 안의 로드밸런서·ENI가 VPC 삭제를 막고 있을 수 있다.
# VPC가 없어졌다면 그 안의 로드밸런서·ENI도 남아 있을 수 없다.
# 태그로 찾은 것에, eks-up이 적어 둔 VPC_ID가 아직 있으면 더한다.
eksctl_vpcs() {
  local vpcs saved
  vpcs="$(r ec2 describe-vpcs --filters "Name=tag:alpha.eksctl.io/cluster-name,Values=${CLUSTER}" \
    --query 'Vpcs[].VpcId' --output text)" || return 1
  saved="$(state_get VPC_ID)"
  if [[ -n "$saved" && "$vpcs" != *"$saved"* ]]; then
    saved="$(unless_missing InvalidVpcID.NotFound \
      r ec2 describe-vpcs --vpc-ids "$saved" --query 'Vpcs[].VpcId' --output text)" || return 1
    vpcs="$vpcs $saved"
  fi
  echo "$vpcs"
}
check "eksctl VPC(태그 alpha.eksctl.io/cluster-name=${CLUSTER} 또는 eks-up이 적어 둔 VPC)" eksctl_vpcs
# 조회 실패는 위에서 이미 확인 실패로 셌다.
for vpc in $(eksctl_vpcs 2>/dev/null || true); do
  check "로드밸런서 ELBv2 (${vpc})" r elbv2 describe-load-balancers \
    --query "LoadBalancers[?VpcId=='${vpc}'].[LoadBalancerName,Type,State.Code]" --output text
  check "로드밸런서 Classic (${vpc})" r elb describe-load-balancers \
    --query "LoadBalancerDescriptions[?VPCId=='${vpc}'].LoadBalancerName" --output text
  check "ENI (${vpc})" r ec2 describe-network-interfaces --filters "Name=vpc-id,Values=${vpc}" \
    --query 'NetworkInterfaces[].[NetworkInterfaceId,Status,Description]' --output text
  check "NAT 게이트웨이 (${vpc})" r ec2 describe-nat-gateways --filter "Name=vpc-id,Values=${vpc}" \
    "Name=state,Values=pending,available,deleting" --query 'NatGateways[].NatGatewayId' --output text
done
check "EBS 볼륨(태그 kubernetes.io/cluster/${CLUSTER})" r ec2 describe-volumes \
  --filters "Name=tag-key,Values=kubernetes.io/cluster/${CLUSTER}" --query 'Volumes[].[VolumeId,State,Size]' --output text
check "EBS 볼륨(태그 eks:cluster-name=${CLUSTER})" r ec2 describe-volumes \
  --filters "Name=tag:eks:cluster-name,Values=${CLUSTER}" --query 'Volumes[].[VolumeId,State,Size]' --output text
check "CloudFormation 스택 eksctl-${CLUSTER}-*" r cloudformation list-stacks \
  --query "StackSummaries[?starts_with(StackName, 'eksctl-${CLUSTER}-') && StackStatus!='DELETE_COMPLETE'].[StackName,StackStatus]" --output text
check "CloudWatch 로그 그룹 /aws/eks/${CLUSTER}" r logs describe-log-groups \
  --log-group-name-prefix "/aws/eks/${CLUSTER}" --query 'logGroups[].[logGroupName,storedBytes]' --output text

info "연결 안 된 EBS 볼륨(리전 전체)" r ec2 describe-volumes --filters Name=status,Values=available \
  --query 'Volumes[].[VolumeId,Size,CreateTime]' --output text
info "연결 안 된 Elastic IP(리전 전체)" r ec2 describe-addresses --query 'Addresses[?AssociationId==null].PublicIp' --output text
# ECR 저장소는 eks-down이 일부러 남긴다. 남아 있어도 실패로 세지 않지만 과금되는 것은 적는다.
if ! ecr="$(unless_missing RepositoryNotFoundException r ecr describe-images --repository-name "$ECR_REPO" \
  --query '[length(imageDetails), sum(imageDetails[].imageSizeInBytes)]' --output text 2>&1)"; then
  echo "  [확인 실패] ECR 저장소 ${ECR_REPO}: ${ecr}"
  LEFT=1
elif [[ -n "$ecr" ]]; then
  echo "  [참고] ECR ${ECR_REPO} 이미지 수와 합계 바이트: $(tr '\t' ' ' <<<"$ecr")"
else
  echo "  [없음] ECR 저장소 ${ECR_REPO}"
fi
info "IAM 역할 ${ROLE_NAME}(과금 없음, 지우려면 make eks-down-all)" \
  unless_missing NoSuchEntity aws iam get-role --role-name "$ROLE_NAME" --query Role.RoleName --output text

if (( LEFT )); then
  echo "과금될 수 있는 자원이 남았거나 확인하지 못한 항목이 있다. 위 [남음]·[확인 실패]를 콘솔에서 확인하고 지운다."
  exit 1
fi
if [[ -n "$ecr" ]]; then
  echo "클러스터 쪽 과금 자원은 남아 있지 않다. ECR 저장소(${ECR_REPO})는 저장 용량만큼 월 과금된다(지우려면 make eks-down-all)."
else
  echo "이 프로젝트의 과금 자원이 남아 있지 않다."
fi
