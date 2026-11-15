"""액추에이터 dry-run. kubectl 은 conftest 가 '없음'으로 바꿔 둔다. 있는 경우는 subprocess.run 을 가짜로."""
import subprocess

import pytest

from rca import actuator
from rca.planner import Planner


def cand(action_id, cause="memory_leak", level=3):
    for c in Planner().plan(cause, level).candidates:
        if c.action_id == action_id:
            return c
    raise AssertionError(action_id)


def test_fill_templates():
    assert actuator.fill("kubectl scale deployment/<name> --replicas=<current+2>", {"name": "svc", "current": 3}) \
        == "kubectl scale deployment/svc --replicas=5"
    assert actuator.fill("kubectl set resources deployment/<name> --limits=memory=<value>", {"name": "svc", "value": "1Gi"}) \
        == "kubectl set resources deployment/svc --limits=memory=1Gi"
    with pytest.raises(KeyError):
        actuator.fill("kubectl delete pod <pod>", {"name": "svc"})


def test_dry_run_without_kubectl_returns_none():
    r = actuator.dry_run(cand("A3"), {"name": "ts-order-service", "value": "1Gi"})
    assert r["ok"] is None and r["output"] == "kubectl 없음"
    assert r["command"] == "kubectl set resources deployment/ts-order-service --limits=memory=1Gi --dry-run=server"


def test_dry_run_missing_placeholder_is_failure():
    r = actuator.dry_run(cand("A3"), {"name": "ts-order-service"})
    assert r["ok"] is False and "<value>" in r["output"]


def fake_kubectl(monkeypatch, returncode, stdout="", stderr=""):
    ran = []

    def run(args, **kw):
        ran.append(args)
        return subprocess.CompletedProcess(args, returncode, stdout, stderr)

    monkeypatch.setattr(actuator.shutil, "which", lambda name: "C:/bin/kubectl.exe")
    monkeypatch.setattr(actuator.subprocess, "run", run)
    return ran


def test_dry_run_with_kubectl_ok(monkeypatch):
    ran = fake_kubectl(monkeypatch, 0, stdout="deployment.apps/ts-order-service resource requirements updated (server dry run)")
    r = actuator.dry_run(cand("A3"), {"name": "ts-order-service", "value": "1Gi"})
    assert r["ok"] is True and ran[0][-1] == "--dry-run=server"


def test_dry_run_with_kubectl_but_no_cluster(monkeypatch):
    fake_kubectl(monkeypatch, 1, stderr="The connection to the server localhost:8080 was refused")
    r = actuator.dry_run(cand("A11"), {"name": "ts-order-service"})
    assert r["ok"] is None and "클러스터 없음" in r["output"]


MEMCACHE_STDERR = (
    'E1115 11:29:58.676847   21516 memcache.go:381] "Couldn\'t get current server API group list" '
    'err="Get \\"http://localhost:8080/api?timeout=32s\\": dial tcp [::1]:8080: connectex: refused"\n'
    'E1115 11:29:58.681407   21516 memcache.go:381] "Couldn\'t get current server API group list" '
    'err="Get \\"http://localhost:8080/api?timeout=32s\\": dial tcp [::1]:8080: connectex: refused"\n'
    '\n'
    'Unable to connect to the server: dial tcp [::1]:8080: connectex: No connection could be made '
    'because the target machine actively refused it.\n'
)


def test_dry_run_reason_is_last_stderr_line_only(monkeypatch):
    """여러 줄 stderr → output 은 원문 전체, reason 은 마지막 비어 있지 않은 줄만 (memcache.go 경고 제외)."""
    fake_kubectl(monkeypatch, 1, stderr=MEMCACHE_STDERR)
    r = actuator.dry_run(cand("A11"), {"name": "ts-order-service"})
    assert r["ok"] is None
    assert "memcache.go" in r["output"] and r["output"].count("\n") >= 3          # 원문 그대로
    assert r["reason"] == ("클러스터 없음: Unable to connect to the server: dial tcp [::1]:8080: connectex: "
                           "No connection could be made because the target machine actively refused it.")
    assert "memcache.go" not in r["reason"] and "\n" not in r["reason"]


def test_short_reason_caps_at_200_chars():
    long_line = "x" * 500
    reason = actuator.short_reason(f"warning line\n{long_line}\n", "클러스터 없음: ")
    assert len(reason) == actuator.REASON_MAX and reason.endswith("…") and reason.startswith("클러스터 없음: xxx")
    assert actuator.short_reason("") == ""


def test_dry_run_with_kubectl_real_failure(monkeypatch):
    fake_kubectl(monkeypatch, 1, stderr='Error from server (NotFound): deployments.apps "ts-order-service" not found')
    r = actuator.dry_run(cand("A11"), {"name": "ts-order-service"})
    assert r["ok"] is False and "NotFound" in r["output"]
    assert r["reason"] == 'Error from server (NotFound): deployments.apps "ts-order-service" not found'


def test_execute_refused_without_env(monkeypatch):
    ran = fake_kubectl(monkeypatch, 0)
    r = actuator.execute(cand("A11"), {"name": "ts-order-service"})
    assert r["ok"] is False and r["executed"] is False and "RCA_EXECUTE" in r["output"]
    assert ran == []


def test_execute_runs_only_with_env(monkeypatch):
    ran = fake_kubectl(monkeypatch, 0, stdout="deployment.apps/ts-order-service rolled back")
    monkeypatch.setenv("RCA_EXECUTE", "1")
    r = actuator.execute(cand("A11"), {"name": "ts-order-service"})
    assert r["ok"] is True and r["executed"] is True
    assert ran[0] == ["kubectl", "rollout", "undo", "deployment/ts-order-service"]     # --dry-run 없이
