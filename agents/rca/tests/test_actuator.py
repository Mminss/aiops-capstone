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
    assert r["ok"] is True and "--dry-run=server" in ran[0]


# ---- 네임스페이스: 모든 kubectl 명령 끝에 -n <RCA_NAMESPACE> ----
def test_every_kubectl_call_gets_namespace_flag(monkeypatch):
    ran = fake_kubectl(monkeypatch, 0, stdout="2Gi")
    actuator.current_memory_limit("ts-order-service")
    r = actuator.dry_run(cand("A11"), {"name": "ts-order-service"})
    monkeypatch.setenv("RCA_EXECUTE", "1")
    actuator.execute(cand("A11"), {"name": "ts-order-service"})
    actuator.rollback("kubectl scale deployment/ts-order-service --replicas=2")
    assert len(ran) == 4 and all(a[-2:] == ["-n", "default"] for a in ran)          # 기본 default
    assert r["command"] == "kubectl rollout undo deployment/ts-order-service --dry-run=server -n default"


def test_namespace_from_env(monkeypatch):
    monkeypatch.setenv("RCA_NAMESPACE", "train-ticket")
    ran = fake_kubectl(monkeypatch, 0)
    r = actuator.dry_run(cand("A11"), {"name": "ts-order-service"})
    assert ran[0][-2:] == ["-n", "train-ticket"] and r["command"].endswith("-n train-ticket")
    assert actuator.namespace() == "train-ticket"


# ---- 조치별 dry-run 템플릿 (카탈로그 dry_run): rollout restart·pause 는 --dry-run 이 없어 patch 로 ----
def test_a7_dry_run_uses_patch_with_restartedAt(monkeypatch):
    ran = fake_kubectl(monkeypatch, 0, stdout="deployment.apps/ts-order-service patched (server dry run)")
    r = actuator.dry_run(cand("A7"), {"name": "ts-order-service"})
    assert r["ok"] is True
    args = ran[0]
    assert args[:3] == ["kubectl", "patch", "deployment/ts-order-service"] and "rollout" not in args
    patch = args[args.index("-p") + 1]
    assert patch.startswith('{"spec":{"template":{"metadata":{"annotations":{"kubectl.kubernetes.io/restartedAt":"20')
    assert patch.endswith('Z"}}}}}') and "'" not in patch                        # JSON 한 인자, 셸 작은따옴표는 벗겨짐
    assert "--dry-run=server" in args and args[-2:] == ["-n", "default"]


def test_a12_dry_run_uses_patch_paused(monkeypatch):
    ran = fake_kubectl(monkeypatch, 0, stdout="deployment.apps/ts-order-service patched (server dry run)")
    r = actuator.dry_run(cand("A12", cause="deploy_regression", level=2), {"name": "ts-order-service"})
    assert r["ok"] is True
    args = ran[0]
    assert args[:3] == ["kubectl", "patch", "deployment/ts-order-service"]
    assert args[args.index("-p") + 1] == '{"spec":{"paused":true}}' and "--dry-run=server" in args


def test_execute_ignores_dry_run_template(monkeypatch):
    """실제 실행은 execute 템플릿(rollout restart) 그대로 — dry_run 템플릿은 게이트 3 전용."""
    ran = fake_kubectl(monkeypatch, 0)
    monkeypatch.setenv("RCA_EXECUTE", "1")
    r = actuator.execute(cand("A7"), {"name": "ts-order-service"})
    assert r["ok"] is True and ran[0] == ["kubectl", "rollout", "restart", "deployment/ts-order-service", "-n", "default"]


def test_actions_without_dry_run_template_append_flag_to_execute():
    from rca.planner import ActionCandidate, load_catalog
    target = {"name": "svc", "value": "1Gi", "current": 2, "pod": "p"}
    for action_id in ("A1", "A3", "A6", "A11"):
        c = ActionCandidate(action_id, 1.0, load_catalog()["actions"][action_id])
        assert c.dry_run_template is None
        assert actuator.dry_run_command(c, target) == actuator.fill(c.execute, target) + " --dry-run=server"


# ---- 롤백 명령 (카탈로그 rollback_cmd) ----
def test_rollback_command_filled_from_target():
    assert actuator.rollback_command(cand("A3"), {"name": "svc", "value": "3072Mi", "current_memory": "2Gi"}) \
        == "kubectl set resources deployment/svc --limits=memory=2Gi"
    assert actuator.rollback_command(cand("A1", cause="resource_shortage", level=2), {"name": "svc", "current": 2}) \
        == "kubectl scale deployment/svc --replicas=2"
    assert actuator.rollback_command(cand("A12", cause="deploy_regression", level=2), {"name": "svc"}) \
        == "kubectl rollout resume deployment/svc"
    assert actuator.rollback_command(cand("A11"), {"name": "svc"}) is None                 # undo 가 곧 롤백 — 없음
    assert actuator.rollback_command(cand("A1", cause="resource_shortage", level=2), {"name": "svc"}) is None   # 자리 못 채움


def test_rollback_refused_without_env_and_runs_with_env(monkeypatch):
    ran = fake_kubectl(monkeypatch, 0, stdout="deployment.apps/svc resource requirements updated")
    r = actuator.rollback("kubectl set resources deployment/svc --limits=memory=2Gi")
    assert r["ok"] is False and r["executed"] is False and ran == []
    monkeypatch.setenv("RCA_EXECUTE", "1")
    r = actuator.rollback("kubectl set resources deployment/svc --limits=memory=2Gi")
    assert r["ok"] is True and r["executed"] is True
    assert ran[0] == ["kubectl", "set", "resources", "deployment/svc", "--limits=memory=2Gi", "-n", "default"]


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
    assert ran[0] == ["kubectl", "rollout", "undo", "deployment/ts-order-service", "-n", "default"]     # --dry-run 없이


# ---- 메모리 한도 (A3) ----
A3_PARAMS = {"increase_factor": 1.5, "default_value": "1Gi", "max_value": "4Gi"}


@pytest.mark.parametrize("text,mi", [("2Gi", 2048), ("512Mi", 512), ("1536Mi", 1536), ("1G", 953), ("4Gi", 4096),
                                     ("1073741824", 1024), ("0.5Gi", 512), ("2048Ki", 2)])
def test_parse_mem_mi(text, mi):
    assert actuator.parse_mem_mi(text) == mi


def test_parse_mem_mi_rejects_garbage():
    for bad in ("", "abc", "2Gib", "1.5 cores"):
        with pytest.raises(ValueError):
            actuator.parse_mem_mi(bad)


def test_memory_target_raises_by_factor_in_mi():
    assert actuator.memory_target("2Gi", A3_PARAMS) == {"value": "3072Mi", "current_memory": "2Gi", "assumed": []}
    assert actuator.memory_target("512Mi", A3_PARAMS)["value"] == "768Mi"


def test_memory_target_unknown_current_uses_default():
    assert actuator.memory_target(None, A3_PARAMS) == {"value": "1Gi", "current_memory": None, "assumed": ["memory_limit"]}


def test_memory_target_is_capped_at_max():
    assert actuator.memory_target("3Gi", A3_PARAMS)["value"] == "4096Mi"      # 3×1.5 = 4.5Gi → max 4Gi
    assert actuator.memory_target("4Gi", A3_PARAMS)["value"] == "4096Mi"      # 이미 max → 새 값 = 현재 → dry-run 에서 block
    assert actuator.memory_target("8Gi", A3_PARAMS)["value"] == "4096Mi"


def test_dry_run_blocks_when_new_limit_not_higher():
    t = {"name": "ts-order-service", **actuator.memory_target("4Gi", A3_PARAMS)}
    r = actuator.dry_run(cand("A3"), t)
    assert r["ok"] is False and r["reason"] == "한도 상향 아님(현재 4Gi ≥ 새 값 4096Mi)"
    r = actuator.dry_run(cand("A3"), {"name": "ts-order-service", **actuator.memory_target("2Gi", A3_PARAMS)})
    assert r["ok"] is None and r["command"].endswith("--limits=memory=3072Mi --dry-run=server")


def test_dry_run_marks_assumed_memory_limit_in_reason():
    r = actuator.dry_run(cand("A3"), {"name": "ts-order-service", **actuator.memory_target(None, A3_PARAMS)})
    assert r["ok"] is None and r["reason"] == "kubectl 없음 (가정값: memory_limit)"


def test_current_memory_limit_without_kubectl_is_none():
    assert actuator.current_memory_limit("ts-order-service") is None


def test_current_memory_limit_reads_jsonpath(monkeypatch):
    ran = fake_kubectl(monkeypatch, 0, stdout="2Gi")
    assert actuator.current_memory_limit("ts-order-service") == "2Gi"
    assert ran[0][:4] == ["kubectl", "get", "deployment/ts-order-service", "-o"]
    assert ran[0][4] == "jsonpath={.spec.template.spec.containers[0].resources.limits.memory}"


def test_current_memory_limit_no_cluster_or_empty_is_none(monkeypatch):
    fake_kubectl(monkeypatch, 1, stderr="The connection to the server localhost:8080 was refused")
    assert actuator.current_memory_limit("ts-order-service") is None
    fake_kubectl(monkeypatch, 0, stdout="")                                   # limit 이 안 걸린 Deployment
    assert actuator.current_memory_limit("ts-order-service") is None


# ---- Deployment 현재 값: replicas · CPU limit ----
def test_current_replicas_reads_jsonpath(monkeypatch):
    ran = fake_kubectl(monkeypatch, 0, stdout="2")
    assert actuator.current_replicas("ts-order-service") == 2
    assert ran[0][:5] == ["kubectl", "get", "deployment/ts-order-service", "-o", "jsonpath={.spec.replicas}"]
    assert ran[0][-2:] == ["-n", "default"]


def test_current_replicas_none_without_cluster_or_garbage(monkeypatch, capsys):
    assert actuator.current_replicas("ts-order-service") is None                   # kubectl 없음 (conftest)
    fake_kubectl(monkeypatch, 1, stderr="The connection to the server localhost:8080 was refused")
    assert actuator.current_replicas("ts-order-service") is None
    fake_kubectl(monkeypatch, 0, stdout="abc")
    assert actuator.current_replicas("ts-order-service") is None
    assert "replicas 값을 읽을 수 없음" in capsys.readouterr().out


@pytest.mark.parametrize("text,cores", [("2", 2.0), ("500m", 0.5), ("1.5", 1.5), ("100m", 0.1), ("0", 0.0)])
def test_parse_cpu_cores(text, cores):
    assert actuator.parse_cpu_cores(text) == pytest.approx(cores)


def test_current_cpu_limit_cores(monkeypatch, capsys):
    ran = fake_kubectl(monkeypatch, 0, stdout="500m")
    assert actuator.current_cpu_limit_cores("ts-order-service") == pytest.approx(0.5)
    assert ran[0][4] == "jsonpath={.spec.template.spec.containers[0].resources.limits.cpu}"
    fake_kubectl(monkeypatch, 0, stdout="")                                       # limit 이 안 걸린 Deployment
    assert actuator.current_cpu_limit_cores("ts-order-service") is None
    fake_kubectl(monkeypatch, 0, stdout="2Gi")
    assert actuator.current_cpu_limit_cores("ts-order-service") is None
    with pytest.raises(ValueError):
        actuator.parse_cpu_cores("2Gi")
