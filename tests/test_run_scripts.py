"""실험 스크립트를 가짜 명령으로 돌려, 실패한 부하나 끊긴 수집이 요약까지 가지 않는지 확인한다(클러스터 없음).

kubectl·helm·k6·uv를 stub_bin의 셸 스크립트로 바꾼다. 실제 k6나 파드의 동작은 확인하지 않는다.
수집기와 kubectl watch는 스크립트가 멈출 때까지 돌고, 부하는 1초 만에 끝난다.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from sllmbench import kube, prom

ROOT = Path(__file__).parent.parent
STUB = r"""#!/usr/bin/env bash
name="${0##*/}"
echo "$name $*" >> "$STUB_LOG"
# 변수 $1에 적은 답을 부를 때마다 하나씩 준다. 마지막 답은 되풀이한다.
reply() {
  local answers n
  read -ra answers <<< "${!1}"
  echo >> "$STUB_LOG.$1"
  n="$(grep -c '' "$STUB_LOG.$1")"
  (( n <= ${#answers[@]} )) || n=${#answers[@]}
  echo "${answers[n - 1]}"
}
# 기록·port-forward처럼 누가 끝낼 때까지 떠 있는다.
stay() { echo $$ >> "$STUB_LOG.stay"; exec /bin/sleep 30 > /dev/null 2>&1; }
case "$name $*" in
  "uv "*" poll "*)
    [[ -z "$POLL_ERROR" ]] || echo "$POLL_ERROR" >&2
    [[ "$DIES" != poll ]] || exit 1
    if [[ -n "$LAST_ERROR" ]]; then
      trap '/bin/sleep 0.5; echo "$LAST_ERROR" >&2; exit' TERM
      while true; do /bin/sleep 0.1; done
    fi
    stay ;;
  "kubectl "*" get $DIES "*" --watch "*) exit 1 ;;
  "kubectl "*" --watch "*) stay ;;
  "kubectl "*" port-forward "*) [[ "$DIES" != port-forward ]] || exit 1; stay ;;
  "sleep 3") exec /bin/sleep 0.3 ;;
  "helm upgrade "*) exit "$HELM_EXIT" ;;
  "k6 run "*) /bin/sleep 1; exit "$K6_EXIT" ;;
  "kubectl "*"apply -f -") cat > /dev/null ;;
  "kubectl "*" exec k6 -- cat /work/exit-code") /bin/sleep 1; echo "$K6_EXIT" ;;
  "kubectl "*" cp k6:"*) echo raw > "${@: -1}" ;;
  "kubectl config current-context") echo test ;;
  "kubectl version "*) exit 1 ;;
  "kubectl "*".spec.minReplicas"*) echo 1 ;;
  "kubectl "*".status.desiredReplicas"*) reply DESIRED ;;
  "kubectl "*".status.replicas"*) reply REPLICAS ;;
  "kubectl "*".status.phase"*) reply PHASE ;;
  "kubectl "*" exec k6 -- test -f "*) [[ "$(reply RESULT)" == yes ]] ;;
  "date +%s") reply CLOCK ;;
  "date "*) exec /bin/date "$@" ;;
esac
"""


@pytest.fixture
def run_script(tmp_path):
    stub_bin, stub = tmp_path / "bin", tmp_path / "stub"
    stub_bin.mkdir()
    stub.write_text(STUB)
    stub.chmod(0o755)
    for name in ["date", "helm", "k6", "kubectl", "sleep", "uv"]:
        (stub_bin / name).symlink_to(stub)
    # 스크립트는 작업 폴더 기준으로 results/에 쓰고 scripts/run_conditions.sh를 부른다.
    work = tmp_path / "work"
    (work / "scripts").mkdir(parents=True)
    (work / "scripts" / "run_conditions.sh").write_text("#!/bin/sh\necho '## 실행 조건'\n")
    (work / "scripts" / "run_conditions.sh").chmod(0o755)
    log = tmp_path / "calls.log"

    def run(script, k6_exit="0", dies="", poll_error="", run_id="test-run", args=(), **replies):
        for old in tmp_path.glob("calls.log.*"):
            old.unlink()
        log.write_text("")
        env = os.environ | {
            "DESIRED": "1",
            "REPLICAS": "1",
            "PHASE": "Running",
            "RESULT": "yes",
            "CLOCK": "0",
            "LAST_ERROR": "",
            "HELM_EXIT": "0",
            "PATH": f"{stub_bin}{os.pathsep}{os.environ['PATH']}",
            "STUB_LOG": str(log),
            "K6_EXIT": k6_exit,
            "DIES": dies,
            "POLL_ERROR": poll_error,
            "IMAGE_REPO": "repo",
            "IMAGE_TAG": "tag",
            "RUN_ID": run_id,
            "THREADS": "1",
            "LIMITS": "1",
        }
        env |= replies
        done = subprocess.run(
            ["bash", str(ROOT / "scripts" / script), *args],
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        return done, log.read_text(), work / "results" / run_id

    return run


@pytest.fixture
def still_running(tmp_path):
    def pids():
        def alive(pid):
            return subprocess.run(["ps", "-p", pid], check=False).returncode == 0

        lines = (tmp_path / "calls.log.stay").read_text().split()
        return len(lines), [p for p in lines if alive(p)]

    return pids


def in_order(calls, *steps):
    at = 0
    for step in steps:
        at = calls.index(step, at) + 1
    return True


@pytest.mark.parametrize(("qos", "requests"), [("Burstable", ["500m"] * 2), ("", ["1", "2"])])
def test_run_grid_measures_each_cell(run_script, still_running, qos, requests):
    done, calls, out = run_script(
        "run_grid.sh",
        poll_error=kube.GAVE_UP,
        THREADS="4",
        LIMITS="1 2",
        QOS=qos,
        EXTRA_VALUES="a.yaml b.yaml",
    )
    assert done.returncode == 0, done.stderr
    helm = [line for line in calls.splitlines() if line.startswith("helm upgrade")]
    for line, request, limit in zip(helm, requests, "12", strict=True):
        assert "-f a.yaml -f b.yaml" in line and "llama.threads=4 " in line
        assert f"requests.cpu={request} --set resources.limits.cpu={limit} " in line
    steps = []
    for limit in "12":
        cell = f"results/test-run/t4-l{limit}"
        measured = f"--qos {qos or 'Guaranteed'} --cluster {cell}-cluster.csv --k6 {cell}-k6.csv"
        steps += [
            "helm upgrade",
            "rollout status deploy/llm-llama-server",
            "port-forward svc/llm-llama-server 8080:8080",
            "k6 run",
            f"summarize --threads 4 --cpu-limit {limit} {measured}",
        ]
        assert f"--prom-url http://localhost:9090 --out {cell}-cluster.csv" in calls
    assert in_order(calls, *steps)
    # 실행 조건은 한 번만 적고, 칸마다 남긴 기록을 덮어쓰지 않는다.
    blank = "답을 받지 못한 수집기 질의: 1건"
    assert (out / "conditions.md").read_text() == (
        f"## 실행 조건\n\n- t4-l1: {blank}\n\n- t4-l2: {blank}\n"
    )
    assert still_running() == (4, [])


def test_run_grid_stops_when_k6_fails(run_script, still_running):
    done, calls, _ = run_script("run_grid.sh", k6_exit="99", LIMITS="1 2")
    assert done.returncode == 99
    assert "summarize" not in calls and calls.count("helm upgrade") == 1
    assert still_running() == (2, [])


def test_run_hpa_measures_in_order(run_script, still_running):
    done, calls, out = run_script("run_hpa.sh", EXTRA_VALUES="a.yaml b.yaml", DESIRED="2 1")
    assert done.returncode == 0, done.stderr
    assert in_order(
        calls,
        "-f experiments/values-hpa.yaml -f a.yaml -f b.yaml ",
        "rollout status deploy/llm-llama-server",
        "sleep 15",  # 레플리카가 돌아오기를 기다린다
        "kubectl apply -f -",
        "delete pod k6 --ignore-not-found",  # 이전 실행의 파드
        "run k6 --restart=Never",
        "wait --for=condition=Ready pod/k6",
        "exec k6 -- cat /work/exit-code",
        "cp k6:/work/k6.csv results/test-run/k6.csv",
        "cp k6:/work/summary.json results/test-run/k6-summary.json",
        "delete pod k6\n",
        "get events",
        "sllmbench-collect timeline",
        "sllmbench-collect steps",
        "sllmbench-collect scale",
    )
    assert (out / "conditions.md").read_text() == "## 실행 조건\n\n- k6 종료 코드: 0\n"
    assert "--prom-url http://localhost:9090 --out results/test-run/cluster.csv" in calls
    assert still_running() == (3, [])


def test_run_hpa_stops_when_k6_fails(run_script):
    done, calls, out = run_script("run_hpa.sh", k6_exit="107")
    assert done.returncode != 0
    assert "종료 코드 107" in done.stderr
    # 원자료와 종료 코드는 남기고, 표를 만드는 요약은 만들지 않는다.
    assert "k6 종료 코드: 107" in (out / "conditions.md").read_text()
    assert (out / "k6.csv").exists()
    assert "sllmbench-collect steps" not in calls
    assert "sllmbench-report" not in done.stdout


def test_run_hpa_records_k6_exit_code(run_script):
    done, calls, out = run_script("run_hpa.sh")
    assert done.returncode == 0, done.stderr
    assert "k6 종료 코드: 0" in (out / "conditions.md").read_text()
    assert "sllmbench-collect steps" in calls


def test_run_hpa_waits_until_the_last_scale_out_is_gone(run_script):
    """HPA 목표와 레플리카가 모두 최솟값으로 돌아온 뒤에 부하를 준다."""
    done, calls, _ = run_script("run_hpa.sh", DESIRED="3 1", REPLICAS="3 1")
    assert done.returncode == 0, done.stderr
    before_load = calls.split("create configmap k6-scripts")[0]
    assert before_load.count("sleep 15\n") == 2


@pytest.mark.parametrize(("clock", "waited"), [("0 900 901", 1), ("0 901", 0)])
def test_run_hpa_gives_up_when_replicas_do_not_come_back(run_script, clock, waited):
    done, calls, out = run_script("run_hpa.sh", DESIRED="3", CLOCK=clock)
    assert done.returncode != 0
    assert "레플리카가 1개로 돌아오지 않았다" in done.stderr
    assert calls.count("sleep 15\n") == waited
    assert "run k6" not in calls and not (out / "conditions.md").exists()


def test_run_hpa_waits_for_the_k6_result_file(run_script):
    done, calls, _ = run_script("run_hpa.sh", RESULT="no no yes")
    assert done.returncode == 0, done.stderr
    assert calls.count("sleep 30\n") == 2


def test_run_hpa_stops_when_the_k6_pod_ends_without_a_result(run_script, still_running):
    done, calls, _ = run_script("run_hpa.sh", RESULT="no", PHASE="Running Failed")
    assert done.returncode != 0
    assert "k6 파드가 결과를 남기지 못하고 끝났다" in done.stderr
    assert "logs k6" in calls and "sllmbench-collect steps" not in calls
    assert still_running() == (3, [])  # 기록도 함께 끝낸다


@pytest.mark.parametrize(
    ("script", "dies", "name"),
    [
        ("run_grid.sh", "poll", "수집기"),
        ("run_hpa.sh", "poll", "수집기"),
        ("run_hpa.sh", "hpa", "HPA watch"),
        ("run_hpa.sh", "pods", "파드 watch"),
    ],
)
def test_scripts_stop_when_a_recorder_dies_early(run_script, script, dies, name):
    """부하 도중 기록이 끊기면 남은 샘플만으로 요약하지 않고, 끊긴 사실을 실행 조건에 남긴다."""
    done, calls, out = run_script(script, dies=dies)
    assert done.returncode != 0
    assert f"부하가 끝나기 전에 멈춘 기록: {name}\n" in (out / "conditions.md").read_text()
    assert not re.search(r"sllmbench-collect (summarize|timeline|steps|scale)", calls)
    assert "sllmbench-report" not in done.stdout


@pytest.mark.parametrize("script", ["run_grid.sh", "run_hpa.sh"])
@pytest.mark.parametrize(
    ("logged", "recorded"),
    [
        (f"kubectl 실패, {kube.GAVE_UP}: refused", "답을 받지 못한 수집기 질의: 1건"),
        (f"cpu_cores: {prom.EMPTY}", "Prometheus가 빈 결과를 준 질의: 1건"),
    ],
)
def test_scripts_record_blank_samples(run_script, script, logged, recorded):
    # 빈 값이 없으면 적지 않는다.
    _, _, out = run_script(script, run_id="clean")
    assert recorded.split(":")[0] not in (out / "conditions.md").read_text()
    done, calls, out = run_script(script, poll_error=logged)
    assert done.returncode == 0, done.stderr
    assert recorded in (out / "conditions.md").read_text()
    assert re.search(r"sllmbench-collect (summarize|steps)", calls)


@pytest.mark.parametrize("script", ["run_grid.sh", "run_hpa.sh"])
def test_scripts_refuse_a_run_id_with_results(run_script, script):
    """같은 RUN_ID로 다시 돌리면 이전 실행의 샘플·표 뒤에 이어 써서 두 실행이 섞인다."""
    run_script(script)
    done, calls, _ = run_script(script)
    assert done.returncode != 0
    assert "이미 결과가 있다" in done.stderr
    assert calls == ""


@pytest.mark.parametrize("script", ["run_grid.sh", "run_hpa.sh"])
def test_scripts_send_no_load_when_the_deploy_fails(run_script, script):
    done, calls, _ = run_script(script, HELM_EXIT="1")
    assert done.returncode != 0
    assert "rollout" not in calls and "k6" not in calls


def test_run_grid_counts_what_the_collector_writes_while_stopping(run_script):
    done, _, out = run_script("run_grid.sh", LAST_ERROR=kube.GAVE_UP)
    assert done.returncode == 0, done.stderr
    assert "답을 받지 못한 수집기 질의: 1건" in (out / "conditions.md").read_text()


def test_run_grid_stops_when_port_forward_fails(run_script):
    """8080을 다른 프로세스가 쓰고 있으면 k6가 파드가 아니라 그쪽에 부하를 보낸다."""
    done, calls, _ = run_script("run_grid.sh", dies="port-forward")
    assert done.returncode != 0
    assert "port-forward" in done.stderr
    assert "k6 run" not in calls


@pytest.fixture
def fake(tmp_path, run_script):
    """명령 하나를 주어진 case 가지로 바꾼다."""

    def replace(name, cases):
        path = tmp_path / "bin" / name
        path.unlink(missing_ok=True)
        path.write_text(f'#!/usr/bin/env bash\ncase "$*" in\n{cases}\nesac\n')
        path.chmod(0o755)

    return replace


def test_run_conditions_on_cloud_nodes(run_script, fake):
    fake(
        "kubectl",
        r"""
  "config current-context") echo cloud ;;
  "version -o json") echo '{"serverVersion":{"gitVersion":"v1.35.1"}}' ;;
  *containerRuntimeVersion*) printf 'n1\tamd64\t6.12\tcontainerd://2\t7910m\t15Gi\n' ;;
  "get --raw "*) echo '{"kubeletconfig":{"cpuManagerPolicy":"none","cpuCFSQuotaPeriod":"100ms"}}' ;;
  *.osImage*) printf 'n1\tc7i.2xlarge\tzone-a\tAL2023\tv1.35.1\n' ;;
  *instance-type*) echo c7i.2xlarge ;;
  *"model name"*) echo "model name : Xeon" ;;
  *"(flags|Features)"*) echo "flags : fpu avx2 sse4_2 avx512f xavx2" ;;
  *.spec.nodeName*) echo n1 ;;
  *.metadata.name*) echo pod-1 ;;
  *.image}*) echo cut-off; exit 1 ;;""",
    )
    fake(
        "helm",
        r"""
  "list "*) printf 'NAME\tNAMESPACE\tREVISION\tUPDATED\tSTATUS\tCHART\tAPP VERSION  \n' ;;
  "get values "*) printf 'USER-SUPPLIED VALUES:\nimage: x\n' ;;""",
    )
    done, _, _ = run_script("run_conditions.sh", args=["VUS=2"])
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    policy = "kubelet cpuManagerPolicy·CFS 주기 none 100ms"
    for line in [
        "- 입력: `VUS=2`",
        "- Kubernetes: v1.35.1",
        f"- 노드 `n1`: amd64, 커널 6.12, containerd://2, allocatable cpu 7910m · memory 15Gi, {policy}",
        "- 노드 `n1`: 인스턴스 타입 c7i.2xlarge, 영역 zone-a, AL2023, kubelet v1.35.1",
        "- 측정 파드 `pod-1`: 노드 `n1`, CPU Xeon",
        "- CPU SIMD 플래그(/proc/cpuinfo): avx2 avx512f",
        "NAME\tNAMESPACE\tCHART\tAPP VERSION",
        "image: x",
    ]:
        assert line in lines
    # 실패한 명령이 찍다 만 값은 쓰지 않는다.
    assert "- 파드 이미지: `확인 불가`" in done.stdout
    assert "- kind:" not in done.stdout and "USER-SUPPLIED" not in done.stdout
    assert ("- 호스트 CPU: " in done.stdout) == (sys.platform == "darwin")


@pytest.mark.parametrize("model", ["", "Xeon"])
def test_run_conditions_goes_on_when_the_pod_cannot_be_read(run_script, fake, model):
    answer = f"echo 'model name : {model}'" if model else "exit 1"
    fake(
        "kubectl",
        f"""
  *instance-type*) echo c7i.2xlarge ;;
  *"model name"*) {answer} ;;
  *exec*) exit 1 ;;""",
    )
    done, _, _ = run_script("run_conditions.sh")
    assert done.returncode == 0, done.stderr
    assert f", CPU {model or '확인 불가'}\n" in done.stdout
    assert "- CPU SIMD 플래그(/proc/cpuinfo): 확인 불가" in done.stdout


@pytest.mark.parametrize("colima", [True, False])
def test_run_conditions_on_kind(run_script, fake, colima):
    fake("kubectl", '  "config current-context") echo kind-lab ;;')
    fake("kind", "  version) echo kind v0.30.0 go1.25 ;;")
    fake(
        "docker",
        """
  "inspect -f {{.Config.Image}} lab-control-plane") echo kindest/node:v1 ;;
  "image inspect "*) echo sha256:1 ;;
  "version "*) echo 29 ;;
  *NCPU*) echo 4 ;;
  *MemTotal*) echo 8589934592 ;;""",
    )
    status = '{"driver":"vz","cpu":4,"memory":8589934592,"disk":64424509440}'
    fake(
        "colima",
        f"""
  version) echo colima version 0.9.1 ;;
  "status --json") echo '{status}' ;;
  status) exit {0 if colima else 1} ;;""",
    )
    done, _, _ = run_script("run_conditions.sh")
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    assert "- kind: v0.30.0, 노드 이미지 `kindest/node:v1`" in lines
    assert "- 로컬 이미지 ID(kind load 원본): `sha256:1`" in lines
    assert "- docker 엔진: 29, CPU 4개, 메모리 8192MiB" in lines
    assert ("- colima: 0.9.1, vz vCPU 4 메모리 8 GiB 디스크 60 GiB" in lines) == colima
    assert "인스턴스 타입" not in done.stdout


def test_run_conditions_stops_without_a_cluster(run_script, fake):
    fake("kubectl", '  "config current-context") exit 1 ;;')
    done, _, _ = run_script("run_conditions.sh")
    assert done.returncode != 0 and done.stdout == ""


def test_run_conditions_marks_values_it_could_not_read(run_script):
    """명령이 실패한 항목을 빈칸으로 두면 확인한 것처럼 보인다."""
    done, _, _ = run_script("run_conditions.sh")
    assert done.returncode == 0, done.stderr
    for item in ["Kubernetes", "파드 이미지", "llama-server"]:
        assert re.search(rf"^- {item}: .*확인 불가", done.stdout, re.MULTILINE)
    assert "``" not in done.stdout.replace("```", "")
    assert not re.search(r"^- [^:\n]*: *$", done.stdout, re.MULTILINE)


@pytest.mark.parametrize(
    ("oldest", "covered"),
    [
        ("2026-10-14 03:00:00", True),
        ("2026-10-14 05:00:00", True),
        ("2026-10-14 06:00:00", False),
        ("", False),
    ],
)
def test_host_power_says_when_the_log_misses_the_run(run_script, fake, oldest, covered):
    """pmset 로그가 실행 시작보다 뒤에서 시작하면 잠자기 줄이 없어도 잠들지 않았다는 근거가 아니다."""
    fake("pmset", f'  *) echo "{oldest} +0000 Assertions x" ;;')
    fake("sysctl", "  *) echo m ;;")
    done, _, _ = run_script("host_power.sh", args=["2026-10-14T05:00:00", "2026-10-14T06:30:00"])
    assert done.returncode == 0, done.stderr
    assert ("(해당 줄 없음)" in done.stdout) == covered
    assert ("확인하지 못했다" in done.stdout) != covered


def test_host_power_keeps_only_sleep_lines_near_the_run(run_script, fake):
    kept = [
        "2026-10-14 13:00:00 +0900 Sleep an hour before",  # 04:00 UTC
        "2026-10-14 05:30:00 +0000 DarkWake during",
        "2026-10-14 06:30:00 +0000 ThermalEvent at the end",
    ]
    dropped = [
        "2026-10-14 03:59:59 +0000 Wake too early",
        "Time stamp Domain Message",
        "2026-10-14 05:31:00 +0000 Assertions x",
        "2026-10-14 05:32:00 +0000 Wake Requests [process=x]",
        "2026-10-14 06:30:01 +0000 Wake after the run",
    ]
    log = "\n".join([dropped[0], *kept[:2], *dropped[1:4], kept[2], dropped[4]])
    fake("pmset", f'  "-g log") echo "{log}" ;;')
    fake("sysctl", '  "-n hw.model") echo Mac1,1 ;;')
    done, _, _ = run_script("host_power.sh", args=["2026-10-14T05:00:00", "2026-10-14T06:30:00"])
    assert done.returncode == 0, done.stderr
    head, _, lines = done.stdout.partition("(시각은 기록 그대로)\n\n")
    assert "hw.model: Mac1,1\n" in head
    assert lines.splitlines() == kept


def test_host_power_fails_when_the_log_cannot_be_read(run_script, fake):
    fake("pmset", "  *) exit 1 ;;")
    done, _, _ = run_script("host_power.sh", args=["2026-10-14T05:00:00", "2026-10-14T06:30:00"])
    assert done.returncode != 0


@pytest.mark.parametrize("script", ["run_grid.sh", "run_hpa.sh"])
def test_scripts_print_host_power_command_with_their_own_times(run_script, script):
    """잠자기 기록의 구간을 손으로 어림해 넣지 않도록 실제 시작·끝 시각을 넣은 명령을 찍는다."""
    done, _, _ = run_script(script)
    assert done.returncode == 0, done.stderr
    ts = r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)"
    m = re.search(
        rf"scripts/host_power\.sh {ts} {ts} > reports/test-run/host-power\.txt", done.stdout
    )
    assert m
    assert m[1] <= m[2]
