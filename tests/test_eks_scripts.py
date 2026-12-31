"""EKS 스크립트를 가짜 aws·eksctl·kubectl로 돌려, 실패한 호출을 "없음"이나 "지웠다"로 읽지 않는지 확인한다.

실제 AWS에는 요청하지 않는다. 가짜 응답은 분기만 확인하며 실제 API의 응답과 권한은 증명하지 않는다.
"""

import os
import re
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
STUB = r"""#!/usr/bin/env bash
name="${0##*/}"
call="$name $*"
if [[ "$call" =~ ^(.*)--region\ [a-z0-9-]+\ ?(.*)$ ]]; then call="${BASH_REMATCH[1]}${BASH_REMATCH[2]}"; fi
echo "$call" >> "$STUB_LOG"
# 어느 클러스터에 붙는지도 남긴다.
case "$name" in kubectl | helm) echo "$KUBECONFIG" >> "$STUB_LOG.kubeconfig" ;; esac
# 변수 $1에 적은 답을 부를 때마다 하나씩 준다. 마지막 답은 되풀이한다.
reply() {
  local answers n
  read -ra answers <<< "${!1}"
  echo >> "$STUB_LOG.$1"
  n="$(grep -c '' "$STUB_LOG.$1")"
  (( n <= ${#answers[@]} )) || n=${#answers[@]}
  echo "${answers[n - 1]}"
}
error() { echo "An error occurred ($1) when calling the operation" >&2; exit 254; }
# ANSWERS: 줄마다 "명령 앞부분|종료 코드|출력". 맞는 줄이 있으면 아래 기본 답 대신 쓴다.
while IFS='|' read -r prefix code answer; do
  if [[ -n "$prefix" && "$call" == "$prefix"* ]]; then
    [[ "$code" == 0 ]] || exec >&2
    [[ -z "$answer" ]] || printf '%b\n' "$answer"
    exit "$code"
  fi
done <<< "$ANSWERS"
if [[ "$name" == aws && -n "$AWS_FAIL" && "$call" == "aws $AWS_FAIL"* ]]; then error AccessDeniedException; fi
case "$call" in
  "aws --version") echo "aws-cli/2.0" ;;
  "aws sts get-caller-identity"*Arn*) echo "arn:aws:iam::123456789012:user/x" ;;
  "aws sts get-caller-identity"*) echo 123456789012 ;;
  "aws eks describe-cluster-versions"*) echo STANDARD_SUPPORT ;;
  "aws eks describe-addon-versions"*) echo v1 ;;
  "aws eks describe-cluster "* | "aws eks list-nodegroups"*)
    [[ -n "$CLUSTER_STATUS" && ! -e "$STUB_LOG.cluster-deleted" ]] || error ResourceNotFoundException
    echo "$CLUSTER_STATUS" ;;
  "aws ec2 describe-vpcs --vpc-ids "*) [[ -n "$SAVED_VPC_EXISTS" ]] || error InvalidVpcID.NotFound; echo vpc-saved ;;
  "aws ecr delete-repository"*) touch "$STUB_LOG.ecr-deleted" ;;
  "aws ecr describe-"*)
    [[ -n "$ECR_IMAGES" && ! -e "$STUB_LOG.ecr-deleted" ]] || error RepositoryNotFoundException
    echo "$ECR_IMAGES" ;;
  "aws iam "*) error NoSuchEntity ;;
  "aws ec2 describe-regions"*) echo opt-in-not-required ;;
  "aws ec2 describe-instance-type-offerings"*) printf 'a\tc\n' ;;
  "aws ec2 describe-instance-types"*) echo 8 ;;
  "aws ec2 describe-instances"*Tags*) printf '%b' "$INSTANCES" ;;
  "aws ec2 describe-instances"*"].InstanceType "*) printf '%b' "$INSTANCES" | cut -f1 ;;
  "aws service-quotas "*) echo "$QUOTA" ;;
  "aws budgets describe-budgets"*) echo budget ;;
  "aws budgets describe-notifications"*) echo 1 ;;
  "eksctl version" | "helm version "*) echo v1.2.3 ;;
  "eksctl create cluster "*--dry-run*) printf 'availabilityZones:\n- a\n- c\n' ;;
  "eksctl create cluster "*) exit 1 ;;
  "eksctl delete cluster "*) touch "$STUB_LOG.cluster-deleted" ;;
  "aws eks update-kubeconfig "*) touch "$(sed 's/.*--kubeconfig \([^ ]*\).*/\1/' <<< "$call")" ;;
  "curl "*"/-/ready") [[ "$(reply PROM_READY)" == yes ]] ;;
  "curl "*"/api/v1/query"*) echo "{\"data\":{\"result\":$SERIES}}" ;;
  "date +%s") if [[ -n "$CLOCK" ]]; then reply CLOCK; else exec /bin/date +%s; fi ;;
  "date "*) exec /bin/date "$@" ;;
  "uv run sllmbench-report "*--out*)
    mkdir -p "${@: -1}"
    cat "$(sed 's/.*--conditions \([^ ]*\).*/\1/' <<< "$call")" > "${@: -1}/REPORT.md"
    echo "$LEAK" >> "${@: -1}/REPORT.md" ;;
  "kubectl config view "*) echo "$API_SERVER" ;;
  "kubectl version "*) echo '{"clientVersion":{"gitVersion":"v1.35.0"}}' ;;
  "gh api "*) echo true ;;
  "gh run list "*) found="$(reply RUNS)"; echo "${found#-}" ;;
  # 진짜 port-forward처럼 누가 끝낼 때까지 떠 있는다.
  "kubectl "*" port-forward "*) echo $$ >> "$STUB_LOG.port-forward"; exec /bin/sleep 60 ;;
  "lsof "*) exit 1 ;;
  "pmset "*) echo "AC Power" ;;
esac
"""


@pytest.fixture
def repo(tmp_path):
    """스크립트와 그것이 읽는 파일의 사본. 상태 파일(.eks/)도 사본에 생긴다."""
    shutil.copytree(ROOT / "infra", tmp_path / "repo" / "infra")
    # up.sh가 백그라운드로 띄우는 감시가 테스트 뒤에 남지 않게 한다.
    (tmp_path / "repo" / "infra" / "eks" / "watchdog.sh").write_text("#!/bin/sh\n")
    return tmp_path / "repo"


@pytest.fixture
def run_script(tmp_path, repo):
    stub_bin, stub = tmp_path / "bin", tmp_path / "stub"
    stub_bin.mkdir()
    stub.write_text(STUB)
    stub.chmod(0o755)
    names = ["aws", "caffeinate", "curl", "date", "eksctl", "gh", "helm", "k6", "kubectl"]
    for name in [*names, "lsof", "osascript", "pmset", "uv"]:
        (stub_bin / name).symlink_to(stub)
    # SLEEPS번 자고 나면 상태 파일을 지운다(감시를 끝내는 make eks-down의 몫).
    (stub_bin / "sleep").write_text(
        '#!/bin/sh\necho >> "$STUB_LOG.sleeps"\n'
        '[ "$(grep -c "" "$STUB_LOG.sleeps")" != "$SLEEPS" ] || rm -f .eks/state.env\n'
    )
    (stub_bin / "sleep").chmod(0o755)
    log = tmp_path / "calls.log"

    def run(*command, **stub_env):
        env = {k: v for k, v in os.environ.items() if k != "KUBECONFIG"} | {
            "PATH": f"{stub_bin}{os.pathsep}{os.environ['PATH']}",
            "STUB_LOG": str(log),
            "AWS_FAIL": "",
            "ANSWERS": "",
            "SLEEPS": "",
            "PROM_READY": "yes",
            "RUNS": "-",
            "SERIES": '[{"value":[0,"5"]}]',
            "CLOCK": "",
            "LEAK": "",
            "CLUSTER_STATUS": "",
            "SAVED_VPC_EXISTS": "",
            "ECR_IMAGES": "",
            "INSTANCES": "",
            "QUOTA": "16.0",
            "API_SERVER": "https://ABC.gr7.ap-northeast-2.eks.amazonaws.com",
        }
        for old in tmp_path.glob("calls.log.*"):
            old.unlink()
        log.write_text("")
        done = subprocess.run(
            ["bash", *command],
            cwd=repo,
            env=env | stub_env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        return done, log.read_text()

    return run


@pytest.fixture
def state(repo):
    (repo / ".eks").mkdir()
    path = repo / ".eks" / "state.env"
    path.write_text("CREATED_AT=1\nVPC_ID=vpc-saved\n")
    return path


NO_COST = "이 프로젝트의 과금 자원이 남아 있지 않다."


def test_leftovers_passes_when_nothing_remains(run_script):
    done, calls = run_script("infra/eks/leftovers.sh")
    assert done.returncode == 0, done.stdout
    assert "[남음]" not in done.stdout
    assert done.stdout.splitlines()[-1] == NO_COST
    assert "[없음] ECR 저장소" in done.stdout
    assert "elbv2" not in calls  # VPC가 없으면 그 안의 자원도 없다
    assert "--vpc-ids" not in calls  # eks-up이 적어 둔 VPC가 없다


def test_leftovers_counts_the_recorded_vpc_once(run_script, state):
    answers = "aws ec2 describe-vpcs --filters|0|vpc-saved"
    done, calls = run_script("infra/eks/leftovers.sh", ANSWERS=answers)
    assert done.stdout.count("ENI (vpc-saved)") == 1
    assert "--vpc-ids" not in calls


def test_leftovers_goes_on_when_a_reference_lookup_fails(run_script):
    """참고로만 적는 항목은 조회에 실패해도 판정을 바꾸지 않는다. 실패한 이유는 적는다."""
    done, _ = run_script("infra/eks/leftovers.sh", AWS_FAIL="ec2 describe-addresses")
    assert done.returncode == 0, done.stdout
    assert "[참고] 연결 안 된 Elastic IP(리전 전체): An error occurred" in done.stdout


VPC = "aws ec2 describe-vpcs --filters|0|vpc-1\n"
STATES = "Name=instance-state-name,Values=pending,running,stopping,stopped"


@pytest.mark.parametrize(
    ("answers", "what"),
    [
        ("aws eks describe-cluster |0|cpu-sllm ACTIVE", "EKS 클러스터"),
        ("aws eks list-nodegroups|0|ng-1", "EKS 노드 그룹"),
        (
            f"aws ec2 describe-instances --filters {STATES} Name=tag:eks|0|i-1",
            "EC2 인스턴스(태그 eks",
        ),
        (
            f"aws ec2 describe-instances --filters {STATES} Name=tag:project|0|i-1",
            "EC2 인스턴스(태그 project",
        ),
        (VPC, "eksctl VPC"),
        (VPC + "aws elbv2|0|lb", "로드밸런서 ELBv2 (vpc-1)"),
        (VPC + "aws elb |0|lb", "로드밸런서 Classic (vpc-1)"),
        (VPC + "aws ec2 describe-network-interfaces|0|eni-1", "ENI (vpc-1)"),
        (VPC + "aws ec2 describe-nat-gateways|0|nat-1", "NAT 게이트웨이 (vpc-1)"),
        ("aws ec2 describe-volumes --filters Name=tag-key|0|vol-1", "EBS 볼륨(태그 kubernetes.io"),
        (
            "aws ec2 describe-volumes --filters Name=tag:eks|0|vol-1",
            "EBS 볼륨(태그 eks:cluster-name",
        ),
        ("aws cloudformation|0|eksctl-cpu-sllm-cluster", "CloudFormation 스택"),
        ("aws logs|0|/aws/eks/cpu-sllm/cluster", "CloudWatch 로그 그룹"),
    ],
)
def test_leftovers_fails_when_a_resource_of_this_project_remains(run_script, answers, what):
    done, _ = run_script("infra/eks/leftovers.sh", ANSWERS=answers)
    assert done.returncode != 0
    assert f"[남음] {what}" in done.stdout
    assert NO_COST not in done.stdout


def test_leftovers_only_mentions_resources_it_cannot_attribute(run_script):
    """태그 없는 볼륨과 주소는 다른 용도일 수 있어 참고로만 적는다. None은 빈 결과다."""
    done, _ = run_script(
        "infra/eks/leftovers.sh",
        ANSWERS="aws ec2 describe-volumes --filters Name=status|0|vol-9\naws logs|0|None\n",
    )
    assert done.returncode == 0, done.stdout
    assert "[참고] 연결 안 된 EBS 볼륨(리전 전체): vol-9" in done.stdout


def test_teardown_all_reports_what_it_deleted(run_script):
    done, _ = run_script("infra/teardown.sh", "--all", ECR_IMAGES="1\t1390000000")
    assert done.returncode == 0, done.stderr
    assert "지웠다: ECR 저장소" in done.stdout
    # 원래 없던 것은 지웠다고 하지 않는다.
    assert "이미 없다: IAM 역할 정책" in done.stdout and "이미 없다: IAM 역할 cpu" in done.stdout
    assert NO_COST in done.stdout


def test_teardown_all_does_not_fail_on_a_repository_already_gone(run_script):
    gone = "aws ecr delete-repository|254|An error occurred (RepositoryNotFoundException)"
    done, _ = run_script("infra/teardown.sh", "--all", ANSWERS=gone)
    assert done.returncode == 0, done.stderr
    assert "이미 없다: ECR 저장소" in done.stdout


@pytest.mark.parametrize("failing", ["ecr delete-repository", "iam delete-role "])
def test_teardown_all_fails_when_a_delete_fails(run_script, failing):
    done, _ = run_script("infra/teardown.sh", "--all", AWS_FAIL=failing, ECR_IMAGES="1\t1390000000")
    assert done.returncode != 0
    assert "지우지 못했다" in done.stderr
    assert "AccessDeniedException" in done.stderr
    # 하나가 실패해도 남은 자원 확인까지 간다.
    assert "남은 자원 확인" in done.stdout


def test_leftovers_says_when_ecr_images_remain(run_script):
    """기본 eks-down은 ECR을 남긴다. 남은 저장 용량이 과금되는데 과금 자원이 없다고 하지 않는다."""
    done, _ = run_script("infra/eks/leftovers.sh", ECR_IMAGES="1\t1390000000")
    assert done.returncode == 0, done.stderr
    assert "1 1390000000" in done.stdout
    assert NO_COST not in done.stdout
    assert "저장 용량만큼 월 과금" in done.stdout.splitlines()[-1]


@pytest.mark.parametrize(
    "failing",
    [
        "eks describe-cluster",
        "eks list-nodegroups",
        "ec2 describe-vpcs",
        "ec2 describe-vpcs --filters",
        "ec2 describe-vpcs --vpc-ids",
        "ec2 describe-instances",
        "ecr describe-",
    ],
)
def test_leftovers_fails_when_a_lookup_fails(run_script, state, failing):
    """조회에 실패한 항목을 "없음"으로 적지 않는다."""
    done, _ = run_script("infra/eks/leftovers.sh", AWS_FAIL=failing)
    assert done.returncode != 0
    assert "  [확인 실패] " in done.stdout
    assert "  [남음] " not in done.stdout
    assert NO_COST not in done.stdout


def test_teardown_checks_the_vpc_recorded_by_eks_up(run_script, state):
    """태그로 찾지 못한 VPC도 eks-up이 적어 둔 ID로 찾는다. 상태 파일은 그 확인이 끝난 뒤에 지운다."""
    done, _ = run_script("infra/teardown.sh", SAVED_VPC_EXISTS="1")
    assert done.returncode != 0
    assert "[남음] eksctl VPC" in done.stdout
    # 다시 확인할 때 쓰게 VPC_ID만 남긴다. 클러스터는 없으므로 켜진 시각은 남기지 않는다.
    assert state.read_text() == "VPC_ID=vpc-saved\n"
    done, _ = run_script("infra/teardown.sh")
    assert done.returncode == 0, done.stderr
    assert "켜진 지" not in done.stdout
    assert not state.exists()


def test_teardown_clears_the_cluster_before_deleting_it(run_script, repo, state, tmp_path):
    """로드밸런서 서비스와 볼륨을 먼저 지우지 않으면 클러스터를 지운 뒤에도 남아 과금된다."""
    watchdog = subprocess.Popen(["sleep", "60"])
    (repo / ".eks" / "watchdog.pid").write_text(str(watchdog.pid))
    (repo / ".eks" / "kubeconfig").touch()
    done, calls = run_script(
        "infra/teardown.sh", CLUSTER_STATUS="ACTIVE", ANSWERS="kubectl get svc|0|ingress nginx"
    )
    assert done.returncode == 0, done.stderr
    steps = [
        "helm uninstall llm -n llm",
        "helm uninstall kps -n monitoring",
        "kubectl -n ingress delete svc nginx",
        "kubectl delete pvc --all -A",
        "eksctl delete cluster --name cpu-sllm",
    ]
    assert [calls.index(s) for s in steps] == sorted(calls.index(s) for s in steps)
    assert watchdog.wait(timeout=5) != 0  # 감시를 끝낸다
    assert list((repo / ".eks").iterdir()) == []
    assert "ecr delete-repository" not in calls  # --all일 때만 지운다
    assert "켜진 지" in done.stdout
    # 사용자의 kubeconfig가 아니라 이 클러스터만 담은 임시 파일로 붙고, 끝나면 그 파일을 지운다.
    (config,) = set((tmp_path / "calls.log.kubeconfig").read_text().splitlines())
    assert f"aws eks update-kubeconfig --name cpu-sllm --kubeconfig {config} " in calls
    assert not Path(config).exists()


@pytest.mark.parametrize("answer", ["1|", "0|"])
def test_teardown_goes_on_without_a_load_balancer_list(run_script, answer):
    done, calls = run_script(
        "infra/teardown.sh", CLUSTER_STATUS="ACTIVE", ANSWERS=f"kubectl get svc|{answer}"
    )
    assert done.returncode == 0, done.stderr
    assert "delete svc" not in calls
    assert "kubectl delete pvc" in calls and "eksctl delete cluster" in calls


def test_teardown_deletes_the_cluster_even_if_its_api_does_not_answer(run_script):
    done, calls = run_script(
        "infra/teardown.sh", CLUSTER_STATUS="ACTIVE", ANSWERS="kubectl get --raw|1|"
    )
    assert done.returncode == 0, done.stderr
    assert "쿠버네티스 쪽 정리를 건너뛴다" in done.stdout
    assert "helm uninstall" not in calls and "eksctl delete cluster" in calls


@pytest.mark.parametrize("failing", ["sts get-caller-identity", "eks describe-cluster"])
def test_teardown_stops_when_it_cannot_tell_if_the_cluster_is_on(run_script, state, failing):
    done, calls = run_script("infra/teardown.sh", "--all", AWS_FAIL=failing)
    assert done.returncode != 0
    assert "없다" not in done.stdout and "delete" not in calls
    assert state.read_text().startswith("CREATED_AT=1")


OWN_NODES = "c7i.2xlarge\tcpu-sllm\n" * 2


def test_preflight_does_not_count_its_own_nodes(run_script):
    """eks-up은 중간에 실패하면 다시 돌린다. 이미 뜬 자기 노드 때문에 한도가 모자란다고 멈추지 않는다."""
    done, _ = run_script("infra/eks/preflight.sh", INSTANCES=OWN_NODES, CLUSTER_STATUS="ACTIVE")
    assert done.returncode == 0, done.stdout
    assert "[통과] vCPU 한도 16" in done.stdout


def test_preflight_counts_other_instances(run_script):
    done, _ = run_script(
        "infra/eks/preflight.sh", INSTANCES=OWN_NODES + "m5.large\tNone\np4d.24xlarge\tNone\n"
    )
    assert done.returncode != 0
    # p4d는 다른 한도(P 계열)를 쓰므로 세지 않는다.
    assert "[실패] vCPU 한도 16, 사용 중 8" in done.stdout


@pytest.mark.parametrize(
    ("failing", "message"),
    [
        ("ec2 describe-instance-types", "vCPU 수를 읽지 못해"),
        ("ec2 describe-instances", "인스턴스를 읽지 못해"),
        ("service-quotas", "vCPU 한도(L-1216C47A)를 읽지 못했다"),
        ("eks describe-cluster ", "클러스터 상태를 읽지 못했다"),
    ],
)
def test_preflight_fails_when_a_lookup_fails(run_script, failing, message):
    """읽지 못한 값을 0이나 "없음"으로 계산해 통과시키지 않는다."""
    done, _ = run_script("infra/eks/preflight.sh", AWS_FAIL=failing)
    assert done.returncode != 0
    assert re.search(rf"\[실패\] .*{re.escape(message)}", done.stdout)


def test_preflight_passes_with_everything_in_place(run_script, state):
    """아래 테스트의 기준. 다른 한도를 쓰는 인스턴스(g5)는 세지 않는다."""
    done, _ = run_script("infra/eks/preflight.sh", INSTANCES="g5.xlarge\tNone\n")
    assert done.returncode == 0, done.stdout
    assert "[실패]" not in done.stdout and "[주의]" not in done.stdout
    assert "<account-id>" in done.stdout and "123456789012" not in done.stdout
    assert "가 켜진 지" in done.stdout
    for passed in [
        "eksctl v",
        "kubectl 1.35 (서버 1.35)",
        "helm v",
        "EKS 1.35: 표준 지원",
        "알림이 걸린 예산: budget",
        "gh 계정이 parksungyun0411/cpu-sllm-k8s 관리자다",
        "main 브랜치에 deploy.yml 있음",
        "eksctl dry-run 통과. 펼친 설정: .eks/dryrun.yaml (영역 2개)",
        "infra/COST.md 단가 칸이 채워져 있다",
    ]:
        assert f"[통과] {passed}" in done.stdout
    assert ("[통과] 전원 어댑터 연결" in done.stdout) == (sys.platform == "darwin")


@pytest.mark.parametrize("query", ["", " --query Account"])
def test_preflight_stops_without_credentials(run_script, query):
    done, _ = run_script("infra/eks/preflight.sh", AWS_FAIL=f"sts get-caller-identity{query}")
    assert done.returncode != 0
    assert done.stdout.endswith("여기서 멈춘다.\n")


def test_preflight_fails_when_the_caller_cannot_be_read(run_script):
    done, _ = run_script("infra/eks/preflight.sh", AWS_FAIL="sts get-caller-identity --query Arn")
    assert done.returncode != 0


@pytest.mark.parametrize(
    ("answers", "message"),
    [
        ("aws --version|0|aws-cli/1.42.0", "aws CLI v2가 필요하다"),
        ("uv run --frozen sllmbench-report|1|", "uv sync를 먼저 실행한다"),
        ("lsof -nP -iTCP:8080|0|", "로컬 포트 8080를 이미 쓰고 있다"),
        ("lsof -nP -iTCP:19090|0|", "로컬 포트 19090를 이미 쓰고 있다"),
        ("aws sts get-caller-identity|255|", "aws sts get-caller-identity 실패"),
        ("aws ec2 describe-regions|0|not-opted-in", "상태: not-opted-in"),
        ("aws ec2 describe-regions|255|", "상태: error"),
        ("aws ec2 describe-instance-type-offerings|0|a", "영역이 1개다"),
        ("aws ec2 describe-instance-type-offerings|255|", "영역이 0개다"),
        ("aws ec2 describe-instance-types|0|None", "vCPU 수를 읽지 못해"),
        ("aws service-quotas|0|None", "vCPU 한도(L-1216C47A)를 읽지 못했다"),
        ("aws service-quotas|0|15.0", "vCPU 한도 15, 사용 중 0로 필요한 16를"),
        ("aws eks describe-cluster-versions|0|EXTENDED_SUPPORT", "상태: EXTENDED_SUPPORT"),
        ("aws eks describe-cluster-versions|255|", "상태: error"),
        ("aws eks describe-addon-versions|0|None", "metrics-server 애드온을 찾지 못했다"),
        ("aws eks describe-addon-versions|255|", "metrics-server 애드온을 찾지 못했다"),
        ("aws budgets describe-budgets|0|", "알림이 걸린 AWS Budgets 예산이 없다"),
        ("aws budgets describe-budgets|255|", "알림이 걸린 AWS Budgets 예산이 없다"),
        ("aws budgets describe-notifications|0|0", "알림이 걸린 AWS Budgets 예산이 없다"),
        ("aws budgets describe-notifications|255|", "알림이 걸린 AWS Budgets 예산이 없다"),
        ("gh api repos/parksungyun0411/cpu-sllm-k8s --jq|0|false", "관리자 권한이 없다"),
        ("gh api repos/parksungyun0411/cpu-sllm-k8s --jq|1|", "관리자 권한이 없다"),
        ("gh api repos/parksungyun0411/cpu-sllm-k8s/contents|1|", "deploy.yml을 찾지 못했다"),
        ("eksctl create cluster|1|", "eksctl dry-run 실패"),
    ],
)
def test_preflight_fails_on_each_missing_condition(run_script, answers, message):
    done, _ = run_script("infra/eks/preflight.sh", ANSWERS=answers)
    assert done.returncode != 0
    assert re.search(rf"\[실패\] .*{re.escape(message)}", done.stdout)
    assert "사전 점검 통과" not in done.stdout


@pytest.mark.parametrize("tool", ["aws", "eksctl", "helm", "kubectl"])
def test_preflight_fails_when_a_tool_is_missing(run_script, tmp_path, tool):
    if shutil.which(tool, path="/usr/bin:/bin"):
        pytest.skip(f"{tool}이 시스템 폴더에 있어 없는 상태를 만들 수 없다")
    (tmp_path / "bin" / tool).unlink()
    done, _ = run_script("infra/eks/preflight.sh", PATH=f"{tmp_path / 'bin'}:/usr/bin:/bin")
    assert done.returncode != 0
    # 없는 도구의 버전은 보지 않고 다음 항목으로 넘어간다.
    tools, following, _ = done.stdout.partition("2. AWS 자격 증명")
    assert following
    assert re.findall(rf"^  \[(.*)\] {tool}(.*)$", tools, re.MULTILINE) == [("실패", " 없음")]


@pytest.mark.parametrize(
    ("answers", "message"),
    [
        ('kubectl version|0|{"clientVersion":{"gitVersion":"v1.30.2"}}', "kubectl 1.30는 서버"),
        ('kubectl version|0|{"clientVersion":{"gitVersion":"v2.35.0"}}', "kubectl 2.35는 서버"),
        ("aws sts get-caller-identity --query Arn|0|arn:aws:iam::123456789012:root", "루트 사용자"),
        ("aws eks describe-cluster |0|{}", "이미 있다"),
        pytest.param(
            "pmset|0|Battery Power",
            "배터리로 돌고 있다",
            marks=pytest.mark.skipif(sys.platform != "darwin", reason="macOS에서만 본다"),
        ),
    ],
)
def test_preflight_warns_without_stopping(run_script, answers, message):
    done, _ = run_script("infra/eks/preflight.sh", ANSWERS=answers)
    assert done.returncode == 0, done.stdout
    assert re.search(rf"\[주의\] .*{re.escape(message)}", done.stdout)


def test_preflight_warns_when_prices_are_not_filled_in(run_script, repo):
    with (repo / "infra" / "COST.md").open("a") as f:
        f.write("| 확인 전 |\n")
    done, _ = run_script("infra/eks/preflight.sh")
    assert done.returncode == 0, done.stdout
    assert "[주의] infra/COST.md에 '확인 전'" in done.stdout


@pytest.mark.parametrize(
    ("hours", "repeat", "alerts"),
    [("4", "1800", 1), ("4", "0", 3), ("6", "0", 0)],
    ids=["once-per-interval", "repeats", "not-yet"],
)
def test_watchdog_warns_after_the_limit_until_the_state_file_is_gone(
    run_script, repo, state, hours, repeat, alerts
):
    shutil.copy(ROOT / "infra/eks/watchdog.sh", repo / "infra/eks/watchdog.sh")
    state.write_text(f"CREATED_AT={int(time.time()) - 5 * 3600 - 120}\n")
    done, calls = run_script(
        "infra/eks/watchdog.sh", WARN_HOURS=hours, WATCHDOG_REPEAT=repeat, SLEEPS="3"
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.count("가 켜진 지 5시간 2분") == alerts
    assert calls.count("osascript") == (alerts if sys.platform == "darwin" else 0)
    assert "감시를 끝낸다" in done.stdout


def test_status_reports_hours_and_the_limit(run_script, repo, state):
    created = datetime.fromtimestamp(time.time() - 5 * 3600 - 120, UTC).isoformat()
    answers = f"aws eks describe-cluster |0|ACTIVE\\t{created}\naws eks list-nodegroups|0|ng-1\n"
    done, calls = run_script("infra/eks/status.sh", ANSWERS=answers)
    assert done.returncode == 0, done.stderr
    assert "ACTIVE" in done.stdout and "켜진 지 5시간 2분" in done.stdout
    assert "!! 경고 기준 4시간을 넘었다" in done.stdout
    assert "켜짐 감시: 꺼짐" in done.stdout
    assert "--nodegroup-name ng-1" in calls and "kubectl get nodes" not in calls
    (repo / ".eks" / "watchdog.pid").write_text(str(os.getpid()))
    (repo / ".eks" / "kubeconfig").touch()
    done, calls = run_script("infra/eks/status.sh", ANSWERS=answers, WARN_HOURS="6")
    assert "!! 경고" not in done.stdout and "켜짐 감시: 동작 중" in done.stdout
    assert "kubectl get nodes" in calls


def test_status_tells_a_missing_cluster_from_a_failed_lookup(run_script):
    done, _ = run_script("infra/eks/status.sh")
    assert done.returncode == 0
    assert "없음" in done.stdout
    done, _ = run_script("infra/eks/status.sh", AWS_FAIL="eks describe-cluster")
    assert done.returncode != 0
    assert "클러스터 상태를 읽지 못했다" in done.stderr and "없음" not in done.stdout
    assert "Traceback" not in done.stderr  # 읽지 못한 답을 생성 시각으로 풀지 않는다


def test_status_goes_on_without_nodes(run_script, repo, state):
    (repo / ".eks" / "kubeconfig").touch()
    answers = (
        "aws eks describe-cluster |0|ACTIVE\t2026-01-01T00:00:00+00:00\n"
        "aws eks list-nodegroups|0|\\n\nkubectl get nodes|1|refused\n"  # 노드 그룹이 없으면 빈 줄
    )
    done, calls = run_script("infra/eks/status.sh", ANSWERS=answers)
    assert done.returncode == 0, done.stderr
    assert "describe-nodegroup" not in calls
    assert "노드 목록을 읽지 못했다." in done.stdout and "켜짐 감시: 꺼짐" in done.stdout


def test_status_fails_when_node_groups_cannot_be_read(run_script):
    answers = "aws eks describe-cluster |0|ACTIVE\t2026-01-01T00:00:00+00:00"
    done, _ = run_script("infra/eks/status.sh", ANSWERS=answers, AWS_FAIL="eks list-nodegroups")
    assert done.returncode != 0
    assert "AccessDeniedException" in done.stderr


def test_up_does_not_create_when_cluster_lookup_fails(run_script, repo):
    done, calls = run_script("infra/eks/up.sh", AWS_FAIL="eks describe-cluster")
    assert done.returncode != 0
    assert "클러스터 상태를 읽지 못했다" in done.stderr
    assert "eksctl create cluster" not in calls
    assert not (repo / ".eks" / "state.env").exists()


def test_up_creates_when_there_is_no_cluster(run_script, repo):
    before = int(time.time())
    done, calls = run_script("infra/eks/up.sh")
    assert "eksctl create cluster" in calls
    # 만드는 동안에도 과금되므로 시각을 먼저 적고 감시를 켠다.
    state = dict(s.split("=", 1) for s in (repo / ".eks/state.env").read_text().splitlines())
    assert before <= int(state["CREATED_AT"]) <= time.time()
    assert state["CREATED_AT_SOURCE"] == "local-before-create"
    assert done.stdout.count("켜짐 감시 시작") == 1
    # 가짜 eksctl은 생성에 실패한다.
    assert done.returncode != 0
    assert "make eks-down으로 지운다" in done.stderr
    assert "cluster.createdAt" not in calls


ACTIVE = """aws eks describe-cluster --name cpu-sllm --query cluster.status|0|ACTIVE
aws eks describe-cluster --name cpu-sllm --query cluster.createdAt|0|2026-01-02T00:00:00+00:00
aws eks describe-cluster --name cpu-sllm --query cluster.resourcesVpcConfig|0|vpc-1
aws iam |0|role
gh api repos/parksungyun0411/cpu-sllm-k8s/commits/main|0|1234567890abcdef
"""


def test_up_reuses_the_cluster_and_the_pushed_image(run_script, repo, tmp_path):
    done, calls = run_script("infra/eks/up.sh", ANSWERS=ACTIVE, ECR_IMAGES="1\t1390000000")
    assert done.returncode == 0, done.stderr
    assert "eksctl create cluster" not in calls and "gh workflow run" not in calls
    # 켜진 시각은 이 스크립트를 돌린 때가 아니라 AWS가 적은 생성 시각이다.
    state = dict(s.split("=", 1) for s in (repo / ".eks/state.env").read_text().splitlines())
    assert state == {
        "CREATED_AT": "1767312000",
        "CREATED_AT_ISO": "2026-01-02T00:00:00+00:00",
        "CREATED_AT_SOURCE": "eks-describe-cluster",
        "VPC_ID": "vpc-1",
        "IMAGE_REPO": "123456789012.dkr.ecr.ap-northeast-2.amazonaws.com/cpu-sllm-k8s",
        "IMAGE_TAG": "1234567890abcdef",
    }
    steps = [
        "kubectl wait --for=condition=Ready nodes",
        "kubectl get nodes",
        "aws iam ",
        "helm upgrade --install kps",
        "kubectl -n monitoring rollout status",
        "kubectl -n llm get pods",
    ]
    assert [calls.index(s) for s in steps] == sorted(calls.index(s) for s in steps)
    assert done.stdout.count("켜짐 감시 시작") == 1
    assert done.stdout.count("가 켜진 지") == 2  # 시작과 끝
    # 사용자의 kubeconfig가 아니라 이 클러스터만 담은 파일로 붙는다.
    config = repo / ".eks" / "kubeconfig"
    assert set((tmp_path / "calls.log.kubeconfig").read_text().split()) == {str(config)}
    assert config.stat().st_mode & 0o777 == 0o600


def test_up_does_not_start_a_second_watchdog(run_script, repo):
    (repo / ".eks").mkdir()
    (repo / ".eks" / "watchdog.pid").write_text(str(os.getpid()))
    done, _ = run_script("infra/eks/up.sh", ANSWERS=ACTIVE, ECR_IMAGES="1\t1390000000")
    assert done.returncode == 0, done.stderr
    assert "켜짐 감시 시작" not in done.stdout


NEW_IMAGE = "aws ecr describe-images --repository-name cpu-sllm-k8s --image-ids imageTag=feed"


@pytest.mark.parametrize("pushed", [True, False])
def test_up_deploys_the_build_it_started(run_script, repo, tmp_path, pushed):
    answers = f"{ACTIVE}gh run view 77|0|feedbeef\n{NEW_IMAGE}|{0 if pushed else 254}|x\n"
    done, calls = run_script("infra/eks/up.sh", ANSWERS=answers, RUNS="- - 77")
    assert (done.returncode == 0) is pushed
    settings = [
        "secret set AWS_ROLE_ARN",
        "variable set AWS_REGION",
        "variable set EKS_CLUSTER_NAME",
        "variable set ECR_REPOSITORY",
        "workflow run deploy.yml",
        "run watch 77",
    ]
    assert [calls.index(f"gh {s} ") for s in settings] == sorted(
        calls.index(f"gh {s} ") for s in settings
    )
    # 실행 목록에 나타날 때까지 5초씩 기다리며 다시 묻는다.
    assert calls.count("gh run list") == 3
    assert (tmp_path / "calls.log.sleeps").read_text().count("\n") == 2
    assert ("IMAGE_TAG=feedbeef" in (repo / ".eks/state.env").read_text()) is pushed


def test_up_stops_when_the_build_it_started_is_not_listed(run_script, repo):
    """방금 시작한 빌드를 찾지 못하면 이전 실행의 이미지를 쓰지 않고 멈춘다."""
    done, calls = run_script("infra/eks/up.sh", ANSWERS=ACTIVE)
    assert done.returncode != 0
    assert "deploy.yml 실행을 찾지 못했다" in done.stderr
    assert calls.count("gh run list") == 24 and "gh run watch" not in calls
    assert "IMAGE_TAG" not in (repo / ".eks/state.env").read_text()


def test_up_waits_for_a_cluster_that_is_not_ready(run_script):
    done, calls = run_script("infra/eks/up.sh", CLUSTER_STATUS="DELETING")
    assert done.returncode != 0
    assert "상태가 DELETING다" in done.stderr
    assert "eksctl create cluster" not in calls and "cluster.createdAt" not in calls


def test_up_installs_nothing_until_the_nodes_are_ready(run_script):
    done, calls = run_script("infra/eks/up.sh", ANSWERS=f"{ACTIVE}kubectl wait|1|timed out\n")
    assert done.returncode != 0
    assert "timed out" in done.stderr
    assert "helm" not in calls and "aws iam" not in calls


@pytest.fixture
def measured(run_script, repo, state):
    """실험 스크립트와 리포트 명령만 가짜로 바꾼 make eks-measure."""
    state.write_text("IMAGE_REPO=123456789012.dkr.ecr.x/y\nIMAGE_TAG=abc\n")
    (repo / ".eks" / "kubeconfig").touch()
    (repo / "scripts").mkdir()
    experiment = """echo "- 이미지: $IMAGE_REPO:$IMAGE_TAG" > "results/$RUN_ID/conditions.md"
echo "$(basename "$0") $PROM_URL $NAMESPACE $KUBECONFIG [$EXTRA_VALUES]" >> "$STUB_LOG"
echo "$(basename "$0") ${QOS:-} ${THREADS:-}/${LIMITS:-} ${STEPS:-}"
exit "${EXPERIMENT_EXIT:-0}"
"""
    for name, body in {
        "run_grid.sh": experiment,
        "run_hpa.sh": experiment,
        "host_power.sh": "echo 기록",
    }.items():
        (repo / "scripts" / name).write_text(f"#!/usr/bin/env bash\n{body}\n")
        (repo / "scripts" / name).chmod(0o755)

    def run(**env):
        done, calls = run_script(
            "infra/eks/measure.sh", **{"EXPERIMENTS": "hpa", "PROM_READY": "no no yes"} | env
        )
        return done, calls, "".join(p.read_text() for p in repo.glob("reports/*/REPORT.md"))

    return run


def test_measure_reports_without_the_account_id(measured, repo, tmp_path):
    done, calls, report = measured()
    assert done.returncode == 0, done.stderr
    assert "이미지: <account-id>.dkr.ecr.x/y:abc" in report
    assert "port-forward svc/kps-kube-prometheus-stack-prometheus 19090:9090" in calls
    assert f"run_hpa.sh http://localhost:19090 llm {repo}/.eks/kubeconfig []" in calls
    assert "클러스터는 아직 켜져 있다" in done.stdout
    # 다시 붙는 port-forward까지 끝낸다.
    for pid in (tmp_path / "calls.log.port-forward").read_text().split():
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid), 0)
    mac = sys.platform == "darwin"
    assert ("caffeinate -dims" in calls) is mac
    power = [p.read_text() for p in repo.glob("reports/*/host-power.txt")]
    assert power == (["기록\n"] if mac else [])


def test_measure_runs_the_five_published_experiments(measured, repo, state):
    state.write_text(state.read_text() + f"CREATED_AT={int(time.time()) - 60}\n")
    done, calls, _ = measured(EXPERIMENTS="", PROM_READY="no yes")
    assert done.returncode == 0, done.stderr
    ran = {
        log.parent.name.rsplit("-", 1)[0]: log.read_text() for log in repo.glob("results/*/*.log")
    }
    assert ran == {
        "eks-grid-guaranteed": "run_grid.sh Guaranteed / \n",
        "eks-grid-burstable": "run_grid.sh Burstable / \n",
        "eks-hpa": "run_hpa.sh  / \n",
        "eks-grid-guaranteed-repeat": "run_grid.sh Guaranteed 2 4/2 4 \n",
        "eks-hpa-steps20": "run_hpa.sh  / 20,40,60,80\n",
    }
    assert calls.count("sllmbench-report --grid") == 3
    assert calls.count("sllmbench-report --timeline") == 2
    # 처음, 실험마다, 끝에 켜진 시간을 알린다.
    assert done.stdout.count("가 켜진 지") == 7


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"LEAK": "123456789012"}, "계정 ID가 남아 있다"),
        ({"EXPERIMENTS": "hpa2"}, "모르는 실험: hpa2"),
        ({"SERIES": "[]"}, "container_cpu_cfs_periods_total이 없다"),
        ({"PROM_READY": "no", "CLOCK": "0 121"}, "2분 안에 Prometheus"),
        ({"API_SERVER": "https://127.0.0.1:6443"}, "EKS가 아니다"),
    ],
)
def test_measure_stops_when_a_check_fails(measured, env, message):
    done, _, _ = measured(**env)
    assert done.returncode != 0
    assert message in done.stderr
    assert "측정 끝" not in done.stdout


def test_measure_stops_when_an_experiment_fails(measured):
    """실험의 출력은 tee로 넘어간다. 실험이 실패했는데 그때까지의 값으로 리포트를 쓰면 안 된다."""
    done, calls, report = measured(EXPERIMENTS="hpa hpa-steps20", EXPERIMENT_EXIT="3")
    assert done.returncode == 3, done.stderr
    assert calls.count("run_hpa.sh") == 1
    assert "sllmbench-report" not in calls and report == ""


@pytest.mark.parametrize("recorded", ["IMAGE_REPO=x\n", "IMAGE_TAG=x\n"])
def test_measure_needs_the_image_recorded_by_eks_up(measured, state, recorded):
    state.write_text(recorded)
    done, calls, _ = measured()
    assert done.returncode != 0
    assert "make eks-up을 먼저 끝낸다" in done.stderr and "port-forward" not in calls


COMMON = "set -euo pipefail; source infra/eks/common.sh; "


def test_state_starts_empty(run_script):
    done, _ = run_script(
        "-c", COMMON + 'elapsed_banner; echo "[$(state_get A)]"; state_set A b; state_get A'
    )
    assert (done.stdout, done.stderr) == ("[]\nb\n", "")


def test_banner_warns_after_the_limit(run_script, state):
    state.write_text(f"CREATED_AT={int(time.time()) - 5 * 3600 - 120}\n")
    for limit, mark in [("5", "!! EKS"), ("6", "-- EKS")]:
        done, _ = run_script("-c", COMMON + "elapsed_banner", WARN_HOURS=limit)
        assert mark in done.stdout and "가 켜진 지 5시간 2분" in done.stdout


def test_state_keeps_one_value_per_name(run_script, state):
    done, _ = run_script(
        "-c", COMMON + "state_set VPC_ID vpc-2; state_set A b=c; state_get VPC_ID; state_get A"
    )
    assert done.stdout == "vpc-2\nb=c\n"
    assert state.read_text() == "CREATED_AT=1\nVPC_ID=vpc-2\nA=b=c\n"


def test_eks_scripts_only_use_an_eks_cluster(run_script, repo):
    """kind 컨텍스트가 섞여 들어와도 그쪽에 배포하거나 지우지 않는다."""
    use = COMMON + 'use_eks_kubeconfig; echo "using $KUBECONFIG"'
    done, _ = run_script("-c", use)
    assert done.returncode != 0
    assert "make eks-up" in done.stderr and "using" not in done.stdout
    (repo / ".eks").mkdir()
    (repo / ".eks" / "kubeconfig").touch()
    done, _ = run_script("-c", use)
    assert done.returncode == 0, done.stderr
    assert done.stdout.endswith("/.eks/kubeconfig\n")
    for server in ["https://127.0.0.1:6443", ""]:
        done, _ = run_script("-c", use, API_SERVER=server)
        assert done.returncode != 0
        assert "EKS가 아니다" in done.stderr and "using" not in done.stdout


def test_account_id_is_masked_in_every_file(run_script, repo):
    """ECR 주소로 실행 조건에 찍힌 계정 ID를 공개 리포트에 남기지 않는다."""
    line = "이미지 123456789012.dkr.ecr.ap-northeast-2.amazonaws.com/x, 계정 123456789012\n"
    for name in ["a.md", "b.md"]:
        (repo / name).write_text(line)
    done, _ = run_script("-c", COMMON + 'mask_account_id "$(account_id)" a.md none.md b.md')
    assert done.returncode == 0, done.stderr
    for name in ["a.md", "b.md"]:
        assert (repo / name).read_text() == line.replace("123456789012", "<account-id>")
    assert not (repo / "none.md").exists()


def test_stopping_the_port_forward_leaves_nothing_behind(run_script):
    done, _ = run_script(
        "-c",
        COMMON + "PROM_PF_FLAG=$(mktemp); (exec /bin/sleep 60) & PROM_PF_LOOP=$!; "
        'stop_prom_port_forward; [[ ! -e "$PROM_PF_FLAG" ]]; '
        'code=0; wait "$PROM_PF_LOOP" || code=$?; echo "ended $code"',
    )
    assert done.stdout == "ended 143\n", done.stderr


def test_prometheus_port_forward_refuses_a_port_in_use(run_script):
    """다른 Prometheus가 이미 그 포트에서 답하면 port-forward 실패가 가려지고 엉뚱한 값을 기록한다."""
    done, calls = run_script(
        "-c",
        COMMON + "trap stop_prom_port_forward EXIT; start_prom_port_forward 19090",
    )
    assert done.returncode != 0
    assert "이미" in done.stderr
    assert "unbound variable" not in done.stderr  # 시작하지 못했어도 정리는 끝까지 돈다
    assert "port-forward" not in calls
