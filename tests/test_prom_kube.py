import json
import math
import subprocess
from datetime import UTC, datetime

import pytest

from sllmbench import kube, prom


def test_queries_select_namespace_pod_and_container():
    q = prom.queries("llm", "llm-llama-server", window="2m")
    assert set(q) == {
        "throttle_ratio",
        "cpu_cores",
        "server_tokens_per_s",
        "requests_processing",
        "requests_deferred",
    }
    sel = '{namespace="llm",pod=~"llm-llama-server-.*",container="llama-server"}'
    assert f"container_cpu_cfs_throttled_periods_total{sel}[2m]" in q["throttle_ratio"]
    assert f"container_cpu_cfs_periods_total{sel}[2m]" in q["throttle_ratio"]
    # CPU는 샘플 간격이 고르지 않아도 낮게 나오지 않도록 rate가 아니라 기울기로 구한다.
    assert q["cpu_cores"] == f"sum(deriv(container_cpu_usage_seconds_total{sel}[2m]))"
    # llama-server 지표에는 container 라벨 조건을 걸지 않는다.
    assert (
        'llamacpp:tokens_predicted_total{namespace="llm",pod=~"llm-llama-server-.*"}'
        in (q["server_tokens_per_s"])
    )


@pytest.mark.parametrize(
    "payload, expected",
    [
        ({"status": "success", "data": {"result": [{"value": [1, "0.25"]}]}}, 0.25),
        ({"status": "success", "data": {"result": []}}, math.nan),
        ({"status": "error"}, math.nan),
        ({"status": "error", "data": {"result": [{"value": [1, "0.25"]}]}}, math.nan),
        ({"status": "success", "data": {"result": [{"value": [1, "NaN"]}]}}, math.nan),
    ],
)
def test_parse_scalar(payload, expected):
    got = prom.parse_scalar(payload)
    if math.isnan(expected):
        assert math.isnan(got)
    else:
        assert got == expected


def test_prom_client_builds_query_url(monkeypatch):
    seen = {}

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps(
                {"status": "success", "data": {"result": [{"value": [0, "3"]}]}}
            ).encode()

    def fake_urlopen(url, timeout):
        seen["url"] = url
        return Resp()

    monkeypatch.setattr(prom.urllib.request, "urlopen", fake_urlopen)
    assert prom.PromClient("http://p:9090/").query("up", at=10) == 3.0
    assert seen["url"].startswith("http://p:9090/api/v1/query?query=up")
    assert "time=10.000" in seen["url"]
    prom.PromClient("http://p:9090/").query("up")
    assert seen["url"].endswith("?query=up")


def test_parse_deployment_and_hpa():
    d = kube.parse_deployment({"spec": {"replicas": 3}, "status": {"readyReplicas": 2}})
    assert d == {"replicas_desired": 3, "replicas_ready": 2}
    # 준비된 파드가 없으면 readyReplicas 필드가 빠진다.
    assert kube.parse_deployment({"spec": {"replicas": 1}, "status": {}})["replicas_ready"] == 0
    assert kube.parse_hpa({"status": {"desiredReplicas": 4}}) == {"hpa_desired": 4}


DEPLOYMENT = json.dumps({"spec": {"replicas": 2}, "status": {"readyReplicas": 1}})
HPA = json.dumps({"status": {"desiredReplicas": 3}})
REFUSED = subprocess.CalledProcessError(1, "kubectl", stderr="connection refused\n")


@pytest.fixture
def kubectl(monkeypatch):
    """kubectl이 주어진 순서대로 답하게 한다. 글자는 stdout이고 예외는 그대로 던진다."""

    def use(*answers):
        left = list(answers)

        def run(cmd, **kwargs):
            answer = left.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return subprocess.CompletedProcess(cmd, 0, stdout=answer, stderr="")

        monkeypatch.setattr(subprocess, "run", run)
        return left

    monkeypatch.setattr("time.sleep", lambda s: None)
    return use


def test_replica_status_without_hpa(kubectl, capsys):
    """--ignore-not-found를 준 kubectl은 객체가 없으면 아무것도 찍지 않고 0으로 끝난다."""
    kubectl(DEPLOYMENT, "")
    row = kube.replica_status("llm", "x")
    assert (row["replicas_desired"], row["replicas_ready"]) == (2, 1)
    assert math.isnan(row["hpa_desired"])
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "failure", [REFUSED, subprocess.TimeoutExpired("kubectl", 10), '{"spec": {"repl']
)
def test_replica_status_retries_a_failed_kubectl(kubectl, capsys, failure):
    left = kubectl(failure, DEPLOYMENT, failure, HPA)
    assert kube.replica_status("llm", "x") == {
        "replicas_desired": 2,
        "replicas_ready": 1,
        "hpa_desired": 3,
    }
    assert left == []
    err = capsys.readouterr().err
    assert err.count("다시 시도") == 2
    assert kube.GAVE_UP not in err


def test_replica_status_leaves_blanks_when_kubectl_keeps_failing(kubectl, capsys):
    kubectl(*[REFUSED] * kube.ATTEMPTS)
    row = kube.replica_status("llm", "x")
    assert set(row) == {"replicas_desired", "replicas_ready", "hpa_desired"}
    assert all(math.isnan(v) for v in row.values())
    err = capsys.readouterr().err
    assert err.count("다시 시도") == kube.ATTEMPTS - 1
    assert err.count(kube.GAVE_UP) == 1
    assert "connection refused" in err


def test_failed_hpa_query_is_not_taken_for_a_missing_hpa(kubectl, capsys):
    kubectl(DEPLOYMENT, *[REFUSED] * kube.ATTEMPTS)
    row = kube.replica_status("llm", "x")
    assert row["replicas_ready"] == 1
    assert math.isnan(row["hpa_desired"])
    assert kube.GAVE_UP in capsys.readouterr().err


def _at(hour: int, minute: int, second: int) -> float:
    return datetime(2026, 10, 14, hour, minute, second, tzinfo=UTC).timestamp()


HPA_WATCH = """\
<none>                 1
<none>                 1
2026-10-14T05:00:30Z   2
2026-10-14T05:00:30Z   2
2026-10-14T05:01:00Z   3
2026-10-14T05:01:00Z   <none>
2026-10-14T05:09:00Z   2
2026-10-14T05:0
"""

PODS_WATCH = """\
llm-a   2026-10-14T04:50:00Z   True     2026-10-14T04:50:10Z
llm-b   2026-10-14T05:00:30Z   <none>   <none>
llm-b   2026-10-14T05:00:30Z   False    2026-10-14T05:00:31Z
llm-b   2026-10-14T05:00:30Z   True     2026-10-14T05:00:42Z
llm-b   2026-10-14T05:00:30Z   False    2026-10-14T05:09:01Z
llm-b   2026-10-14T05:00:30Z   True     2026-10-14T05:09:30Z
llm-c   2026-10-14T05:00:59Z   False    2026-10-14T05:01:00Z
llm-d   2026-10-14T05:0
"""


def test_parse_hpa_watch_keeps_only_rescales():
    assert kube.parse_hpa_watch(HPA_WATCH) == [
        {"timestamp": _at(5, 0, 30), "from_replicas": 1, "to_replicas": 2},
        {"timestamp": _at(5, 1, 0), "from_replicas": 2, "to_replicas": 3},
        {"timestamp": _at(5, 9, 0), "from_replicas": 3, "to_replicas": 2},
    ]
    assert kube.parse_hpa_watch("") == []


@pytest.mark.parametrize(
    "line",
    [
        "2026-10-14T05:00:30Z 3",  # 시각이 그대로면 HPA가 스케일한 것이 아니다.
        "2026-10-14T05:01:00Z 2",
        "<none> 1",
    ],
)
def test_parse_hpa_watch_needs_a_new_time_and_a_new_count(line):
    assert kube.parse_hpa_watch(f"2026-10-14T05:00:30Z 2\n{line}\n") == []


def test_parse_pods_watch_takes_first_ready_time():
    pods = kube.parse_pods_watch(PODS_WATCH)
    assert set(pods) == {"llm-a", "llm-b", "llm-c"}
    # 종료하면서 Ready가 False로 돌아가도 처음 True가 된 시각을 유지한다.
    assert pods["llm-b"] == {"created": _at(5, 0, 30), "ready": _at(5, 0, 42)}
    assert pods["llm-c"]["created"] == _at(5, 0, 59)
    assert math.isnan(pods["llm-c"]["ready"])
