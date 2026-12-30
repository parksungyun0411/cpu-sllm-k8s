"""실험 스크립트를 가짜 명령으로 돌려, 실패한 부하나 끊긴 수집이 요약까지 가지 않는지 확인한다(클러스터 없음).

kubectl·helm·k6·uv를 stub_bin의 셸 스크립트로 바꾼다. 실제 k6나 파드의 동작은 확인하지 않는다.
수집기와 kubectl watch는 스크립트가 멈출 때까지 돌고, 부하는 1초 만에 끝난다.
"""

import os
import re
import subprocess
from pathlib import Path

import pytest

from sllmbench import kube, prom

ROOT = Path(__file__).parent.parent
STUB = r"""#!/usr/bin/env bash
name="$(basename "$0")"
echo "$name $*" >> "$STUB_LOG"
case "$name $*" in
  "uv "*" poll "*)
    [[ -z "$POLL_ERROR" ]] || echo "$POLL_ERROR" >&2
    [[ "$DIES" != poll ]] || exit 1
    exec /bin/sleep 30 ;;
  "kubectl "*" get $DIES "*" --watch "*) exit 1 ;;
  "kubectl "*" --watch "*) exec /bin/sleep 30 ;;
  "kubectl "*" port-forward "*) [[ "$DIES" != port-forward ]] || exit 1; exec /bin/sleep 30 ;;
  "sleep 3") exec /bin/sleep 0.3 ;;
  "k6 run "*) /bin/sleep 1 ;;
  "kubectl "*"apply -f -") cat > /dev/null ;;
  "kubectl "*" exec k6 -- cat /work/exit-code") /bin/sleep 1; echo "$K6_EXIT" ;;
  "kubectl "*" cp k6:"*) echo raw > "${@: -1}" ;;
  "kubectl config current-context") echo test ;;
  "kubectl version "*) exit 1 ;;
  "kubectl "*Replicas*) echo 1 ;;
  "kubectl "*".status.replicas"*) echo 1 ;;
  "kubectl "*".status.phase"*) echo Running ;;
esac
"""


@pytest.fixture
def run_script(tmp_path):
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    for name in ["helm", "k6", "kubectl", "sleep", "uv"]:
        (stub_bin / name).write_text(STUB)
        (stub_bin / name).chmod(0o755)
    # 스크립트는 작업 폴더 기준으로 results/에 쓰고 scripts/run_conditions.sh를 부른다.
    work = tmp_path / "work"
    (work / "scripts").mkdir(parents=True)
    (work / "scripts" / "run_conditions.sh").write_text("#!/bin/sh\necho '## 실행 조건'\n")
    (work / "scripts" / "run_conditions.sh").chmod(0o755)
    log = tmp_path / "calls.log"

    def run(script, k6_exit="0", dies="", poll_error="", run_id="test-run", args=()):
        log.write_text("")
        env = os.environ | {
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


def test_run_grid_stops_when_port_forward_fails(run_script):
    """8080을 다른 프로세스가 쓰고 있으면 k6가 파드가 아니라 그쪽에 부하를 보낸다."""
    done, calls, _ = run_script("run_grid.sh", dies="port-forward")
    assert done.returncode != 0
    assert "port-forward" in done.stderr
    assert "k6 run" not in calls


def test_run_conditions_marks_values_it_could_not_read(run_script):
    """명령이 실패한 항목을 빈칸으로 두면 확인한 것처럼 보인다."""
    done, _, _ = run_script("run_conditions.sh")
    assert done.returncode == 0, done.stderr
    for item in ["Kubernetes", "파드 이미지", "llama-server"]:
        assert re.search(rf"^- {item}: .*확인 불가", done.stdout, re.MULTILINE)
    assert "``" not in done.stdout.replace("```", "")
    assert not re.search(r"^- [^:\n]*: *$", done.stdout, re.MULTILINE)


@pytest.mark.parametrize(
    ("oldest", "covered"), [("2026-10-14 03:00:00", True), ("2026-10-14 06:00:00", False)]
)
def test_host_power_says_when_the_log_misses_the_run(run_script, tmp_path, oldest, covered):
    """pmset 로그가 실행 시작보다 뒤에서 시작하면 잠자기 줄이 없어도 잠들지 않았다는 근거가 아니다."""
    for name, body in {"pmset": f'echo "{oldest} +0000 Assertions x"', "sysctl": "echo m"}.items():
        (tmp_path / "bin" / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / "bin" / name).chmod(0o755)
    done, _, _ = run_script("host_power.sh", args=["2026-10-14T05:00:00", "2026-10-14T06:30:00"])
    assert done.returncode == 0, done.stderr
    assert ("(해당 줄 없음)" in done.stdout) == covered
    assert ("확인하지 못했다" in done.stdout) != covered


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
