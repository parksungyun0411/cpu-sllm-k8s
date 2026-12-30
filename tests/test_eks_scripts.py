"""EKS 스크립트를 가짜 aws·eksctl·kubectl로 돌려, 실패한 호출을 "없음"이나 "지웠다"로 읽지 않는지 확인한다.

실제 AWS에는 요청하지 않는다. 가짜 응답은 분기만 확인하며 실제 API의 응답과 권한은 증명하지 않는다.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
STUB = r"""#!/usr/bin/env bash
name="$(basename "$0")"
call="$name $(sed -E 's/--region [a-z0-9-]+ ?//' <<<"$*")"
echo "$call" >> "$STUB_LOG"
error() { echo "An error occurred ($1) when calling the operation" >&2; exit 254; }
if [[ "$name" == aws && -n "$AWS_FAIL" && "$call" == "aws $AWS_FAIL"* ]]; then error AccessDeniedException; fi
case "$call" in
  "aws --version") echo "aws-cli/2.0" ;;
  "aws sts get-caller-identity"*Arn*) echo "arn:aws:iam::123456789012:user/x" ;;
  "aws sts get-caller-identity"*) echo 123456789012 ;;
  "aws eks describe-cluster-versions"*) echo STANDARD_SUPPORT ;;
  "aws eks describe-addon-versions"*) echo v1 ;;
  "aws eks describe-cluster "* | "aws eks list-nodegroups"*)
    [[ -n "$CLUSTER_STATUS" ]] || error ResourceNotFoundException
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
  "eksctl create cluster "*--dry-run*) printf 'availabilityZones:\n- a\n- c\n' ;;
  "eksctl create cluster "*) exit 1 ;;
  "kubectl version "*) echo '{"clientVersion":{"gitVersion":"v1.35.0"}}' ;;
  "gh api "*) echo true ;;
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
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    for name in ["aws", "curl", "eksctl", "gh", "helm", "k6", "kubectl", "lsof", "pmset"]:
        (stub_bin / name).write_text(STUB)
        (stub_bin / name).chmod(0o755)
    for name in ["sleep", "uv"]:
        (stub_bin / name).write_text("#!/bin/sh\n")
        (stub_bin / name).chmod(0o755)
    log = tmp_path / "calls.log"

    def run(*command, **stub_env):
        env = os.environ | {
            "PATH": f"{stub_bin}{os.pathsep}{os.environ['PATH']}",
            "STUB_LOG": str(log),
            "AWS_FAIL": "",
            "CLUSTER_STATUS": "",
            "SAVED_VPC_EXISTS": "",
            "ECR_IMAGES": "",
            "INSTANCES": "",
            "QUOTA": "16.0",
        }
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


def test_teardown_all_reports_what_it_deleted(run_script):
    done, _ = run_script("infra/teardown.sh", "--all", ECR_IMAGES="1\t1390000000")
    assert done.returncode == 0, done.stderr
    assert "지웠다: ECR 저장소" in done.stdout
    # 원래 없던 것은 지웠다고 하지 않는다.
    assert "이미 없다: IAM 역할" in done.stdout
    assert NO_COST in done.stdout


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
        "ec2 describe-vpcs --vpc-ids",
        "ec2 describe-instances",
        "ecr describe-",
    ],
)
def test_leftovers_fails_when_a_lookup_fails(run_script, state, failing):
    """조회에 실패한 항목을 "없음"으로 적지 않는다."""
    done, _ = run_script("infra/eks/leftovers.sh", AWS_FAIL=failing)
    assert done.returncode != 0
    assert "[확인 실패]" in done.stdout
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


def test_up_does_not_create_when_cluster_lookup_fails(run_script, repo):
    done, calls = run_script("infra/eks/up.sh", AWS_FAIL="eks describe-cluster")
    assert done.returncode != 0
    assert "클러스터 상태를 읽지 못했다" in done.stderr
    assert "eksctl create cluster" not in calls
    assert not (repo / ".eks" / "state.env").exists()


def test_up_creates_when_there_is_no_cluster(run_script):
    done, calls = run_script("infra/eks/up.sh")
    assert "eksctl create cluster" in calls
    # 가짜 eksctl은 생성에 실패한다.
    assert done.returncode != 0
    assert "make eks-down으로 지운다" in done.stderr


def test_prometheus_port_forward_refuses_a_port_in_use(run_script):
    """다른 Prometheus가 이미 그 포트에서 답하면 port-forward 실패가 가려지고 엉뚱한 값을 기록한다."""
    done, calls = run_script(
        "-c",
        "set -euo pipefail; source infra/eks/common.sh; trap stop_prom_port_forward EXIT; "
        "start_prom_port_forward 19090",
    )
    assert done.returncode != 0
    assert "이미" in done.stderr
    assert "port-forward" not in calls
