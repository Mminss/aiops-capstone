"""파이프라인 한 바퀴. 에이전트는 common/mocks fixture (clients.acall 을 바꿔 끼움), kubectl 은 없음."""
import asyncio
import time
from datetime import timedelta

import pytest

from common.envelope import parse_card
from rca import actuator, clients, pipeline
from rca.evidence import EvidenceSet
from rca.incidents import iso
from rca.planner import load_policy

from tests.cards import log_detection, log_prediction, metric_prediction, trace_detection
from tests.test_actuator import fake_deployment
from tests.test_evidence import NOW, fake_agents, incident, mock_tool


async def settle(inc, decision="reject"):
    """승인 대기(A11 require_approval 이 첫 후보)에 걸리면 decision 으로 답해 끝까지. None 이면 awaiting_approval 그대로 둔다."""
    while decision and inc.status == "awaiting_approval":
        await pipeline.decide(inc, decision, approver="test", now=NOW)
    return inc


def run(inc, decision="reject"):
    """파이프라인 한 바퀴 + settle. 기본은 reject — memory_leak 의 첫 후보 A11 은 schema_changed 를 몰라 늘 승인 대기이므로
    거절해서 다음 후보 A3(auto) 경로를 본다. decision=None 이면 A11 승인 대기 상태에서 멈춘다."""
    async def main():
        await pipeline.run(inc, now=NOW)
        return await settle(inc, decision)
    return asyncio.run(main())


@pytest.mark.parametrize(
    "trace_available, expected_services",
    [(True, ["ts-order-service", "ts-payment-service"]),
     (False, ["ts-order-service"])],
    ids=["with-trace-edge", "without-trace-evidence"],
)
def test_full_run_reaches_verifying(monkeypatch, capsys, trace_available, expected_services):
    calls = fake_agents(monkeypatch)
    original_call = clients.acall

    async def query(agent, tool, **args):
        response = await original_call(agent, tool, **args)
        if not trace_available and (agent, tool) == ("trace", "get_evidence"):
            return {**response, "evidence": [],
                    "context": {**response.get("context", {}), "status": "no_evidence"}}
        return response

    monkeypatch.setattr(clients, "acall", query)
    inc = run(incident(log_prediction(), metric_prediction()))
    assert inc.status == "verifying" and inc.cause == "memory_leak" and inc.confidence >= 0.8
    assert [a["action_id"] for a in inc.action_plan if "score" in a] == ["A11", "A3"]
    assert [d["action_id"] + ":" + d["result"] for d in inc.gate_decisions] == ["A11:require_approval", "A3:auto"]
    assert "schema_changed" in inc.gate_decisions[0]["reason"]
    a = inc.actions[0]
    assert a["action_id"] == "A3" and a["t0"] == "2026-11-09T05:22:00.000Z"
    assert a["dry_run"]["ok"] is None and "--dry-run=server" in a["dry_run"]["command"]
    assert a["verification"] == {"accepted": True, "max_wait_s": 120}
    sv = [args for ag, t, args in calls if (ag, t) == ("metric", "start_verification")]
    assert sv == [{"incident_id": inc.incident_id, "service": "ts-order-service", "action_id": "A3", "t0": a["t0"],
                   "action_started_at": a["t0"],                                                   # dry-run → t0 와 같다 (#62)
                   "target": "deployment/ts-order-service", "parameters": {"memory": "1Gi"},      # kubectl 없음 → default_value
                   "affected_services": expected_services, "level": 2}]
    assert a["started_at"] == a["t0"] and a["rollout"] is None
    assert a["parameters"] == {"memory": "1Gi"} and a["target"]["assumed"] == ["memory_limit"]


def test_state_from_series_and_policy(monkeypatch, capsys):
    fake_agents(monkeypatch)
    ic = load_policy()["impact_check"]
    inc = run(incident(metric_prediction()))
    # get_series mock: cpu_cores [0.61, 0.63, null, 0.70] → 0.70 / (replicas × cpu_limit_cores), kubectl 없음 → 둘 다 가정값
    assert f"cpu_cores 0.7 / (replicas {ic['assume_replicas']} × limit {ic['cpu_limit_cores']} (가정))" in inc.actions[0]["state"]
    assert f"replicas 가정 {ic['assume_replicas']}" in inc.actions[0]["state"]
    assert all("(가정값)" in d["checks"][1]["reason"] for d in inc.gate_decisions)
    assert "cpu_ratio 조건 제외" in next(d for d in inc.gate_decisions if d["action_id"] == "A3")["checks"][1]["reason"]


def test_cpu_ratio_divides_by_replicas_times_limit():
    pol = {"impact_check": {"min_replicas": 2, "max_cpu_ratio": 0.6, "cpu_limit_cores": 2.0, "assume_replicas": 2}}
    es = EvidenceSet(series={"cpu_cores": [0.61, 0.63, None, 0.70]})
    st = pipeline.build_state(es, pol)
    assert st.replicas == 2 and st.cpu_ratio == pytest.approx(0.70 / (2 * 2.0)) == pytest.approx(0.175)
    assert st.assumed == ["replicas", "cpu_limit_cores"]
    es.series["replicas"] = 4
    assert pipeline.build_state(es, pol).cpu_ratio == pytest.approx(0.70 / (4 * 2.0))
    # replicas 를 모르면(assume_replicas null) cpu_ratio 도 없음 → 게이트 2 insufficient_data
    pol["impact_check"]["assume_replicas"] = None
    st = pipeline.build_state(EvidenceSet(series={"cpu_cores": [0.70]}), pol)
    assert st.replicas is None and st.cpu_ratio is None


def test_unknown_cause_at_level_1_keeps_diagnosing(monkeypatch, capsys):
    fake_agents(monkeypatch)
    inc = incident(log_prediction())                          # Log 예측 한 장 → EV-05 없음 → 원인 불명
    inc.level = 1
    run(inc)
    assert inc.status == "diagnosing" and inc.cause is None and inc.actions == []
    assert inc.note == "원인 불명 — 추가 증거 대기"


def test_unknown_cause_at_level_2_escalates(monkeypatch, capsys):
    fake_agents(monkeypatch)
    ev17_only = [e for e in metric_prediction()["evidence"] if e["ev_code"] == "EV-17"]
    inc = run(incident(metric_prediction(evidence=ev17_only)))   # L2인데 EV-05 없음
    assert inc.level == 2 and inc.status == "escalated" and inc.cause is None and inc.action_plan == []
    assert inc.note.startswith("원인 없음")


def test_unknown_cause_escalates(monkeypatch, capsys):
    fake_agents(monkeypatch, down=("metric",))              # Metric 없으면 EV-05 없음 → memory_leak 필수 없음
    inc = run(incident(log_prediction()))                   # incident() 는 level 2
    assert inc.status == "escalated" and inc.cause is None and inc.actions == [] and inc.action_plan == []
    assert inc.note.startswith("원인 없음")


def no_level_1_actions(monkeypatch):
    """L1 에 낼 조치가 없는 원인처럼 만든다 (memory_leak 은 A3 가 L1 부터라 planner 를 L1 에서만 빈 Plan 으로)."""
    from rca.planner import Plan
    real = pipeline.planner.plan
    monkeypatch.setattr(pipeline.planner, "plan", lambda cause, level: real(cause, level) if level > 1 else
                        Plan(cause, level, excluded=[{"action_id": "A11", "reason": f"levels [2, 3, 4]에 {level} 없음", "kind": "level"}]))


def test_no_candidate_at_level_1_keeps_diagnosing(monkeypatch, capsys):
    """L1 예측 카드로 원인은 나왔지만 L1 에서 낼 조치가 없음 → escalated 가 아니라 diagnosing 으로 L2 카드를 기다린다.
    action_plan(제외 사유)·cause·confidence 는 그대로 남아 get_incident 에서 보인다."""
    fake_agents(monkeypatch)
    no_level_1_actions(monkeypatch)
    inc = incident(log_prediction(), metric_prediction())
    inc.level = 1
    run(inc)
    assert inc.status == "diagnosing" and inc.cause == "memory_leak" and inc.confidence >= 0.8
    assert inc.actions == [] and inc.action_plan and all(a.get("excluded") for a in inc.action_plan)
    assert "levels" in inc.action_plan[0]["reason"] and "1 없음" in inc.action_plan[0]["reason"]
    assert inc.note.startswith("조치 가능 단계 대기") and "원인 memory_leak" in inc.note
    assert inc.escalate_timer is None and inc.is_open
    assert "diagnosing 유지: 조치 가능 단계 대기" in capsys.readouterr().out


def test_level_1_memory_leak_runs_a3(monkeypatch, capsys):
    """Metric 예측 카드 한 장(L1)으로 memory_leak 이면 A3(L1 부터 허용)가 자동 후보 → dry-run → start_verification(level 1).
    A11·A7 은 L1 밖이라 제외 사유로만 남는다."""
    calls = fake_agents(monkeypatch)
    inc = incident(metric_prediction())
    inc.level = 1
    run(inc)
    assert inc.status == "verifying" and inc.cause == "memory_leak" and inc.confidence >= 0.8
    assert [a["action_id"] for a in inc.action_plan if "score" in a] == ["A3"]
    assert {a["action_id"] for a in inc.action_plan if a.get("excluded")} == {"A11", "A7"}
    assert [d["action_id"] + ":" + d["result"] for d in inc.gate_decisions] == ["A3:auto"]
    assert inc.actions[0]["action_id"] == "A3"
    sv = [args for ag, t, args in calls if (ag, t) == ("metric", "start_verification")]
    assert len(sv) == 1 and sv[0]["action_id"] == "A3" and sv[0]["level"] == 1


def test_no_candidate_at_level_2_escalates(monkeypatch, capsys):
    """같은 상황이 L2 면 지금처럼 escalated (memory_leak 후보가 L2 에 있으므로 planner 를 빈 Plan 으로 바꿔 본다)."""
    from rca.planner import Plan
    fake_agents(monkeypatch)
    monkeypatch.setattr(pipeline.planner, "plan",
                        lambda cause, level: Plan(cause, level, excluded=[{"action_id": "A3", "reason": f"levels [3, 4]에 {level} 없음", "kind": "level"}]))
    inc = run(incident(log_prediction(), metric_prediction()))   # incident() 는 level 2
    assert inc.level == 2 and inc.status == "escalated" and inc.cause == "memory_leak"
    assert inc.actions == [] and all(a.get("excluded") for a in inc.action_plan)
    assert inc.note == "단계 2에서 낼 수 있는 조치 후보 없음"


def test_metric_silent_at_verification_escalates(monkeypatch, capsys):
    from common.mocks.mock_server import MockServer
    from rca import clients

    async def acall(agent, tool, timeout_s=5, **args):
        if tool == "start_verification":
            return None
        return await mock_tool(agent, tool, args)

    monkeypatch.setattr(clients, "acall", acall)
    inc = run(incident(log_prediction(), metric_prediction()))
    assert inc.status == "escalated" and inc.actions[0]["action_id"] == "A3" and inc.actions[0]["verification"] is None
    assert "start_verification" in inc.note


def test_kill_switch_escalates(monkeypatch, capsys):
    fake_agents(monkeypatch)
    monkeypatch.setenv("RCA_KILL_SWITCH", "1")
    inc = run(incident(log_prediction(), metric_prediction()))
    assert inc.status == "escalated"
    assert all(d["result"] == "block" and d["gate_name"] == "policy" for d in inc.gate_decisions)


def test_trace_card_does_not_change_outcome(monkeypatch, capsys):
    fake_agents(monkeypatch)
    inc = run(incident(log_prediction(), metric_prediction(), trace_detection()))
    assert inc.status == "verifying" and inc.actions[0]["action_id"] == "A3"


def test_trace_callee_goes_into_affected_services(monkeypatch, capsys):
    calls = fake_agents(monkeypatch)
    run(incident(log_prediction(), metric_prediction(), trace_detection()))
    sv = next(args for ag, t, args in calls if (ag, t) == ("metric", "start_verification"))
    assert sv["affected_services"] == ["ts-order-service", "ts-payment-service"]      # EV-12 data.callee, 중복 제거
    assert sv["target"] == "deployment/ts-order-service" and sv["level"] == 2


def test_gate_check_does_not_block_event_loop(monkeypatch, capsys):
    """dry-run(subprocess 15초)이 루프를 막으면 그동안 카드를 못 받는다 — to_thread 로 돌리는지 틱으로 확인."""
    fake_agents(monkeypatch)

    def slow_dry_run(c, t):
        time.sleep(0.5)
        return {"ok": None, "command": "x", "output": "kubectl 없음", "reason": "kubectl 없음"}

    monkeypatch.setattr(actuator, "dry_run", slow_dry_run)
    ticks = 0

    async def ticker(stop: asyncio.Event):
        nonlocal ticks
        while not stop.is_set():
            ticks += 1
            await asyncio.sleep(0.05)

    async def main():
        stop = asyncio.Event()
        t = asyncio.create_task(ticker(stop))
        inc = await settle(await pipeline.run(incident(log_prediction(), metric_prediction()), now=NOW))
        stop.set()
        await t
        return inc

    inc = asyncio.run(main())
    assert inc.status == "verifying" and len(inc.gate_decisions) == 2          # dry-run 두 번 = 1초
    assert ticks >= 5


# ---- A3 메모리 한도: 현재 값(kubectl) × increase_factor, max_value 로 제한 ----
def test_a3_raises_current_limit_by_factor(monkeypatch, capsys):
    calls = fake_agents(monkeypatch)
    monkeypatch.setattr(actuator, "deployment_snapshot", lambda name: {"replicas": None, "cpu_limit_cores": None, "memory_limit": "2Gi"})
    inc = run(incident(log_prediction(), metric_prediction()))
    a = inc.actions[0]
    assert a["action_id"] == "A3" and a["target"]["value"] == "3072Mi" and a["target"]["current_memory"] == "2Gi"
    assert a["target"]["assumed"] == [] and "--limits=memory=3072Mi" in a["dry_run"]["command"]
    assert a["parameters"] == {"memory": "3072Mi"}
    sv = next(args for ag, t, args in calls if (ag, t) == ("metric", "start_verification"))
    assert sv["parameters"] == {"memory": "3072Mi"}


def test_a3_unknown_current_limit_uses_default_and_marks_assumed(monkeypatch, capsys):
    fake_agents(monkeypatch)
    monkeypatch.setattr(actuator, "deployment_snapshot", lambda name: None)
    inc = run(incident(log_prediction(), metric_prediction()))
    a = inc.actions[0]
    assert a["target"]["value"] == "1Gi" and a["target"]["current_memory"] is None
    assert a["target"]["assumed"] == ["memory_limit"]
    assert "가정값: memory_limit" in a["dry_run"]["reason"]
    assert "가정값: memory_limit" in next(d for d in inc.gate_decisions if d["action_id"] == "A3")["checks"][2]["reason"]


def test_a3_at_max_value_is_blocked_at_gate_3(monkeypatch, capsys):
    fake_agents(monkeypatch)
    monkeypatch.setattr(actuator, "deployment_snapshot", lambda name: {"replicas": 2, "cpu_limit_cores": 2.0, "memory_limit": "4Gi"})   # max_value 4Gi → 새 값 4096Mi = 현재
    inc = run(incident(log_prediction(), metric_prediction()))
    d = next(d for d in inc.gate_decisions if d["action_id"] == "A3")
    assert d["result"] == "block" and d["gate"] == 3
    assert "한도 상향 아님(현재 4Gi ≥ 새 값 4096Mi)" in d["reason"]
    assert inc.status == "escalated" and inc.actions == []                          # A11 승인 거절 · A3 block → 남은 후보 없음
    assert inc.note.startswith(pipeline.NO_CANDIDATE_LEFT) and "A3 block@dry_run" in inc.note


# ---- 실제 적용 경로: RCA_EXECUTE=1 + 게이트 auto + dry-run ok True 일 때만 actuator.execute ----
def kubectl_commands(ran):
    """kubectl 호출 순서 (조회 `get` 은 뺀다 — Deployment snapshot 은 바퀴 첫머리에 한 번)."""
    return [" ".join(a) for a in ran if a[1] != "get"]


def test_execute_runs_when_enabled_and_dry_run_ok(monkeypatch, capsys):
    fake_agents(monkeypatch)
    ran = fake_deployment(monkeypatch)                                 # get -o json: replicas 2 · cpu 2 · memory 2Gi, dry-run·execute 는 returncode 0
    monkeypatch.setenv("RCA_EXECUTE", "1")
    monkeypatch.setenv("RCA_KUBE_CONTEXT", "kind-aiops")
    inc = run(incident(log_prediction(), metric_prediction()))
    assert inc.status == "verifying"
    a = inc.actions[0]
    assert a["action_id"] == "A3" and a["dry_run"]["ok"] is True
    assert a["executed"]["ok"] is True and a["executed"]["at"] and a["executed"]["output"] == ""
    assert a["executed"]["command"] == "kubectl set resources deployment/ts-order-service --limits=memory=3072Mi -n default --context kind-aiops"
    assert a["rollback_command"] == "kubectl set resources deployment/ts-order-service --limits=memory=2Gi"   # 실행 전 한도
    assert a["rolled_back"] is None
    cmds = kubectl_commands(ran)
    assert cmds[-2] == a["executed"]["command"]                                    # 실제 적용은 dry-run 뒤, --dry-run 없이
    assert cmds[-1] == a["rollout"]["command"] == "kubectl rollout status deployment/ts-order-service --timeout=600s -n default --context kind-aiops"
    assert len(cmds) == 4 and all("--dry-run=server" in c for c in cmds[:-2])       # 그 앞은 A11·A3 dry-run 뿐
    assert a["rollout"]["ok"] is True and a["started_at"] <= a["t0"]                # A3 는 rollout_wait — 완료 뒤 t0 (#62, 아래 전용 테스트)
    assert "execute A3: ok=True" in capsys.readouterr().out


def test_execute_skipped_without_env(monkeypatch, capsys):
    fake_agents(monkeypatch)
    ran = fake_deployment(monkeypatch)
    inc = run(incident(log_prediction(), metric_prediction()))
    a = inc.actions[0]
    assert inc.status == "verifying" and a["dry_run"]["ok"] is True
    assert a["executed"] is None and a["rollback_command"].endswith("--limits=memory=2Gi")
    assert all("--dry-run=server" in c for c in kubectl_commands(ran))              # 전부 dry-run, 실제 적용 없음


def test_execute_skipped_when_dry_run_not_confirmed(monkeypatch, capsys):
    """Deployment 는 읽혔지만(가정값 없음) dry-run ok None → RCA_EXECUTE=1 이어도 실행하지 않고 start_verification 까지만."""
    fake_agents(monkeypatch)
    ran = fake_deployment(monkeypatch)
    monkeypatch.setattr(actuator, "dry_run", lambda c, t: {"ok": None, "command": "x --dry-run=server", "output": "클러스터 없음", "reason": "클러스터 없음"})
    monkeypatch.setenv("RCA_EXECUTE", "1")
    monkeypatch.setenv("RCA_KUBE_CONTEXT", "kind-aiops")
    inc = run(incident(log_prediction(), metric_prediction()))
    a = inc.actions[0]
    assert inc.status == "verifying" and a["dry_run"]["ok"] is None and a["executed"] is None
    assert a["target"]["assumed"] == [] and kubectl_commands(ran) == []                # get 만, 실제 적용 없음
    assert "건너뜀 — dry-run 확인 못 함" in capsys.readouterr().out


def test_execute_refused_when_any_value_is_assumed(monkeypatch, capsys):
    """limit 없는 Deployment(snapshot memory_limit None) + RCA_EXECUTE=1 → 가정값(memory_limit)이 있으니 dry-run 까지만.
    executed 는 {ok None, reason} 로 이유를 남기고, 되돌릴 값을 모르니 rollback_command 도 None."""
    fake_agents(monkeypatch)
    ran = fake_deployment(monkeypatch, replicas=2, cpu="2", memory=None)
    monkeypatch.setenv("RCA_EXECUTE", "1")
    monkeypatch.setenv("RCA_KUBE_CONTEXT", "kind-aiops")
    inc = run(incident(log_prediction(), metric_prediction()))
    a = inc.actions[0]
    assert inc.status == "verifying" and a["action_id"] == "A3"
    assert a["dry_run"]["ok"] is True and "가정값: memory_limit" in a["dry_run"]["reason"]   # dry-run 은 통과했지만
    assert a["executed"] == {"ok": None, "reason": "가정값 있음 — 실행 안 함: memory_limit"}
    assert a["rollback_command"] is None and a["target"]["current_memory"] is None
    assert all("--dry-run=server" in c for c in kubectl_commands(ran))                  # 실제 적용 명령 없음
    assert "execute A3 건너뜀 — 가정값 있음" in capsys.readouterr().out


def test_execute_refused_when_replicas_or_cpu_limit_assumed(monkeypatch, capsys):
    """kubectl 없음 → replicas·cpu_limit_cores·memory_limit 전부 가정값 → 순서대로 reason 에."""
    fake_agents(monkeypatch)
    monkeypatch.setenv("RCA_EXECUTE", "1")
    monkeypatch.setenv("RCA_KUBE_CONTEXT", "kind-aiops")
    inc = run(incident(log_prediction(), metric_prediction()))
    a = inc.actions[0]
    assert a["executed"] == {"ok": None, "reason": "가정값 있음 — 실행 안 함: replicas, cpu_limit_cores, memory_limit"}
    assert a["rollback_command"] is None


# ---- (12/01, #59) RCA_EXECUTE=1 인데 RCA_KUBE_CONTEXT 가 없으면 실제 적용 안 함 (dry-run 까지, 가정값 경로와 같은 모양) ----
def test_execute_skipped_without_kube_context(monkeypatch, capsys):
    calls = fake_agents(monkeypatch)
    ran = fake_deployment(monkeypatch)
    monkeypatch.setenv("RCA_EXECUTE", "1")
    monkeypatch.delenv("RCA_KUBE_CONTEXT", raising=False)
    inc = run(incident(log_prediction(), metric_prediction()))
    a = inc.actions[0]
    assert inc.status == "verifying" and a["dry_run"]["ok"] is True and a["target"]["assumed"] == []
    assert a["executed"] == {"ok": None, "reason": "RCA_KUBE_CONTEXT 없음 — 실제 실행 거부"} and a["rollout"] is None
    assert a["t0"] == a["started_at"] == "2026-11-09T05:22:00.000Z"
    assert all("--dry-run=server" in c for c in kubectl_commands(ran)) and not any("--context" in c for c in kubectl_commands(ran))
    assert not pipeline.action_executed(inc)
    sv = [a_ for ag, t, a_ in calls if (ag, t) == ("metric", "start_verification")]
    assert len(sv) == 1 and sv[0]["t0"] == sv[0]["action_started_at"]
    assert "execute A3 건너뜀 — RCA_KUBE_CONTEXT 없음 — 실제 실행 거부 (dry-run 까지)" in capsys.readouterr().out


# ---- (12/01, #62) 파드가 바뀌는 조치는 롤아웃이 끝난 뒤 검증을 시작한다 ----
def fake_rollout(monkeypatch, status_rc=0, delay=0.0, stderr="", service="ts-order-service"):
    """fake_deployment 와 같은데 `rollout status deployment/<service>` 만 따로: rc 와 지연(초, 스레드 안 sleep). 끝난 시각을 done_at 에 남긴다."""
    import subprocess
    from datetime import datetime, timezone
    from tests.test_actuator import deployment_json
    ran, done_at = [], []
    body = deployment_json()

    def run_(args, **kw):
        ran.append(args)
        if args[1:3] == ["rollout", "status"] and f"deployment/{service}" in args:
            time.sleep(delay)
            done_at.append(datetime.now(timezone.utc))
            return subprocess.CompletedProcess(args, status_rc, "" if status_rc else f'deployment "{service}" successfully rolled out', stderr)
        out = body if (args[1] == "get" and "json" in args) else ""
        return subprocess.CompletedProcess(args, 0, out, "")

    monkeypatch.setattr(actuator.shutil, "which", lambda name: "C:/bin/kubectl.exe")
    monkeypatch.setattr(actuator.subprocess, "run", run_)
    return ran, done_at


def test_rollout_wait_sets_t0_to_completion_and_started_at_to_before_execute(monkeypatch, capsys):
    """A3(rollout_wait) 실제 적용 → rollout status 가 끝난 시각이 t0, 실행 직전 시각이 action_started_at. 둘 다 start_verification 에 간다."""
    from datetime import datetime, timezone
    calls = fake_agents(monkeypatch)
    ran, done_at = fake_rollout(monkeypatch, delay=0.2)
    monkeypatch.setenv("RCA_EXECUTE", "1")
    monkeypatch.setenv("RCA_KUBE_CONTEXT", "kind-aiops")
    before = datetime.now(timezone.utc)
    inc = run(incident(log_prediction(), metric_prediction()))
    a = inc.actions[0]
    assert inc.status == "verifying" and a["action_id"] == "A3" and a["executed"]["ok"] is True
    parse = lambda s: datetime.fromisoformat(s.replace("Z", "+00:00"))                    # noqa: E731
    ms = timedelta(milliseconds=1)                                                          # iso() 는 ms 로 내림 — 같은 ms 안이면 같게 보인다
    assert len(done_at) == 1 and before - ms <= parse(a["started_at"]) < done_at[0] - timedelta(seconds=0.19) <= parse(a["t0"]) + ms
    assert parse(a["started_at"]) <= parse(a["executed"]["at"]) <= parse(a["t0"])           # 실행 전 → 실행 → 롤아웃 완료
    assert parse(a["t0"]) - parse(a["started_at"]) >= timedelta(seconds=0.19)               # 둘의 차이 = 롤아웃 시간
    assert a["rollout"]["ok"] is True and a["rollout"]["waited_s"] >= 0.2 and a["rollout"]["reason"] is None
    assert a["rollout"]["output"] == 'deployment "ts-order-service" successfully rolled out'
    assert a["rollout"]["command"] == "kubectl rollout status deployment/ts-order-service --timeout=600s -n default --context kind-aiops"
    assert kubectl_commands(ran)[-2:] == [a["executed"]["command"], a["rollout"]["command"]]    # 실행 바로 뒤에 rollout status
    sv = [x for ag, t, x in calls if (ag, t) == ("metric", "start_verification")]
    assert len(sv) == 1 and sv[0]["t0"] == a["t0"] and sv[0]["action_started_at"] == a["started_at"] and sv[0]["t0"] != sv[0]["action_started_at"]
    out = capsys.readouterr().out
    assert f"{inc.incident_id} rollout status 대기 A3 deployment/ts-order-service (최대 600초) — 끝난 뒤 검증 시작" in out
    assert f"{inc.incident_id} rollout 완료 A3 (" in out and f"start_verification 보냄 action=A3 t0={a['t0']} action_started_at={a['started_at']}" in out


def test_rollout_timeout_escalates_without_verification_or_rollback(monkeypatch, capsys):
    """시간 안에 안 끝나면 escalated "롤아웃 미완료 — 시간 초과 …": start_verification 안 보냄, 자동 롤백 없음, 적용은 된 채(executed ok true)."""
    calls = fake_agents(monkeypatch)
    ran, _ = fake_rollout(monkeypatch, status_rc=1, stderr="error: timed out waiting for the condition")
    real = pipeline.load_policy
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real(), "rollout_timeout_s": 7})
    monkeypatch.setenv("RCA_EXECUTE", "1")
    monkeypatch.setenv("RCA_KUBE_CONTEXT", "kind-aiops")
    inc = run(incident(log_prediction(), metric_prediction()))
    a = inc.actions[0]
    assert inc.status == "escalated" and inc.is_open
    assert inc.note.startswith("롤아웃 미완료 — 시간 초과 (") and inc.note.endswith("최대 7초): error: timed out waiting for the condition (검증 안 함, 자동 롤백 없음, 사람 확인 필요)")
    assert a["executed"]["ok"] is True and pipeline.action_executed(inc) and a["rolled_back"] is None and a["verification"] is None
    assert a["rollout"]["ok"] is False and a["rollout"]["reason"] == inc.note[len("롤아웃 미완료 — "):-len(" (검증 안 함, 자동 롤백 없음, 사람 확인 필요)")]
    assert a["rollout"]["command"].endswith("--timeout=7s -n default --context kind-aiops") and a["t0"] == a["started_at"]
    assert not any((ag, t) == ("metric", "start_verification") for ag, t, _ in calls)
    assert not any("--limits=memory=2Gi" in c for c in kubectl_commands(ran))           # 롤백 명령 안 나감
    out = capsys.readouterr().out
    assert f"{inc.incident_id} rollout 시간 초과 A3: 시간 초과 (" in out and f"{inc.incident_id} escalated: 롤아웃 미완료" in out


def test_rollout_failure_or_unknown_also_escalates(monkeypatch, capsys):
    """rollout status 가 다른 이유로 실패(rc 1, 시간 초과 아님)하거나 확인 불가(클러스터 없음)여도 escalated — 검증은 시작하지 않는다."""
    fake_agents(monkeypatch)
    fake_rollout(monkeypatch, status_rc=1, stderr='Error from server (NotFound): deployments.apps "ts-order-service" not found')
    monkeypatch.setenv("RCA_EXECUTE", "1")
    monkeypatch.setenv("RCA_KUBE_CONTEXT", "kind-aiops")
    inc = run(incident(log_prediction(), metric_prediction()))
    assert inc.status == "escalated" and inc.note.startswith("롤아웃 미완료 — 실패 (") and "NotFound" in inc.note
    fake_rollout(monkeypatch, status_rc=1, stderr="Unable to connect to the server: dial tcp 127.0.0.1:6443: connect: connection refused")
    inc2 = run(incident(log_prediction(), metric_prediction()))
    assert inc2.status == "escalated" and inc2.note.startswith("롤아웃 미완료 — 확인 불가 (") and inc2.actions[0]["rollout"]["ok"] is None


def test_action_without_rollout_wait_verifies_at_once(monkeypatch, capsys):
    """rollout_wait 가 없는 조치는 지금처럼 실행 직후 검증 — rollout status 안 돌고 t0 = action_started_at = 파이프라인 시각, rollout null."""
    from rca.planner import ActionCandidate
    calls = fake_agents(monkeypatch)
    ran, done_at = fake_rollout(monkeypatch, delay=0.2)
    monkeypatch.setattr(ActionCandidate, "rollout_wait", property(lambda self: False))      # A3 를 '기다리지 않는 조치' 로
    monkeypatch.setenv("RCA_EXECUTE", "1")
    monkeypatch.setenv("RCA_KUBE_CONTEXT", "kind-aiops")
    inc = run(incident(log_prediction(), metric_prediction()))
    a = inc.actions[0]
    assert inc.status == "verifying" and a["executed"]["ok"] is True and a["rollout"] is None and done_at == []
    assert a["t0"] == a["started_at"] == "2026-11-09T05:22:00.000Z"
    assert not any("rollout status" in c for c in kubectl_commands(ran))
    sv = [x for ag, t, x in calls if (ag, t) == ("metric", "start_verification")][0]
    assert sv["t0"] == sv["action_started_at"] == a["t0"]
    assert "rollout status 대기" not in capsys.readouterr().out
    for aid, expect in (("A1", True), ("A3", True), ("A6", True), ("A7", True), ("A11", True), ("A12", False), ("A18", False)):
        from rca.planner import load_catalog
        assert bool(load_catalog()["actions"][aid].get("rollout_wait")) is expect, aid        # 카탈로그: 파드가 바뀌는 조치만

# ---- 파이프라인 escalated 는 policy escalated_close_s 뒤 closed_at (note 유지). L1 원인 불명 diagnosing 은 그대로 ----
def test_escalated_closes_after_timeout_keeping_note(monkeypatch, capsys):
    fake_agents(monkeypatch)
    real = pipeline.load_policy
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real(), "escalated_close_s": 0.1})
    ev17_only = [e for e in metric_prediction()["evidence"] if e["ev_code"] == "EV-17"]

    async def main():
        inc = await pipeline.run(incident(metric_prediction(evidence=ev17_only)), now=NOW)   # L2 원인 없음 → escalated
        assert inc.status == "escalated" and inc.is_open and inc.escalate_timer is not None
        l1 = incident(log_prediction())
        l1.level = 1
        await pipeline.run(l1, now=NOW)                                                     # L1 원인 불명 → diagnosing 대기
        await asyncio.sleep(0.3)
        return inc, l1

    inc, l1 = asyncio.run(main())
    assert inc.status == "escalated" and inc.closed_at is not None and inc.escalate_timer is None
    assert inc.note.startswith("원인 없음")                                                   # note 유지
    assert l1.status == "diagnosing" and l1.is_open and l1.escalate_timer is None
    assert "escalated 닫음" in capsys.readouterr().out


def test_rerun_cancels_escalated_close_timer(monkeypatch, capsys):
    """escalated 로 기다리는 동안 새 카드로 파이프라인이 다시 돌면 닫기 타이머는 취소된다."""
    fake_agents(monkeypatch)
    real = pipeline.load_policy
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real(), "escalated_close_s": 0.1})
    ev17_only = [e for e in metric_prediction()["evidence"] if e["ev_code"] == "EV-17"]

    async def main():
        inc = await pipeline.run(incident(metric_prediction(evidence=ev17_only)), now=NOW)
        timer = inc.escalate_timer
        inc.cards += [parse_card(log_prediction())[0], parse_card(metric_prediction(msg_id="met-2"))[0]]
        await settle(await pipeline.run(inc, now=NOW))                                     # 증거가 갖춰져 (A11 거절 뒤) verifying
        await asyncio.sleep(0.3)
        return inc, timer

    inc, timer = asyncio.run(main())
    assert timer.cancelled() and inc.escalate_timer is None
    assert inc.status == "verifying" and inc.is_open


def test_execute_failure_escalates(monkeypatch, capsys):
    calls = fake_agents(monkeypatch)
    ran = fake_deployment(monkeypatch)
    real_run = actuator.subprocess.run

    def run_(args, **kw):
        if "--dry-run=server" not in args and "set" in args:                         # 실제 적용만 실패
            ran.append(args)
            return actuator.subprocess.CompletedProcess(args, 1, "", 'Error from server (Forbidden): deployments.apps "ts-order-service" is forbidden')
        return real_run(args, **kw)

    monkeypatch.setattr(actuator.subprocess, "run", run_)
    monkeypatch.setenv("RCA_EXECUTE", "1")
    monkeypatch.setenv("RCA_KUBE_CONTEXT", "kind-aiops")
    inc = run(incident(log_prediction(), metric_prediction()))
    a = inc.actions[0]
    assert inc.status == "escalated" and inc.note.startswith("실행 실패: ") and "Forbidden" in inc.note
    assert a["executed"]["ok"] is False and a["verification"] is None
    assert not any((ag, t) == ("metric", "start_verification") for ag, t, _ in calls)   # 실패하면 검증 요청 안 보냄


# ---- 게이트 2·A3 입력: Deployment snapshot (kubectl get -o json 한 바퀴에 한 번). 못 읽으면 policy 가정값 ----
def test_replicas_and_cpu_limit_from_deployment_without_assumption(monkeypatch, capsys):
    fake_agents(monkeypatch)
    ran = fake_deployment(monkeypatch, replicas=2, cpu="2", memory="2Gi")
    inc = run(incident(log_prediction(), metric_prediction()))
    a = inc.actions[0]
    assert a["state"] == "replicas 2 (deployment), cpu_cores 0.7 / (replicas 2 × limit 2.0 (deployment))"
    reasons = {d["action_id"]: d["checks"][1]["reason"] for d in inc.gate_decisions}       # (가정값) 없음. min_replicas 1 (policy.yaml)
    assert reasons == {"A11": "대체 규칙 만족: replicas 2 ≥ 1, cpu_ratio 0.17 < 0.6",
                       "A3": "대체 규칙 만족: replicas 2 ≥ 1, cpu_ratio 조건 제외 (A3 impact_check)"}   # (11/30) A3 는 replicas 만
    assert a["target"]["current"] == 2 and a["target"]["current_memory"] == "2Gi" and a["target"]["value"] == "3072Mi"
    gets = [x for x in ran if x[1] == "get"]
    assert len(gets) == 1 and gets[0][:5] == ["kubectl", "get", "deployment/ts-order-service", "-o", "json"]   # 바퀴당 한 번
    assert ran[0] is gets[0]                                                       # 바퀴 첫머리, dry-run 전에
    assert len(ran) == 3                                                           # get + A11 dry-run + A3 dry-run


def test_build_state_values_from_deployment():
    pol = {"impact_check": {"min_replicas": 2, "max_cpu_ratio": 0.6, "cpu_limit_cores": 2.0, "assume_replicas": 2}}
    es = EvidenceSet(series={"cpu_cores": [0.61, 0.63, None, 0.70]})
    st = pipeline.build_state(es, pol, None)                                       # snapshot 없음 → 가정값
    assert st.replicas == 2 and st.assumed == ["replicas", "cpu_limit_cores"]


def test_build_state_prefers_metric_replicas_then_deployment(monkeypatch):
    pol = {"impact_check": {"min_replicas": 2, "max_cpu_ratio": 0.6, "cpu_limit_cores": 2.0, "assume_replicas": 2}}
    snap = {"replicas": 3, "cpu_limit_cores": 0.5, "memory_limit": "2Gi"}
    st = pipeline.build_state(EvidenceSet(series={"cpu_cores": [0.70]}), pol, snap)
    assert st.replicas == 3 and st.cpu_ratio == pytest.approx(0.70 / (3 * 0.5)) and st.assumed == []
    assert st.source == "replicas 3 (deployment), cpu_cores 0.7 / (replicas 3 × limit 0.5 (deployment))"
    st = pipeline.build_state(EvidenceSet(series={"cpu_cores": [0.70], "replicas": 4}), pol, snap)
    assert st.replicas == 4 and st.cpu_ratio == pytest.approx(0.70 / (4 * 0.5))
    assert st.source == "cpu_cores 0.7 / (replicas 4 × limit 0.5 (deployment))"      # Metric 값이 먼저 — replicas 출처 표시 없음


def test_no_cluster_falls_back_to_assumed_values(monkeypatch, capsys):
    from tests.test_actuator import fake_kubectl
    fake_agents(monkeypatch)
    fake_kubectl(monkeypatch, 1, stderr="The connection to the server localhost:8080 was refused")
    inc = run(incident(log_prediction(), metric_prediction()))
    a = inc.actions[0]
    assert a["state"] == "replicas 가정 2, cpu_cores 0.7 / (replicas 2 × limit 2.0 (가정))"
    assert all("(가정값)" in d["checks"][1]["reason"] for d in inc.gate_decisions)
    assert a["target"]["current"] == 2 and a["target"]["assumed"] == ["memory_limit"]


def test_snapshot_partial_values_fall_back_per_field(monkeypatch, capsys):
    """limit 이 안 걸린 Deployment: replicas 는 snapshot, CPU limit 은 가정값, A3 메모리는 default_value + 가정값 표시."""
    fake_agents(monkeypatch)
    fake_deployment(monkeypatch, replicas=3, cpu=None, memory=None)
    inc = run(incident(log_prediction(), metric_prediction()))
    a = inc.actions[0]
    assert a["state"] == "replicas 3 (deployment), cpu_cores 0.7 / (replicas 3 × limit 2.0 (가정))"
    assert "(가정값)" in next(d for d in inc.gate_decisions if d["action_id"] == "A11")["checks"][1]["reason"]
    assert "(가정값)" not in next(d for d in inc.gate_decisions if d["action_id"] == "A3")["checks"][1]["reason"]   # A3 는 cpu limit 가정값을 안 쓴다
    assert a["target"]["current"] == 3 and a["target"]["current_memory"] is None and a["target"]["assumed"] == ["memory_limit"]


def test_a1_rollback_uses_deployment_replicas(monkeypatch):
    from rca.planner import ActionCandidate, load_catalog
    snap = {"replicas": 3, "cpu_limit_cores": 2.0, "memory_limit": "2Gi"}
    pol = load_policy()
    st = pipeline.build_state(EvidenceSet(series={"cpu_cores": [0.70]}), pol, snap)
    c = ActionCandidate("A1", 1.0, load_catalog()["actions"]["A1"])
    inc = incident(metric_prediction())
    target = pipeline._target(inc, c, st, pol, snap)
    assert target["current"] == 3
    assert actuator.fill(c.execute, target) == "kubectl scale deployment/ts-order-service --replicas=5"
    assert actuator.rollback_command(c, target) == "kubectl scale deployment/ts-order-service --replicas=3"


# ---- 승인 모드 recommend(기본): require_approval 은 추천만 기록, auto 후보 즉시 실행. auto 가 없을 때만 대기 ----
def test_recommend_mode_records_recommendation_and_runs_auto_candidate_at_once(monkeypatch, capsys):
    """기본(recommend): A11 require_approval → pending_approval kind recommendation 으로만 남기고 다음 후보 A3(auto) 를 바로 실행.
    승인 대기·타이머·approvals.jsonl 없음. 추천은 verifying 뒤에도 그대로 보인다."""
    calls = fake_agents(monkeypatch)
    inc = run(incident(log_prediction(), metric_prediction()), decision=None)
    assert inc.status == "verifying" and inc.actions[0]["action_id"] == "A3" and inc.note is None
    assert [d["action_id"] + ":" + d["result"] for d in inc.gate_decisions] == ["A11:require_approval", "A3:auto"]
    assert inc.pending_approval == {"kind": "recommendation", "action_id": "A11", "gate": 5,
                                    "reason": inc.gate_decisions[0]["reason"], "requested_at": "2026-11-09T05:22:00.000Z",
                                    "cards_since": 0, "last_card_at": None}
    assert inc.approval_timer is None and inc.approval_ctx is None
    assert [args["action_id"] for ag, t, args in calls if (ag, t) == ("metric", "start_verification")] == ["A3"]
    assert approvals() == []
    out = capsys.readouterr().out
    assert "추천만 기록: A11 @5 policy" in out and "awaiting_approval" not in out


def test_recommend_mode_waits_when_no_auto_candidate(monkeypatch, capsys):
    """recommend 라도 auto 후보가 하나도 없으면(A3 가 max 한도라 block) 첫 require_approval 후보로 승인 대기 — kind waiting + 타이머."""
    fake_agents(monkeypatch)
    fake_deployment(monkeypatch, memory="4Gi")
    inc = run(incident(log_prediction(), metric_prediction()), decision=None)
    assert inc.status == "awaiting_approval" and inc.actions == []
    assert [d["action_id"] + ":" + d["result"] for d in inc.gate_decisions] == ["A11:require_approval", "A3:block"]
    p = inc.pending_approval
    assert p["kind"] == "waiting" and p["action_id"] == "A11" and p["expires_at"] == "2026-11-09T05:32:00.000Z"
    assert inc.approval_ctx is not None and [l["event"] for l in approvals()] == ["requested"]
    out = capsys.readouterr().out
    assert "추천만 기록: A11" in out and "awaiting_approval: A11" in out


def test_approval_mode_comes_from_policy_file_and_env_wins(monkeypatch, capsys):
    """policy.yaml approval.mode 가 wait 면 대기. 환경변수 RCA_APPROVAL_MODE 가 있으면 그것이 우선."""
    fake_agents(monkeypatch)
    real = pipeline.load_policy
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real(), "approval": {"mode": "wait", "wait_s": 600}})
    inc = run(incident(log_prediction(), metric_prediction()), decision=None)
    assert inc.status == "awaiting_approval" and inc.pending_approval["kind"] == "waiting"
    monkeypatch.setenv("RCA_APPROVAL_MODE", "recommend")
    inc = run(incident(log_prediction(), metric_prediction()), decision=None)
    assert inc.status == "verifying" and inc.pending_approval["kind"] == "recommendation"


def test_approval_settings_validates_mode_and_reads_legacy_key(monkeypatch):
    assert pipeline.approval_settings({"approval": {"mode": "wait", "wait_s": 5}}) == ("wait", 5.0)
    assert pipeline.approval_settings({"approval_wait_s": 42}) == ("recommend", 42.0)           # 옛 키
    assert pipeline.approval_settings({"approval": {"mode": "wait"}, "approval_wait_s": 42}) == ("wait", 42.0)
    monkeypatch.setenv("RCA_APPROVAL_MODE", "wait")
    assert pipeline.approval_settings({"approval": {"mode": "recommend", "wait_s": 1}})[0] == "wait"
    monkeypatch.setenv("RCA_APPROVAL_MODE", "maybe")
    with pytest.raises(ValueError, match="approval mode"):
        pipeline.approval_settings({"approval": {"mode": "recommend", "wait_s": 1}})
    monkeypatch.delenv("RCA_APPROVAL_MODE")
    with pytest.raises(ValueError, match="wait_s"):
        pipeline.approval_settings({"approval": {"mode": "recommend"}})


def test_unknown_approval_mode_fails_the_run(monkeypatch, capsys):
    """모르는 모드는 추측하지 않고 ValueError — server 는 이것을 escalated "파이프라인 실패" 로 남긴다."""
    fake_agents(monkeypatch)
    monkeypatch.setenv("RCA_APPROVAL_MODE", "maybe")
    with pytest.raises(ValueError, match="approval mode"):
        asyncio.run(pipeline.run(incident(log_prediction(), metric_prediction()), now=NOW))


# ---- 승인 대기(wait 모드): 첫 require_approval 에서 멈춤 → approve 실행 / reject·timeout 다음 후보 ----
def approvals(data_dir=None):
    import json
    from rca import gate
    p = (data_dir or gate.DATA_DIR) / "approvals.jsonl"
    return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


def test_first_require_approval_waits_instead_of_skipping(wait_mode, monkeypatch, capsys):
    """A11(require_approval) 이 첫 후보 → 건너뛰지 않고 awaiting_approval. 조치는 아직 없고 pending_approval 에 무엇을 기다리는지."""
    calls = fake_agents(monkeypatch)
    inc = run(incident(log_prediction(), metric_prediction()), decision=None)
    assert inc.status == "awaiting_approval" and inc.actions == [] and inc.note is None
    assert [d["action_id"] + ":" + d["result"] for d in inc.gate_decisions] == ["A11:require_approval"]   # A3 는 아직 안 봄
    p = inc.pending_approval
    assert set(p) == {"kind", "action_id", "gate", "reason", "requested_at", "expires_at", "cards_since", "last_card_at"}
    assert p["kind"] == "waiting" and p["cards_since"] == 0 and p["last_card_at"] is None
    assert p["action_id"] == "A11" and p["gate"] == 5 and "schema_changed" in p["reason"]
    assert p["requested_at"] == "2026-11-09T05:22:00.000Z" and p["expires_at"] == "2026-11-09T05:32:00.000Z"   # approval_wait_s 600
    assert not any((ag, t) == ("metric", "start_verification") for ag, t, _ in calls)
    assert inc.approval_ctx is not None
    lines = approvals()
    assert len(lines) == 1 and lines[0]["event"] == "requested" and lines[0]["action_id"] == "A11"
    assert lines[0]["gate"] == 5 and lines[0]["expires_at"] == p["expires_at"] and lines[0]["approver"] is None
    assert "awaiting_approval: A11" in capsys.readouterr().out


def test_approve_runs_approved_candidate_through_execute_path(wait_mode, monkeypatch, capsys):
    """approve → A11 을 기존 실행 경로로 (RCA_EXECUTE=1 + Deployment 읽힘 + dry-run ok → 실제 rollout undo) → verifying."""
    calls = fake_agents(monkeypatch)
    ran = fake_deployment(monkeypatch)
    monkeypatch.setenv("RCA_EXECUTE", "1")
    monkeypatch.setenv("RCA_KUBE_CONTEXT", "kind-aiops")
    inc = run(incident(log_prediction(), metric_prediction()), decision=None)
    assert inc.status == "awaiting_approval"
    asyncio.run(pipeline.decide(inc, "approve", approver="minhyuk", note="배포 직후라 롤백 OK", now=NOW))
    assert inc.status == "verifying" and inc.pending_approval is None and inc.approval_ctx is None and inc.approval_timer is None
    a = inc.actions[0]
    assert a["action_id"] == "A11" and a["gate"] == "require_approval"
    assert a["t0"] >= a["started_at"] > "2026-11-09T05:22:00.000Z"                 # A11 은 rollout_wait — 실제 시각으로 (실행 직전 < 완료)
    assert a["executed"]["ok"] is True and a["rollout"]["ok"] is True
    assert a["executed"]["command"] == "kubectl rollout undo deployment/ts-order-service -n default --context kind-aiops"
    assert a["rollback_command"] is None                                             # A11 은 rollback_cmd 없음
    undo_dry = "kubectl rollout undo deployment/ts-order-service --dry-run=server -n default --context kind-aiops"
    status = "kubectl rollout status deployment/ts-order-service --timeout=600s -n default --context kind-aiops"
    assert kubectl_commands(ran) == [undo_dry, undo_dry, a["executed"]["command"], status]   # 대기 때 dry-run · 승인 뒤 다시 dry-run · 실행 · 롤아웃 대기. A3 dry-run 은 안 돌았다
    assert len([x for x in ran if x[1] == "get"]) == 2                               # Deployment snapshot 도 승인 뒤 한 번 더
    d = inc.gate_decisions[0]
    assert d["action_id"] == "A11" and d["approved_by"] == "minhyuk" and d["approved_at"] == "2026-11-09T05:22:00.000Z"
    assert d["rechecked_at"] and d["recheck_dry_run"]["ok"] is True and d["recheck_dry_run"]["command"] == undo_dry
    assert a["dry_run"] is d["recheck_dry_run"]                                      # 실행에 쓴 dry-run = 승인 뒤 것
    sv = [args for ag, t, args in calls if (ag, t) == ("metric", "start_verification")]
    assert len(sv) == 1 and sv[0]["action_id"] == "A11" and sv[0]["parameters"] == {}
    assert [(l["event"], l["approver"], l["note"]) for l in approvals()] == [("requested", None, None),
                                                                            ("approve", "minhyuk", "배포 직후라 롤백 OK")]
    assert "A11 승인 (approver=minhyuk)" in capsys.readouterr().out


def test_approve_still_refuses_execute_with_assumed_values(wait_mode, monkeypatch, capsys):
    """승인해도 가정값 금지·RCA_EXECUTE 규칙은 그대로: Deployment 에 replicas 가 없으면(가정값) dry-run ok 여도 실행 안 함."""
    fake_agents(monkeypatch)
    fake_deployment(monkeypatch, replicas=None)
    monkeypatch.setenv("RCA_EXECUTE", "1")
    monkeypatch.setenv("RCA_KUBE_CONTEXT", "kind-aiops")
    inc = run(incident(log_prediction(), metric_prediction()), decision="approve")
    a = inc.actions[0]
    assert inc.status == "verifying" and a["action_id"] == "A11" and a["dry_run"]["ok"] is True
    assert a["executed"] == {"ok": None, "reason": "가정값 있음 — 실행 안 함: replicas"}


def _recheck_flow(monkeypatch, fail_undo=True, env="1"):
    """대기 때는 가짜 kubectl 이 다 성공, 승인 시점부터 `rollout undo` dry-run 만 실패(Forbidden)로 바꾼다."""
    import subprocess
    calls = fake_agents(monkeypatch)
    ran = fake_deployment(monkeypatch)
    monkeypatch.setenv("RCA_APPROVAL_MODE", "wait")
    if env:
        monkeypatch.setenv("RCA_EXECUTE", "1")
        monkeypatch.setenv("RCA_KUBE_CONTEXT", "kind-aiops")
    inc = run(incident(log_prediction(), metric_prediction()), decision=None)
    before = len(ran)
    real_run = actuator.subprocess.run

    def run_(args, **kw):
        if fail_undo and "undo" in args:
            ran.append(args)
            return subprocess.CompletedProcess(args, 1, "", 'Error from server (Forbidden): deployments.apps "ts-order-service" is forbidden')
        return real_run(args, **kw)

    monkeypatch.setattr(actuator.subprocess, "run", run_)
    asyncio.run(pipeline.decide(inc, "approve", approver="minhyuk", now=NOW))
    return inc, calls, ran[before:]


def test_approve_recheck_failure_skips_execute_and_moves_to_next_candidate(monkeypatch, capsys):
    """승인 시점의 dry-run 이 실패하면 A11 을 실행하지 않고 reject 와 같은 경로 → A3 auto. gate_decisions 항목에 재확인 결과."""
    inc, calls, after = _recheck_flow(monkeypatch)
    assert inc.status == "verifying" and inc.actions[0]["action_id"] == "A3"
    assert inc.note.startswith("승인 뒤 dry-run 실패 (A11: ") and "Forbidden" in inc.note
    assert not any("undo" in a and "--dry-run=server" not in a for a in after)          # rollout undo 실제 실행 없음
    assert [" ".join(a[:3]) for a in after if a[1] != "get"][:1] == ["kubectl rollout undo"]   # 승인 뒤 첫 kubectl = A11 재확인 dry-run
    assert len([a for a in after if a[1] == "get"]) == 1                                  # snapshot 도 다시
    d = inc.gate_decisions[0]
    assert d["action_id"] == "A11" and d["approved_by"] == "minhyuk" and d["rechecked_at"]
    assert d["recheck_dry_run"]["ok"] is False and "Forbidden" in d["recheck_dry_run"]["reason"]
    assert [x["action_id"] + ":" + x["result"] for x in inc.gate_decisions] == ["A11:require_approval", "A3:auto"]
    assert [args["action_id"] for ag, t, args in calls if (ag, t) == ("metric", "start_verification")] == ["A3"]
    assert inc.actions[0]["executed"]["ok"] is True                                       # 다음 후보 A3 는 정상 실행
    assert [l["event"] for l in approvals()] == ["requested", "approve"]
    assert "승인 (approver=minhyuk) 했지만 승인 뒤 dry-run 실패" in capsys.readouterr().out


def test_approve_recheck_failure_with_no_candidate_left_escalates(monkeypatch, capsys):
    """재확인 실패 뒤 남은 후보도 없으면(A3 가 max 한도라 block) escalated — note 에 재확인 실패 이유가 같이 남는다."""
    import subprocess
    fake_agents(monkeypatch)
    ran = fake_deployment(monkeypatch, memory="4Gi")                                      # A3 는 한도 상향 아님 → block
    inc = run(incident(log_prediction(), metric_prediction()), decision=None)
    real_run = actuator.subprocess.run
    monkeypatch.setattr(actuator.subprocess, "run", lambda args, **kw: subprocess.CompletedProcess(args, 1, "", "Error: forbidden")
                        if "undo" in args else real_run(args, **kw))
    asyncio.run(pipeline.decide(inc, "approve", approver="minhyuk", now=NOW))
    assert inc.status == "escalated" and inc.actions == []
    assert inc.note.startswith(pipeline.NO_CANDIDATE_LEFT) and "승인 뒤 dry-run 실패 (A11: " in inc.note


def test_approve_recheck_unconfirmed_in_dry_run_mode_passes_as_warning(wait_mode, monkeypatch, capsys):
    """RCA_EXECUTE 없음(dry-run 모드) + kubectl 없음 → 승인 뒤 dry-run ok None 은 대기 때 게이트 3 처럼 경고 통과 → A11 verifying(executed None).
    클러스터 없는 mock 통합에서도 --approve 로 A11 경로를 보기 위해."""
    calls = fake_agents(monkeypatch)
    inc = run(incident(log_prediction(), metric_prediction()), decision="approve")
    a = inc.actions[0]
    assert inc.status == "verifying" and a["action_id"] == "A11" and a["executed"] is None and inc.note is None
    assert a["dry_run"]["ok"] is None and inc.gate_decisions[0]["recheck_dry_run"]["ok"] is None
    assert inc.gate_decisions[0]["approved_by"] == "test" and inc.gate_decisions[0]["rechecked_at"]
    assert [args["action_id"] for ag, t, args in calls if (ag, t) == ("metric", "start_verification")] == ["A11"]
    assert "승인 뒤 dry-run 확인 못 함 — dry-run 모드라 경고로 통과" in capsys.readouterr().out


def test_approve_recheck_unconfirmed_with_execute_env_moves_to_next_candidate(wait_mode, monkeypatch, capsys):
    """RCA_EXECUTE=1 + kubectl 없음 → 승인 뒤 dry-run ok None 은 True 가 아니므로 실행하지 않고 다음 후보 (실제 적용 모드는 True 만 인정)."""
    fake_agents(monkeypatch)
    monkeypatch.setenv("RCA_EXECUTE", "1")
    monkeypatch.setenv("RCA_KUBE_CONTEXT", "kind-aiops")
    inc = run(incident(log_prediction(), metric_prediction()), decision="approve")
    assert inc.status == "verifying" and inc.actions[0]["action_id"] == "A3"
    assert inc.note.startswith("승인 뒤 dry-run 실패 (A11: kubectl 없음")
    assert inc.gate_decisions[0]["recheck_dry_run"]["ok"] is None


def test_approve_recheck_false_in_dry_run_mode_moves_to_next_candidate(monkeypatch, capsys):
    """dry-run 모드라도 ok False(진짜 실패)는 다음 후보."""
    inc, calls, after = _recheck_flow(monkeypatch, env="")
    assert inc.status == "verifying" and inc.actions[0]["action_id"] == "A3" and inc.actions[0]["executed"] is None
    assert inc.note.startswith("승인 뒤 dry-run 실패 (A11: ") and "Forbidden" in inc.note
    assert inc.gate_decisions[0]["recheck_dry_run"]["ok"] is False


def test_reject_moves_to_next_candidate(wait_mode, monkeypatch, capsys):
    calls = fake_agents(monkeypatch)
    inc = run(incident(log_prediction(), metric_prediction()), decision="reject")
    assert inc.status == "verifying" and inc.actions[0]["action_id"] == "A3" and inc.pending_approval is None
    assert [d["action_id"] + ":" + d["result"] for d in inc.gate_decisions] == ["A11:require_approval", "A3:auto"]
    assert "approved_by" not in inc.gate_decisions[0]
    assert [l["event"] for l in approvals()] == ["requested", "reject"] and approvals()[1]["approver"] == "test"
    assert [args["action_id"] for ag, t, args in calls if (ag, t) == ("metric", "start_verification")] == ["A3"]
    assert "A11 승인 거절 (approver=test) — 다음 후보부터" in capsys.readouterr().out


def test_approval_timeout_moves_to_next_candidate(wait_mode, monkeypatch, capsys):
    fake_agents(monkeypatch)
    real = pipeline.load_policy
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real(), "approval": {"mode": "wait", "wait_s": 0.1}})

    async def main():
        inc = await pipeline.run(incident(log_prediction(), metric_prediction()), now=NOW)
        assert inc.status == "awaiting_approval" and inc.approval_timer is not None
        await asyncio.sleep(0.6)                                        # 기한 0.1 + 여유 0.5
        return inc

    inc = asyncio.run(main())
    assert inc.status == "verifying" and inc.actions[0]["action_id"] == "A3"
    assert inc.pending_approval is None and inc.approval_timer is None and inc.pipeline_running is False
    assert [l["event"] for l in approvals()] == ["requested", "timeout"]
    assert "A11 승인 시간 초과 (0.1초) — 다음 후보부터" in capsys.readouterr().out


def test_approval_timeout_path_marks_pipeline_running_and_escalates_on_exception(wait_mode, monkeypatch, capsys):
    """타임아웃 경로도 server._run_decision 과 같게: 이어 도는 동안 pipeline_running, decide 가 죽으면 escalated "파이프라인 실패"."""
    fake_agents(monkeypatch)
    real = pipeline.load_policy
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real(), "approval": {"mode": "wait", "wait_s": 0.1}})
    seen = {}

    async def boom(inc, decision, **kw):
        seen["running"], seen["decision"] = inc.pipeline_running, decision
        raise RuntimeError("boom")

    monkeypatch.setattr(pipeline, "decide", boom)

    async def main():
        inc = await pipeline.run(incident(log_prediction(), metric_prediction()), now=NOW)
        assert inc.status == "awaiting_approval" and inc.pipeline_running is False
        from datetime import datetime, timezone
        inc.last_card_at = datetime.now(timezone.utc)      # 타이머 경로의 escalate 는 실제 시각 기준 — 마지막 카드(NOW, 과거)로 두면 바로 닫힌다
        await asyncio.sleep(0.6)                                        # 기한 0.1 + 여유 0.5
        return inc

    inc = asyncio.run(main())
    assert seen == {"running": True, "decision": "timeout"}
    assert inc.status == "escalated" and inc.note == "파이프라인 실패 (RuntimeError: boom)" and inc.is_open
    assert inc.pipeline_running is False and inc.approval_timer is None
    assert "escalated: 파이프라인 실패 (RuntimeError: boom)" in capsys.readouterr().out


def test_second_require_approval_waits_again(wait_mode, monkeypatch, capsys):
    """L3: A11 → A7 → A3. A11 거절 뒤 A7 도 require_approval(stateless 모름) → 다시 대기. 또 거절하면 A3 auto."""
    fake_agents(monkeypatch)
    inc = incident(log_prediction(), metric_prediction())
    inc.set_level(3)
    run(inc, decision=None)
    assert inc.status == "awaiting_approval" and inc.pending_approval["action_id"] == "A11"
    asyncio.run(pipeline.decide(inc, "reject", approver="test", now=NOW))
    assert inc.status == "awaiting_approval" and inc.pending_approval["action_id"] == "A7"
    assert "stateless" in inc.pending_approval["reason"]
    asyncio.run(pipeline.decide(inc, "reject", approver="test", now=NOW))
    assert inc.status == "verifying" and inc.actions[0]["action_id"] == "A3"
    assert [d["action_id"] + ":" + d["result"] for d in inc.gate_decisions] == ["A11:require_approval", "A7:require_approval", "A3:auto"]
    assert [(l["action_id"], l["event"]) for l in approvals()] == [("A11", "requested"), ("A11", "reject"),
                                                                  ("A7", "requested"), ("A7", "reject")]


def test_earlier_auto_candidate_runs_without_waiting(monkeypatch, capsys):
    """점수표에서 A3 가 A11 보다 앞서면 A3(auto) 를 바로 실행 — 뒤의 require_approval 은 보지도 않고 승인도 안 묻는다."""
    from rca import planner
    fake_agents(monkeypatch)
    planner.update("memory_leak", 2, "A11", reward=-1.0)          # 1.0 → 0.4 < A3 0.6
    inc = run(incident(log_prediction(), metric_prediction()), decision=None)
    assert inc.status == "verifying" and inc.actions[0]["action_id"] == "A3" and inc.pending_approval is None
    assert [d["action_id"] + ":" + d["result"] for d in inc.gate_decisions] == ["A3:auto"]
    assert approvals() == []


def test_decide_when_not_waiting_is_ignored(wait_mode, monkeypatch, capsys):
    fake_agents(monkeypatch)
    inc = run(incident(log_prediction(), metric_prediction()))               # reject → A3 verifying
    asyncio.run(pipeline.decide(inc, "approve", approver="late", now=NOW))
    assert inc.status == "verifying" and inc.actions[0]["action_id"] == "A3"
    assert [l["event"] for l in approvals()] == ["requested", "reject"]      # 늦은 approve 는 기록도 안 함
    assert "승인 대기 중이 아님" in capsys.readouterr().out
    with pytest.raises(ValueError):
        asyncio.run(pipeline.decide(inc, "maybe"))


# ---- (11/26) escalated 닫기는 "마지막 카드" 기준 · diagnosing 은 diagnosing_close_s 뒤 expired ----
def test_escalate_close_deadline_counts_from_last_card(monkeypatch, capsys):
    """마지막 카드가 이미 close_s 의 대부분 전이면 그만큼 뺀 뒤에 닫힌다 — 재진단으로 다시 escalated 가 돼도 닫힘이 미뤄지지 않는다."""
    from datetime import timedelta
    fake_agents(monkeypatch)
    real = pipeline.load_policy
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real(), "escalated_close_s": 0.5})
    ev17_only = [e for e in metric_prediction()["evidence"] if e["ev_code"] == "EV-17"]

    async def main():
        inc = incident(metric_prediction(evidence=ev17_only))
        inc.last_card_at = NOW - timedelta(seconds=0.4)                # 마지막 카드는 0.4초 전 → 0.1초 남음
        await pipeline.run(inc, now=NOW)
        assert inc.status == "escalated" and inc.is_open
        await asyncio.sleep(0.6)                                        # 남은 기한 0.1 + 여유 0.5
        return inc

    inc = asyncio.run(main())
    assert inc.status == "escalated" and inc.closed_at is not None
    assert "escalated 닫음 (마지막 카드 뒤 0.5초 경과" in capsys.readouterr().out


def test_touch_escalated_rearms_close_timer(monkeypatch, capsys):
    """escalated 에 카드가 붙으면(server 가 touch_escalated) 닫기까지 다시 close_s — 그 전엔 안 닫힌다."""
    fake_agents(monkeypatch)
    real = pipeline.load_policy
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real(), "escalated_close_s": 2.0})   # 모든 기한과 sleep 사이 0.5초 이상
    ev17_only = [e for e in metric_prediction()["evidence"] if e["ev_code"] == "EV-17"]

    async def main():
        inc = await pipeline.run(incident(metric_prediction(evidence=ev17_only)), now=NOW)
        first_timer = inc.escalate_timer
        await asyncio.sleep(1.0)
        pipeline.touch_escalated(inc)                                   # 1.0초: 카드 붙음 (기한 2.0 까지 1.0 남음) → 지금부터 2.0초(기한 3.0)
        assert inc.escalate_timer is not first_timer
        await asyncio.sleep(1.5)                                        # 2.5초: 원래 기한(2.0)은 0.5 전에 지났지만 새 기한(3.0)까지 0.5 남아 아직 열려 있어야 한다
        still_open = inc.is_open
        await asyncio.sleep(1.0)                                        # 3.5초: 새 기한 + 0.5 → 닫힘
        return inc, still_open, first_timer

    inc, still_open, first_timer = asyncio.run(main())
    assert still_open is True and inc.closed_at is not None and inc.status == "escalated" and first_timer.cancelled()
    inc.status = "resolved"
    pipeline.touch_escalated(inc)                                       # escalated 가 아니면 아무것도 안 한다
    assert inc.escalate_timer is None


def test_diagnosing_expires_after_diagnosing_close_s(monkeypatch, capsys):
    """L1 원인 불명 diagnosing 은 열린 뒤 diagnosing_close_s 안에 조치 단계로 못 가면 expired 로 닫힌다 (store_evaluation 없음)."""
    calls = fake_agents(monkeypatch)
    real = pipeline.load_policy
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real(), "diagnosing_close_s": 0.1})

    async def main():
        inc = incident(log_prediction())
        inc.level = 1
        await pipeline.run(inc, now=NOW)
        assert inc.status == "diagnosing" and inc.diagnosing_timer is not None and inc.escalate_timer is None
        timer = inc.diagnosing_timer
        await pipeline.run(inc, now=NOW)                                # 재진단으로 또 diagnosing — 타이머는 그대로 (만료를 미루지 않는다)
        assert inc.diagnosing_timer is timer
        await asyncio.sleep(0.6)                                        # 기한 0.1 + 여유 0.5
        return inc

    inc = asyncio.run(main())
    assert inc.status == "expired" and inc.closed_at is not None and inc.cause is None
    assert inc.note == "예측 뒤 추가 증거 없음 (0.1초)" and inc.diagnosing_timer is None
    assert not any((ag, t) == ("knowledge", "store_evaluation") for ag, t, _ in calls)
    assert f"{inc.incident_id} expired: 예측 뒤 추가 증거 없음 (0.1초)" in capsys.readouterr().out


def test_diagnosing_timer_does_nothing_once_incident_moved_on(monkeypatch, capsys):
    """만료 시점에 이미 조치 단계(verifying)면 그대로 둔다. 파이프라인이 도는 중이면 끝나길 기다렸다가 본다."""
    fake_agents(monkeypatch)
    real = pipeline.load_policy
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real(), "diagnosing_close_s": 0.1})

    async def main():
        inc = incident(log_prediction())
        inc.level = 1
        await pipeline.run(inc, now=NOW)                                # diagnosing + 타이머
        inc.cards.append(parse_card(metric_prediction())[0])
        inc.level = 2
        inc.pipeline_running = True                                     # server 가 돌리는 중인 것처럼
        await asyncio.sleep(0.6)                                        # 기한(0.1)은 0.5 전에 지났지만 pipeline_running 이라 기다린다
        assert inc.is_open and inc.status == "diagnosing"
        await settle(await pipeline.run(inc, now=NOW))                  # memory_leak → A3 verifying
        inc.pipeline_running = False
        await asyncio.sleep(0.7)                                        # 타이머 폴링 간격 0.2 + 여유 0.5
        return inc

    inc = asyncio.run(main())
    assert inc.status == "verifying" and inc.is_open and inc.diagnosing_timer is None
    assert "expired" not in capsys.readouterr().out


def test_run_cancels_pending_rediagnose_timer_and_records_last_run_at(monkeypatch, capsys):
    fake_agents(monkeypatch)
    inc = incident(log_prediction())
    inc.level = 1

    async def main():
        inc.rediagnose_timer = asyncio.get_running_loop().create_task(asyncio.sleep(10))
        timer = inc.rediagnose_timer
        await pipeline.run(inc, now=NOW)
        await asyncio.sleep(0)
        return timer

    timer = asyncio.run(main())
    assert timer.cancelled() and inc.rediagnose_timer is None and inc.last_run_at == NOW


# ---- (11/29) 원인은 나왔는데 후보가 전부 "구현 없음"으로 제외 — 단계와 상관없이 escalated (L1 에서 30분 기다리지 않는다) ----
def quiet_agents(monkeypatch):
    """모든 도구가 증거 없는 정상 응답 — silent 감점도, 추가 증거도 없다."""
    async def acall(agent, tool, timeout_s=5, **args):
        if (agent, tool) == ("metric", "start_verification"):
            return {"accepted": True, "max_wait_s": 120}
        return {"type": "none", "source": agent, "evidence": [], "context": {}}

    monkeypatch.setattr(clients, "acall", acall)


def segment_incident(level, svc, callee, timeout_log):
    """Metric EV-01 (+ Log EV-10) + Trace EV-12 두 장(gateway→callee, basic→callee) → RCA 가 EV-13 합성. svc 는 장애가 열린 서비스."""
    ev01 = [{"id": "met-ev-r1", "ev_code": "EV-01", "detail": "p99 1.9s (평소 0.3s)", "data": {"metric": "p99_ms", "value": 1900, "baseline": 300}}]
    cards = [metric_prediction(msg_id="met-r", service=svc, evidence=ev01)]
    if timeout_log:
        ev10 = [{"id": "log-ev-r1", "ev_code": "EV-10", "detail": "Read timed out 5분 40회", "data": {"template_id": "T0057", "count": 40, "baseline": 1}}]
        cards.append(log_detection(msg_id="log-r", service=svc, evidence=ev10))
    for n, caller in enumerate(("ts-gateway-service", "ts-basic-service"), 1):
        ev = {"id": f"tr-ev-r{n}", "ev_code": "EV-12", "detail": f"{caller} -> {callee} p95 latency 증가",
              "data": {"caller": caller, "callee": callee, "p95_ms": 620}}
        cards.append(trace_detection(msg_id=f"tr-r{n}", service=svc, evidence=[ev]))
    inc = incident(*cards)
    inc.service = svc
    inc.level = level
    return inc


def route_incident(level):
    """11/26 route 모양(#46 뒤, EV-10 없음): ts-route-service 자기 구간 EV-12 두 장 + EV-01 → EV-13 → network_delay 0.8."""
    return segment_incident(level, "ts-route-service", "ts-route-service", timeout_log=False)


def downstream_incident(level):
    """ts-travel-service 장애에서 본 하위 구간(→ ts-route-service) 지연 + 타임아웃 로그 → downstream_dependency 0.8."""
    return segment_incident(level, "ts-travel-service", "ts-route-service", timeout_log=True)


@pytest.mark.parametrize("level", [1, 2])
def test_all_candidates_unimplemented_escalates_even_at_level_1(monkeypatch, capsys, level):
    quiet_agents(monkeypatch)
    inc = run(downstream_incident(level))
    assert inc.cause == "downstream_dependency" and inc.confidence == 0.8 and inc.cause_reason is None
    assert inc.status == "escalated" and inc.is_open and inc.actions == [] and inc.gate_decisions == []
    assert inc.note == "원인 downstream_dependency — 자동 조치 없음(미구현 A15, A17, A16), 사람 확인 필요"
    assert [a["action_id"] for a in inc.action_plan] == ["A15", "A17", "A16"]
    assert all(a["excluded"] and a["kind"] == "unimplemented" for a in inc.action_plan)
    assert inc.diagnosing_timer is None                     # "조치 가능 단계 대기" 로 가지 않았다
    out = capsys.readouterr().out
    assert "EV-13 생성: ts-route-service 로 향하는 2개 호출자" in out and "escalated: 원인 downstream_dependency" in out
    assert "조치 가능 단계 대기" not in out


@pytest.mark.parametrize("level", [1, 2])
def test_route_self_segment_delay_is_network_delay_and_goes_to_human(monkeypatch, capsys, level):
    """(11/29) route 에 건 네트워크 지연: 자기 구간 EV-12 → network_delay 0.8. 조치가 정의돼 있지 않아 L1 이라도 바로 사람에게."""
    quiet_agents(monkeypatch)
    inc = run(route_incident(level))
    assert inc.cause == "network_delay" and inc.confidence == 0.8 and inc.cause_reason is None
    assert inc.status == "escalated" and inc.is_open and inc.actions == [] and inc.gate_decisions == [] and inc.action_plan == []
    assert inc.note == "원인 network_delay — 자동 조치 없음(정의된 조치 없음), 사람 확인 필요"
    assert inc.diagnosing_timer is None
    assert {r["cause"]: r["reason"] for r in inc.refuted_causes}["downstream_dependency"] == "EV-12 가 전부 자기 구간 (callee=ts-route-service)"
    out = capsys.readouterr().out
    assert "escalated: 원인 network_delay" in out and "조치 가능 단계 대기" not in out


def test_level_excluded_candidate_keeps_waiting_at_level_1(monkeypatch, capsys):
    """단계 때문에 제외된 후보가 하나라도 있으면 기존 동작 — L1 은 '조치 가능 단계 대기' diagnosing, L2+ 는 '단계 N … 후보 없음' escalated."""
    from rca.planner import EXCLUDED_LEVEL, EXCLUDED_UNIMPLEMENTED, Plan
    fake_agents(monkeypatch)
    monkeypatch.setattr(pipeline.planner, "plan", lambda cause, level: Plan(cause, level, excluded=[
        {"action_id": "A11", "reason": f"levels [2, 3, 4]에 {level} 없음", "kind": EXCLUDED_LEVEL},
        {"action_id": "A99", "reason": "implemented_first에 없음 (1차 구현 밖)", "kind": EXCLUDED_UNIMPLEMENTED}]))
    inc = incident(log_prediction(), metric_prediction())
    inc.level = 1
    run(inc)
    assert inc.status == "diagnosing" and inc.cause == "memory_leak" and inc.note.startswith("조치 가능 단계 대기")
    inc2 = run(incident(log_prediction(), metric_prediction()))
    assert inc2.status == "escalated" and inc2.note == "단계 2에서 낼 수 있는 조치 후보 없음"


# ---- (11/30 #51 2번 · 12/01 #61 · #62 리뷰) escalated 닫기 전 확인: 최근 구간이 아직 이상이면 닫지 않는다 · 정상·확인 불가·최대 시간 초과면 닫는다 ----
# Metric 쪽은 burn rate 가 아니라 get_series 최근 구간의 **중앙값**(점 min_points 이상) vs get_baseline 의 평소 **p50**
# (1h 소진율은 누적이라 회복 뒤에도 최대 1시간 높게 남는다 — 12/01. 마지막 한 점·p95 는 흔들리고 앞 장애가 섞인 baseline 의 p95 는 올라가 있다 — #62 리뷰)
def pts(value, n=12, **at):
    """값 value 가 n 개인 점 목록. at={번호: 값} 으로 특정 점을 바꾼다 (None 도 됨). 기본 12 = policy min_points."""
    out = [value] * n
    for i, v in at.items():
        out[int(i)] = v
    return out


NORMAL_SERIES = {"p99_ms": pts(90.0, n=14, **{"3": None, "11": 95.0}), "error_rate": pts(0.0, n=14, **{"5": 0.001, "7": None})}   # 중앙값 90 (점 13개) · 0 (점 13개)
NORMAL_BASELINE = {"p99_ms": {"p50": 80.0, "p95": 120.0}, "error_rate": {"p50": 0.0, "p95": 0.002}}                # 기준 = max(p50×2, p50+min_abs) → 180 · 0.01


def recheck_agents(monkeypatch, series=None, baseline=None, burn=None, trace=(), down=(), no_baseline=False):
    """metric.get_series → context 에 series(지표별 값 목록, 기본 NORMAL_SERIES) · metric.get_baseline → context.metrics 의 p50·p95(기본 NORMAL_BASELINE —
    값이 숫자면 p50 만, dict 면 {p50, p95}; no_baseline 이면 None) · metric.get_burn_rate → burn(기본 mock 값 1.4 — 닫기 전 확인은 이제 안 부른다) ·
    trace.get_evidence → trace 코드들. down 은 None."""
    calls = []
    series = NORMAL_SERIES if series is None else series
    baseline = NORMAL_BASELINE if baseline is None else baseline

    def row(m, v):
        p = v if isinstance(v, dict) else {"p50": v, "p95": None}
        return {"metric": m, "p50": p.get("p50"), "p95": p.get("p95")}

    async def acall(agent, tool, timeout_s=5, **args):
        calls.append((agent, tool, args))
        if agent in down:
            return None
        if (agent, tool) == ("metric", "get_burn_rate"):
            return {"type": "none", "source": "metric", "availability": burn or {"1h": 1.4, "6h": 0.6, "3d": 0.3}}
        if (agent, tool) == ("metric", "get_series"):
            return {"type": "none", "source": "metric", "context": {"step_s": args.get("step_s"), "start": args.get("from"), "missing": [],
                                                                    **{m: series.get(m, []) for m in args["metrics"]}}}
        if (agent, tool) == ("metric", "get_baseline"):
            if no_baseline:
                return None
            return {"type": "none", "source": "metric", "context": {"baseline_window": {"from": "x", "to": "y"}, "precursors": [],
                                                                    "metrics": [row(m, v) for m, v in baseline.items()]}}
        if (agent, tool) == ("trace", "get_evidence"):
            return {"type": "none", "source": "trace", "evidence": [
                {"id": f"tr-ev-{n}", "ev_code": code, "detail": code, "data": {"caller": "ts-gateway-service", "callee": "ts-order-service"}}
                for n, code in enumerate(trace)]}
        if (agent, tool) == ("metric", "start_verification"):
            return {"accepted": True, "max_wait_s": 120}
        return {"type": "none", "source": agent, "evidence": [], "context": {}}

    monkeypatch.setattr(clients, "acall", acall)
    return calls


def escalated_now(monkeypatch, close_s=0.1, **pol):
    """L2 원인 없음 escalated 를 '지금' 연 것처럼 (opened_at·last_card_at = 지금 — 최대 시간 상한에 안 걸리게). 타이머는 close_s."""
    from datetime import datetime, timezone
    real = pipeline.load_policy
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real(), "escalated_close_s": close_s, "escalated_recheck_window_s": 300, **pol})
    ev17_only = [e for e in metric_prediction()["evidence"] if e["ev_code"] == "EV-17"]
    inc = incident(metric_prediction(evidence=ev17_only))
    now = datetime.now(timezone.utc)
    inc.opened_at = inc.last_card_at = now
    return inc, now


def rechecks_of(calls, start=0):
    """닫기 전 확인에서 부른 (agent, tool) 순서 — start 번째 호출부터."""
    return [(ag, t) for ag, t, _ in calls[start:] if t in ("get_series", "get_baseline", "get_evidence", "get_burn_rate") and ag in ("metric", "trace")]


def run_recheck(inc, now, wait=0.6):
    """escalated 로 두고 닫기 타이머(0.1초) + 닫기 전 확인이 돌 때까지 (기한 0.1 + 여유 0.5. 보류면 그 사이 몇 번 더 돈다 — 로그는 `in` 으로 본다)."""
    async def main():
        await pipeline.run(inc, now=now)
        await asyncio.sleep(wait)
    asyncio.run(main())
    return inc


METRIC_HEAD = "닫기 전 확인 metric (최근 300초 중앙값, 점 12개 이상, 평소 p50 ×2 이고 +min_abs 이상이면 이상): "


def test_escalated_close_is_held_while_trace_still_shows_delay(monkeypatch, capsys):
    """route 지연이 이어지는 동안(카드는 안 옴) 닫기 타이머가 끝나도 trace 에 최근 EV-12 가 있으면 닫지 않고 타이머를 다시 건다.
    확인 재료는 metric.get_series(최근 300초, p99_ms·error_rate) · metric.get_baseline(at=opened_at) · trace.get_evidence(최근 300초) — get_burn_rate 는 안 부른다."""
    from datetime import datetime, timezone
    calls = recheck_agents(monkeypatch, trace=("EV-12",))
    inc, now = escalated_now(monkeypatch, close_s=1.0)                 # 확인 횟수를 세므로 기한(1.0·2.0)과 sleep 사이 0.5 이상

    async def main():
        await pipeline.run(inc, now=now)
        assert inc.status == "escalated" and inc.is_open and inc.escalate_timer is not None
        after_run = len(calls)
        await asyncio.sleep(1.5)                                        # 1.0 에 한 번 확인 → 보류 (다음 확인 2.0 까지 0.5 남음)
        held_at, timer = inc.close_held_at, inc.escalate_timer
        assert inc.is_open and held_at is not None and timer is not None and not timer.done()
        # 재진단으로 다시 escalate 돼도 보류 시각이 기준에 들어가 바로 닫기 확인을 돌지 않는다 (보류 뒤 close_s — 지금은 0.5 남음)
        n = len(calls)
        pipeline.escalate(inc, "원인 없음 (원인 불명)", pipeline.load_policy(), datetime.now(timezone.utc))
        await asyncio.sleep(0.01)                                       # 보류 시각 기준이 아니면(마지막 카드 기준) 기한이 지나 바로 확인을 돌았을 것
        assert len(calls) == n and inc.is_open
        return after_run

    after_run = asyncio.run(main())
    assert inc.status == "escalated" and inc.closed_at is None
    assert rechecks_of(calls, after_run) == [("metric", "get_series"), ("metric", "get_baseline"), ("trace", "get_evidence")]
    se, ba, tr = (a for ag, t, a in calls[after_run:after_run + 3])
    assert se["service"] == "ts-order-service" and se["metrics"] == ["p99_ms", "error_rate"] and se["step_s"] == 5
    f, t = (datetime.fromisoformat(se[k].replace("Z", "+00:00")) for k in ("from", "to"))
    assert abs((t - f).total_seconds() - 300) < 1                       # [now−window, now)
    assert ba == {"service": "ts-order-service", "at": pipeline.iso(inc.opened_at), "incident_id": inc.incident_id}   # 평소 = 장애 열린 시각 기준
    assert set(tr) == {"service", "incident_id", "from", "to"} and tr["from"] == se["from"] and tr["to"] == se["to"]
    out = capsys.readouterr().out
    assert f"{inc.incident_id} 닫기 보류 — 아직 이상: trace 최근 300초 증거 EV-12 (1초 뒤 다시 확인)" in out
    assert METRIC_HEAD + "p99_ms 최근 중앙값 90 (점 13개) / 평소 p50 80 (기준 ≥ 180) 정상 · error_rate 최근 중앙값 0 (점 13개) / 평소 p50 0 (기준 ≥ 0.01) 정상" in out
    assert "escalated 닫음" not in out


def test_recovered_recent_values_close_even_if_burn_rate_1h_is_high(monkeypatch, capsys):
    """(#61) 회복 뒤: 최근 값은 정상인데 1h 소진율은 아직 높음(누적) → 닫힌다. burn rate 는 닫기 전 확인에서 아예 안 부른다."""
    calls = recheck_agents(monkeypatch, burn={"1h": 15.0, "6h": 6.5, "3d": 1.8})      # 11/30 기준이면 단계 3 → 보류였을 값
    inc, now = escalated_now(monkeypatch)

    async def main():
        await pipeline.run(inc, now=now)
        n = len(calls)
        await asyncio.sleep(0.6)                                        # 기한 0.1 + 여유 0.5
        return n

    after_run = asyncio.run(main())
    assert inc.status == "escalated" and inc.closed_at is not None and inc.close_held_at is None
    assert ("metric", "get_burn_rate") not in rechecks_of(calls, after_run)
    out = capsys.readouterr().out
    assert "닫기 보류" not in out and "burn rate" not in out
    assert f"{inc.incident_id} escalated 닫음 (마지막 카드 뒤 0.1초 경과 · 최근 300초 정상)" in out
    assert "p99_ms 최근 중앙값 90 (점 13개) / 평소 p50 80 (기준 ≥ 180) 정상" in out


def test_mostly_normal_with_one_spiking_last_point_closes(monkeypatch, capsys):
    """(#62 리뷰) 최근 구간 대부분 정상 + 마지막 한 점만 튐 → 중앙값은 정상 → 닫힌다 (전에는 마지막 점만 봐서 보류됐다)."""
    recheck_agents(monkeypatch, series={"p99_ms": pts(90.0, **{"11": 900.0}), "error_rate": pts(0.0, **{"11": 0.5})})
    inc, now = escalated_now(monkeypatch)
    run_recheck(inc, now)
    assert inc.closed_at is not None
    out = capsys.readouterr().out
    assert "닫기 보류" not in out and "escalated 닫음 (마지막 카드 뒤 0.1초 경과 · 최근 300초 정상)" in out
    assert "p99_ms 최근 중앙값 90 (점 12개) / 평소 p50 80 (기준 ≥ 180) 정상 · error_rate 최근 중앙값 0 (점 12개) / 평소 p50 0 (기준 ≥ 0.01) 정상" in out


def test_mostly_high_with_one_normal_last_point_holds(monkeypatch, capsys):
    """(#62 리뷰) 대부분 높음 + 마지막 한 점만 정상 → 중앙값이 높다 → 보류 (전에는 마지막 점만 봐서 닫혔다). 로그에 중앙값·점 개수·p50·기준."""
    recheck_agents(monkeypatch, series={"p99_ms": pts(420.0, **{"11": 85.0}), "error_rate": pts(0.0)})
    inc, now = escalated_now(monkeypatch)
    run_recheck(inc, now)
    assert inc.is_open
    out = capsys.readouterr().out
    assert "닫기 보류 — 아직 이상: p99_ms 최근 중앙값 420 (점 12개) ≥ 평소 p50 80 × 2 (+100 이상) (0.1초 뒤 다시 확인)" in out
    assert "p99_ms 최근 중앙값 420 (점 12개) / 평소 p50 80 (기준 ≥ 180) 이상 · error_rate 최근 중앙값 0 (점 12개) / 평소 p50 0 (기준 ≥ 0.01) 정상" in out


def test_baseline_with_past_incident_uses_p50_not_p95(monkeypatch, capsys):
    """(#62 리뷰) 기준 기간 6시간에 앞 장애가 섞여 p95 는 높지만(500) p50 은 평소 수준(80) — 최근 중앙값 300 은 p95 기준이면 정상이지만 p50 기준이면 이상 → 보류."""
    recheck_agents(monkeypatch, series={"p99_ms": pts(300.0), "error_rate": pts(0.0)},
                   baseline={"p99_ms": {"p50": 80.0, "p95": 500.0}, "error_rate": {"p50": 0.0, "p95": 0.2}})
    inc, now = escalated_now(monkeypatch)
    run_recheck(inc, now)
    assert inc.is_open
    out = capsys.readouterr().out
    assert "닫기 보류 — 아직 이상: p99_ms 최근 중앙값 300 (점 12개) ≥ 평소 p50 80 × 2 (+100 이상)" in out and "p95" not in out.split("닫기 전 확인 metric")[1].split("\n")[0]


def test_too_few_points_is_unknown_for_that_metric(monkeypatch, capsys):
    """점이 min_points(12) 보다 적으면 그 지표는 확인 불가 — 값이 높아도 이상으로 안 센다. 다른 지표가 정상이고 trace 도 정상이면 닫힌다."""
    recheck_agents(monkeypatch, series={"p99_ms": pts(900.0, n=11), "error_rate": pts(0.0, n=20, **{"0": None, "1": None})})
    inc, now = escalated_now(monkeypatch)
    run_recheck(inc, now)
    assert inc.closed_at is not None
    out = capsys.readouterr().out
    assert "p99_ms 확인 불가 (최근 점 11개 < 최소 12개) · error_rate 최근 중앙값 0 (점 18개) / 평소 p50 0 (기준 ≥ 0.01) 정상" in out and "닫기 보류" not in out
    # 전부 null 인 지표도 점 0개 → 확인 불가
    recheck_agents(monkeypatch, series={"p99_ms": pts(None), "error_rate": []})
    inc2, now2 = escalated_now(monkeypatch)
    run_recheck(inc2, now2)
    assert inc2.closed_at is not None
    assert "p99_ms 확인 불가 (최근 점 0개 < 최소 12개) · error_rate 확인 불가 (최근 점 0개 < 최소 12개)" in capsys.readouterr().out


def test_metric_abnormal_needs_both_ratio_and_min_abs():
    """기준 = max(p50 × ratio, p50 + min_abs): 배수만 넘거나(평소가 작을 때) 차이만 넘으면 정상. p50 0 이면 min_abs 만. 점 부족·p50 None 은 확인 불가."""
    metrics, ratio, min_abs, min_points = pipeline.recheck_settings(load_policy())
    assert metrics == ["p99_ms", "error_rate"] and ratio == 2.0 and min_abs == {"p99_ms": 100.0, "error_rate": 0.01} and min_points == 12
    r = lambda v, n=12: {"median": v, "n": n}                                                               # noqa: E731
    ab = lambda recent, base: pipeline.metric_abnormal(recent, base, metrics, ratio, min_abs, min_points)   # noqa: E731
    assert ab({"p99_ms": r(170.0), "error_rate": r(0.0)}, {"p99_ms": 80.0, "error_rate": 0.0})[0] == []         # 2.1배지만 +90 < 100
    assert ab({"p99_ms": r(260.0), "error_rate": r(0.0)}, {"p99_ms": 150.0, "error_rate": 0.0})[0] == []        # +110 이지만 1.7배
    assert ab({"p99_ms": r(180.0), "error_rate": r(0.0)}, {"p99_ms": 80.0, "error_rate": 0.0})[0] == ["p99_ms 최근 중앙값 180 (점 12개) ≥ 평소 p50 80 × 2 (+100 이상)"]
    assert ab({"p99_ms": r(80.0), "error_rate": r(0.005)}, {"p99_ms": 80.0, "error_rate": 0.0})[0] == []       # 평소 0 → 1%p 미만은 정상
    bad, lines = ab({"p99_ms": r(900.0, n=3), "error_rate": r(0.02, n=40)}, {"p99_ms": 80.0, "error_rate": 0.0})
    assert bad == ["error_rate 최근 중앙값 0.02 (점 40개) ≥ 평소 p50 0 × 2 (+0.01 이상)"]
    assert lines == ["p99_ms 확인 불가 (최근 점 3개 < 최소 12개)", "error_rate 최근 중앙값 0.02 (점 40개) / 평소 p50 0 (기준 ≥ 0.01) 이상"]
    assert ab({"p99_ms": r(900.0), "error_rate": r(None, n=0)}, {"p99_ms": None, "error_rate": 0.0}) == \
        ([], ["p99_ms 확인 불가 (평소 p50 없음, 최근 중앙값 900 점 12개)", "error_rate 확인 불가 (최근 점 0개 < 최소 12개)"])
    with pytest.raises(ValueError):
        pipeline.recheck_settings({**load_policy(), "escalated_recheck": None})
    with pytest.raises(ValueError):
        pipeline.recheck_settings({**load_policy(), "escalated_recheck": {"metrics": ["p99_ms", "rps"], "ratio": 2, "min_points": 12, "min_abs": {"p99_ms": 100}}})
    with pytest.raises(ValueError):                                                                          # min_points 없음
        pipeline.recheck_settings({**load_policy(), "escalated_recheck": {"metrics": ["p99_ms"], "ratio": 2, "min_abs": {"p99_ms": 100}}})


def test_no_baseline_makes_metric_signal_unknown(monkeypatch, capsys):
    """get_baseline 이 없으면(None) Metric 쪽은 확인 불가 — trace 만으로 판단: trace 정상이면 닫고, EV-12 면 보류, trace 도 없으면 "둘 다 확인 불가" 로 닫는다."""
    recheck_agents(monkeypatch, series={"p99_ms": pts(900.0), "error_rate": pts(0.5)}, no_baseline=True)      # 값은 높지만 평소를 모른다
    inc, now = escalated_now(monkeypatch)
    run_recheck(inc, now)
    assert inc.closed_at is not None
    out = capsys.readouterr().out
    assert f"{inc.incident_id} 닫기 전 확인 metric 확인 불가 (metric.get_baseline 응답 없음) — trace 만으로 판단" in out
    assert "닫기 보류" not in out and "escalated 닫음 (마지막 카드 뒤 0.1초 경과 · 최근 300초 정상)" in out

    recheck_agents(monkeypatch, no_baseline=True, trace=("EV-12",))
    inc2, now2 = escalated_now(monkeypatch)
    run_recheck(inc2, now2)
    assert inc2.is_open and "닫기 보류 — 아직 이상: trace 최근 300초 증거 EV-12" in capsys.readouterr().out

    recheck_agents(monkeypatch, no_baseline=True, down=("trace",))
    inc3, now3 = escalated_now(monkeypatch)
    run_recheck(inc3, now3)
    assert inc3.closed_at is not None
    out = capsys.readouterr().out
    assert "닫기 전 확인 불가 (metric·trace 모두 응답 없음) — 지금처럼 닫는다" in out and "escalated 닫음 (마지막 카드 뒤 0.1초 경과)" in out


def test_null_p50_for_one_metric_is_unknown_for_that_metric_only(monkeypatch, capsys):
    """baseline 에 p99_ms p50 이 null → 그 지표만 확인 불가 (p95 가 있어도 안 쓴다). error_rate 가 정상이면 닫힌다. get_series 가 없으면 Metric 쪽 전체 확인 불가."""
    recheck_agents(monkeypatch, series={"p99_ms": pts(900.0), "error_rate": pts(0.0)},
                   baseline={"p99_ms": {"p50": None, "p95": 120.0}, "error_rate": 0.0})
    inc, now = escalated_now(monkeypatch)
    run_recheck(inc, now)
    assert inc.closed_at is not None
    out = capsys.readouterr().out
    assert "p99_ms 확인 불가 (평소 p50 없음, 최근 중앙값 900 점 12개) · error_rate 최근 중앙값 0 (점 12개) / 평소 p50 0 (기준 ≥ 0.01) 정상" in out and "닫기 보류" not in out

    recheck_agents(monkeypatch, trace=("EV-12",))
    real_acall = clients.acall

    async def no_series(agent, tool, timeout_s=5, **args):
        res = await real_acall(agent, tool, timeout_s=timeout_s, **args)
        return None if tool == "get_series" and "p99_ms" in args.get("metrics", []) else res      # 닫기 전 확인의 get_series 만 실패

    monkeypatch.setattr(clients, "acall", no_series)
    inc2, now2 = escalated_now(monkeypatch)
    run_recheck(inc2, now2)
    assert inc2.is_open
    assert "닫기 전 확인 metric 확인 불가 (metric.get_series 응답 없음) — trace 만으로 판단" in capsys.readouterr().out


def test_escalated_closes_when_recent_window_is_normal(monkeypatch, capsys):
    recheck_agents(monkeypatch)                                           # trace 증거 없음 · 최근 값 정상
    inc, now = escalated_now(monkeypatch)
    run_recheck(inc, now)
    assert inc.status == "escalated" and inc.closed_at is not None and inc.close_held_at is None
    out = capsys.readouterr().out
    assert "닫기 보류" not in out and f"{inc.incident_id} escalated 닫음 (마지막 카드 뒤 0.1초 경과 · 최근 300초 정상)" in out


def test_escalated_closes_when_both_rechecks_fail(monkeypatch, capsys):
    recheck_agents(monkeypatch, trace=("EV-12",), down=("metric", "trace"))
    inc, now = escalated_now(monkeypatch)
    run_recheck(inc, now)
    assert inc.closed_at is not None
    out = capsys.readouterr().out
    assert "닫기 전 확인 불가 (metric·trace 모두 응답 없음) — 지금처럼 닫는다" in out and "escalated 닫음 (마지막 카드 뒤 0.1초 경과)" in out


def test_escalated_one_recheck_failing_uses_the_other(monkeypatch, capsys):
    """metric 만 실패하고 trace 가 EV-12 를 주면 보류, trace 만 실패하고 최근 값이 정상이면 닫는다."""
    recheck_agents(monkeypatch, trace=("EV-12",), down=("metric",))
    inc, now = escalated_now(monkeypatch)
    run_recheck(inc, now)
    assert inc.is_open
    recheck_agents(monkeypatch, down=("trace",))
    inc2, now2 = escalated_now(monkeypatch)
    run_recheck(inc2, now2)
    assert inc2.closed_at is not None


def test_escalated_closes_after_max_open_even_if_still_abnormal(monkeypatch, capsys):
    """끝없이 열려 있지 않게 — 열린 뒤 escalated_max_open_s 를 넘으면 아직 이상이어도 (확인 없이) 닫는다."""
    calls = recheck_agents(monkeypatch, trace=("EV-12",))
    inc, now = escalated_now(monkeypatch, escalated_max_open_s=0.45)
    run_recheck(inc, now, wait=1.0)                                     # 0.1·0.2·0.3·0.4 보류, 0.5 에 닫힘 + 여유 0.5
    assert inc.status == "escalated" and inc.closed_at is not None
    out = capsys.readouterr().out
    assert out.count("닫기 보류") >= 2
    assert "초 ≥ 최대 0.45초, 확인 없이 닫음)" in out and "escalated 닫음 (마지막 카드 뒤 0.1초 경과 · 열린 뒤" in out


def test_recheck_off_when_window_is_null(monkeypatch, capsys):
    """policy escalated_recheck_window_s: null 이면 11/29 처럼 확인 없이 닫는다 (도구 호출 없음)."""
    calls = recheck_agents(monkeypatch, trace=("EV-12",))
    inc, now = escalated_now(monkeypatch, escalated_recheck_window_s=None)

    async def main():
        await pipeline.run(inc, now=now)
        n = len(calls)
        await asyncio.sleep(0.6)                                        # 기한 0.1 + 여유 0.5
        return n

    n = asyncio.run(main())
    assert inc.closed_at is not None and len(calls) == n
    assert "escalated 닫음 (마지막 카드 뒤 0.1초 경과)" in capsys.readouterr().out


def test_recent_signals_shapes(monkeypatch):
    from rca import evidence
    assert evidence.median([]) is None and evidence.median([5.0]) == 5.0 and evidence.median([3.0, 1.0, 2.0]) == 2.0 and evidence.median([4.0, 1.0, 3.0, 2.0]) == 2.5
    assert evidence.recent_medians({"context": {"p99_ms": [1, None, 2.5, None, 900], "error_rate": [None]}}, ["p99_ms", "error_rate", "rps"]) \
        == {"p99_ms": {"median": 2.5, "n": 3}, "error_rate": {"median": None, "n": 0}, "rps": {"median": None, "n": 0}}
    assert evidence.recent_medians({"context": "x"}, ["p99_ms"]) is None and evidence.recent_medians(None, ["p99_ms"]) is None
    assert evidence.baseline_p50({"context": {"metrics": [{"metric": "p99_ms", "p50": 50, "p95": 80}, {"metric": "rps", "p50": None, "p95": 3}, "junk"]}},
                                 ["p99_ms", "rps", "error_rate"]) == {"p99_ms": 50.0, "rps": None, "error_rate": None}
    assert evidence.baseline_p50({"context": {}}, ["p99_ms"]) is None and evidence.baseline_p50(None, ["p99_ms"]) is None
    recheck_agents(monkeypatch, trace=("EV-12", "EV-01"), down=("metric",))
    sig = asyncio.run(evidence.recent_signals(incident(metric_prediction()), 300, NOW))
    assert sig == {"recent": None, "baseline": None, "trace_codes": ["EV-12", "EV-01"]}
    recheck_agents(monkeypatch, down=("trace",))
    sig = asyncio.run(evidence.recent_signals(incident(metric_prediction()), 300, NOW))
    assert sig == {"recent": {"p99_ms": {"median": 90.0, "n": 13}, "error_rate": {"median": 0.0, "n": 13}},
                   "baseline": {"p99_ms": 80.0, "error_rate": 0.0}, "trace_codes": None}


# ---- (11/30, #51 2번 b) 이어서 열린 장애가 앞 장애의 증거를 실제로 이어받는다 — 앞 장애 마지막 카드 기준 evidence_reuse_s ----
def test_relinked_incident_rederives_network_delay_from_previous_cards(monkeypatch, capsys):
    """route 지연: 앞 장애(network_delay 0.8)가 마지막 카드 뒤 600초에 닫히고 바로 새 장애가 열리면 앞 카드(EV-12 두 장 + EV-01)를 이어받아
    규칙이 network_delay 를 다시 낸다 — 원인 이름을 복사하는 게 아니라 증거를 이어받고 판정은 규칙이. 11/29 는 "지금부터 600초" 라 전부 범위 밖이었다."""
    from datetime import timedelta
    from rca.incidents import IncidentStore
    quiet_agents(monkeypatch)
    store = IncidentStore()
    template = route_incident(2)                                     # 카드 모양만 빌린다
    first = None
    for card in template.cards:
        first, _ = store.attach_or_open(card, 2, NOW)
    run(first)
    assert first.cause == "network_delay" and first.status == "escalated" and first.inherited_evidence == []
    first.close("escalated", first.note, NOW + timedelta(seconds=600))                  # 마지막 카드 뒤 escalated_close_s
    ev01 = [{"id": "met-ev-r2", "ev_code": "EV-01", "detail": "p99 1.8s (평소 0.3s)", "data": {"metric": "p99_ms", "value": 1800, "baseline": 300}}]
    env = parse_card(metric_prediction(msg_id="met-r2", service="ts-route-service", evidence=ev01))[0]
    second, attached = store.attach_or_open(env, 2, NOW + timedelta(seconds=610), relink_s=600)
    assert attached is False and second.previous_incident_id == first.incident_id
    asyncio.run(pipeline.run(second, now=NOW + timedelta(seconds=610)))
    assert second.cause == "network_delay" and second.confidence == 0.8 and second.status == "escalated"
    assert [(e["source"], e["evidence_id"], e["ev_code"], e["from_incident"]) for e in second.inherited_evidence] == [
        ("metric", "met-ev-r1", "EV-01", first.incident_id), ("trace", "tr-ev-r1", "EV-12", first.incident_id),
        ("trace", "tr-ev-r2", "EV-12", first.incident_id)]
    assert second.view()["inherited_evidence"] == second.inherited_evidence
    assert {r["evidence_id"] for r in second.evidence_refs} >= {"met-ev-r2", "tr-ev-r1", "tr-ev-r2", "rca-ev13-ts-route-service"}
    out = capsys.readouterr().out
    assert f"{second.incident_id} 직전 장애 {first.incident_id} 카드 3장의 증거를 이어받는다 (앞 장애 마지막 카드 기준 600초 안): 3개 EV-01, EV-12" in out


def test_cached_tool_response_keeps_cause_across_reruns(monkeypatch, capsys):
    """(11/29) 재진단에서 Trace 가 한 번 늦어도 직전 EV-12 응답을 써서 원인·EV-13 이 유지된다 (silent 감점 없음)."""
    calls = {"trace": 0}

    async def acall(agent, tool, timeout_s=5, **args):
        if (agent, tool) == ("trace", "get_evidence"):
            calls["trace"] += 1
            if calls["trace"] == 2:
                return None                                  # 두 번째 호출만 10초 넘김
            return {"type": "none", "source": "trace", "evidence": [
                {"id": "tr-ev-tool", "ev_code": "EV-12", "detail": "ts-basic-service -> ts-route-service",
                 "data": {"caller": "ts-basic-service", "callee": "ts-route-service"}}]}
        return {"type": "none", "source": agent, "evidence": [], "context": {}}

    monkeypatch.setattr(clients, "acall", acall)
    inc = route_incident(2)
    inc.cards = inc.cards[:2]                                # Trace 카드는 gateway→route 한 장만 — basic→route 는 도구 응답에서
    run(inc)
    assert inc.cause == "network_delay" and inc.silent_agents == []
    asyncio.run(pipeline.run(inc, now=NOW + timedelta(seconds=120)))
    assert inc.cause == "network_delay" and inc.confidence == 0.8 and inc.silent_agents == []
    assert "trace.get_evidence 확인 불가 — 직전 응답(120초 전) 사용" in capsys.readouterr().out


# ---- (12/02 #68) 파이프라인이 다시 돌 때 앞 바퀴의 actions 는 action_history 에 쌓인다 (rollback_command 포함) ----
def test_rerun_keeps_previous_actions_in_history(monkeypatch, capsys):
    fake_agents(monkeypatch)
    inc = run(incident(log_prediction(), metric_prediction()))                        # A11 거절 → A3 dry-run → verifying
    first = dict(inc.actions[0])
    assert first["action_id"] == "A3" and "rollback_command" in first and inc.action_history == []
    run(inc)                                                                            # 다시 돈다 (dry-run 이라 재실행 금지 대상 아님)
    assert [a["action_id"] for a in inc.actions] == ["A3"] and len(inc.action_history) == 1
    kept = inc.action_history[0]
    assert kept["superseded_at"] == "2026-11-09T05:22:00.000Z" and kept["t0"] == first["t0"]
    assert kept["rollback_command"] == first["rollback_command"] and kept["dry_run"] == first["dry_run"]
    assert {k: v for k, v in kept.items() if k != "superseded_at"} == first
    assert inc.view()["action_history"] is inc.action_history
    run(inc)                                                                            # 세 번째 — 게이트 4(10분 안 3번째) 로 A3 도 승인 대기 → 거절 → 후보 없음
    assert [a["action_id"] for a in inc.action_history] == ["A3", "A3"] and inc.actions == [] and inc.status == "escalated"
    assert "앞 조치 A3 를 action_history 에 보존 (누적 2개) — 다시 진단" in capsys.readouterr().out       # 이번 바퀴에 조치가 없어도 앞 기록은 남는다


# ---- (12/02 #67) 호출자가 1곳인 서비스의 network_delay — 오탐 확인 세트 (이슈 요청) ----
AUTH, GW, ROUTE = "ts-auth-service", "ts-gateway-service", "ts-route-service"


def ev12_card(msg_id, svc, caller, callee, p95=1519, base=183, window_to=None, length_s=20):
    """window_to(datetime) 를 주면 data.window {from, to} 도 (12/03 #79 — Trace 실환경 EV-12 모양)."""
    ev = {"id": f"{msg_id}-ev", "ev_code": "EV-12", "detail": f"{caller} -> {callee} p95 {p95}ms (baseline {base}ms, {p95 / base:.2f}배)",
          "data": {"caller": caller, "callee": callee, "p95_ms": p95, "baseline": {"p95_ms": base}}}
    if window_to is not None:
        ev["data"]["window"] = {"from": iso(window_to - timedelta(seconds=length_s)), "to": iso(window_to)}
    return trace_detection(msg_id=msg_id, service=svc, evidence=[ev])


def auth_incident(*trace_cards, ev01=True):
    """12/02 INC-20261201-002 모양: EV-01 p99 248→2485ms (+ Trace 카드들). 실환경 Trace 처럼 카드 service = callee."""
    cards = []
    if ev01:
        cards.append(metric_prediction(msg_id="met-auth", service=AUTH, evidence=[
            {"id": "met-ev-auth", "ev_code": "EV-01", "detail": "p99 248ms → 2485ms", "data": {"metric": "p99_ms", "value": 2485, "baseline": 248}}]))
    inc = incident(*cards, *trace_cards)
    inc.service, inc.level = AUTH, 2
    return inc


def trace_answers(monkeypatch, by_service: dict):
    """trace.get_evidence 를 service 별로 (없으면 빈 응답), 나머지 도구는 증거 없는 정상 응답. 호출한 service 목록을 돌려준다."""
    calls = []

    async def acall(agent, tool, timeout_s=5, **args):
        if (agent, tool) == ("trace", "get_evidence"):
            calls.append(args["service"])
            return {"type": "none", "source": "trace", "context": {"data_mode": "tempo_live"}, "evidence": by_service.get(args["service"], [])}
        if (agent, tool) == ("metric", "start_verification"):
            return {"accepted": True, "max_wait_s": 120}
        return {"type": "none", "source": agent, "evidence": [], "context": {}}

    monkeypatch.setattr(clients, "acall", acall)
    return calls


def refuted(inc):
    return {r["cause"]: r["reason"] for r in inc.refuted_causes}


def test_auth_single_caller_shape_reaches_network_delay_0_8(monkeypatch, capsys):
    """이슈의 실제 수치: gateway → auth p95 1519ms(평소 183ms, 8.3배) + p99 248→2485ms, caller 는 gateway 하나 → 0.7 이 아니라 0.8."""
    calls = trace_answers(monkeypatch, {})
    inc = run(auth_incident(ev12_card("tr-auth", AUTH, GW, AUTH)))
    assert inc.cause == "network_delay" and inc.confidence == 0.8 and inc.cause_reason is None
    assert inc.status == "escalated" and inc.note == "원인 network_delay — 자동 조치 없음(정의된 조치 없음), 사람 확인 필요"
    assert calls == [AUTH, GW]
    assert inc.single_caller_check["result"] == "isolated" and inc.view()["single_caller_check"]["caller"] == GW
    assert [(d["evidence_id"], d["basis"]) for d in inc.view()["derived_evidence"]] == [(f"rca-ev13-{AUTH}", "single_caller")]
    assert {r["evidence_id"] for r in inc.evidence_refs} >= {"met-ev-auth", "tr-auth-ev", f"rca-ev13-{AUTH}"}
    out = capsys.readouterr().out
    assert f"단일 호출자 확인 (isolated): caller {GW} 의 다른 구간은 정상 — 지연이 {GW} → {AUTH} 구간에 한정 (EV-13 자리 보강)" in out
    assert "EV-13 생성 (single_caller)" in out and "진단: cause=network_delay confidence=0.8" in out


def test_normal_window_without_ev12_is_not_network_delay(monkeypatch, capsys):
    """정상 구간(EV-12 없음): EV-01 만으론 network_delay 후보가 아니다 — caller 쪽 조회도 없다."""
    calls = trace_answers(monkeypatch, {})
    inc = run(auth_incident())
    assert inc.cause is None and refuted(inc)["network_delay"] == "필수 EV-12 없음"
    assert calls == [AUTH] and inc.single_caller_check is None and inc.derived_evidence == []


@pytest.mark.parametrize("how", ["trace_query", "received_card"])
def test_gateway_itself_slow_keeps_auth_at_0_7(monkeypatch, capsys, how):
    """gateway 자체가 느림 — gateway → auth 와 gateway → route 모두 EV-12. 데모 모드(gateway 조회가 gateway → route 를 줌)든
    실환경(route 카드로 RCA 에 와 있음)이든 auth 는 보강 없이 0.7 → 신뢰도 부족."""
    gw_route = ev12_card("tr-route", ROUTE, GW, ROUTE)
    calls = trace_answers(monkeypatch, {GW: gw_route["evidence"]} if how == "trace_query" else {})
    inc = auth_incident(ev12_card("tr-auth", AUTH, GW, AUTH))
    if how == "received_card":
        assert inc.store.attach_or_open(parse_card(gw_route)[0], 0, NOW) is None       # route 로 온 Trace 카드 — Level 0 보관
    run(inc)
    assert inc.cause is None and inc.cause_reason == "신뢰도 부족" and inc.confidence == 0.7
    assert inc.status == "escalated" and inc.note == "원인 없음 (신뢰도 부족)"
    chk = inc.single_caller_check
    assert chk["result"] == "caller_slow" and chk["other_segments"][0]["callee"] == ROUTE and inc.derived_evidence == []
    assert chk["reason"].startswith(f"caller {GW} 자체가 느림 — {GW} → {ROUTE} 도 EV-12")
    assert calls == [AUTH, GW]
    assert "단일 호출자 확인 (caller_slow)" in capsys.readouterr().out


def test_route_delay_without_auth_self_segment_is_not_auth_network_delay(monkeypatch, capsys):
    """route 지연 중(gateway → route EV-12 가 RCA 에 와 있음)인데 auth 자기 구간 EV-12 는 없음 → auth 는 후보 아님, 다른 서비스 카드가 auth 로 새지 않는다."""
    calls = trace_answers(monkeypatch, {})
    inc = auth_incident()
    inc.store.attach_or_open(parse_card(ev12_card("tr-route", ROUTE, GW, ROUTE))[0], 0, NOW)
    run(inc)
    assert inc.cause is None and refuted(inc)["network_delay"] == "필수 EV-12 없음"
    assert calls == [AUTH] and inc.single_caller_check is None and not any(r["evidence_id"] == "tr-route-ev" for r in inc.evidence_refs)


def test_order_memory_leak_shape_is_unchanged(monkeypatch, capsys):
    """order 메모리 누수 모양(EV-05+EV-17, Trace 는 order → payment 하위 구간만) → memory_leak 그대로, caller 쪽 조회 없음."""
    calls = fake_agents(monkeypatch)
    inc = run(incident(log_prediction(), metric_prediction()))
    assert inc.cause == "memory_leak" and inc.status == "verifying"
    assert [args["service"] for ag, t, args in calls if (ag, t) == ("trace", "get_evidence")] == ["ts-order-service"]
    assert inc.single_caller_check is None and inc.derived_evidence == []


def test_route_two_callers_shape_is_unchanged(monkeypatch, capsys):
    """기존 route 모양(gateway·basic 두 호출자) → EV-13(fan_in) 으로 0.8 그대로, caller 쪽 조회 없음."""
    quiet_agents(monkeypatch)
    inc = run(route_incident(2))
    assert inc.cause == "network_delay" and inc.confidence == 0.8
    assert inc.single_caller_check is None and [d["basis"] for d in inc.derived_evidence] == ["fan_in"]


def test_auth_with_downstream_segment_is_refuted(monkeypatch, capsys):
    """auth 자기 구간 + auth → auth-mysql 하위 구간: network_delay 는 반증(하위 지연의 전파), 단일 호출자 확인은 skipped(조회 없음)."""
    calls = trace_answers(monkeypatch, {AUTH: ev12_card("tr-mysql", AUTH, AUTH, "ts-auth-mysql")["evidence"]})
    inc = run(auth_incident(ev12_card("tr-auth", AUTH, GW, AUTH)))
    assert refuted(inc)["network_delay"] == f"하위 구간 EV-12 있음 ({AUTH} → ts-auth-mysql) — 자기 구간 지연은 하위 지연의 전파 (downstream_dependency 쪽)"
    assert inc.single_caller_check["result"] == "skipped" and calls == [AUTH]
    assert "단일 호출자 확인 (skipped): 하위 구간 EV-12 있음" in capsys.readouterr().out


def test_stale_gateway_route_card_does_not_keep_auth_at_0_7(monkeypatch, capsys):
    """(12/03 #79, 1203b 재현) auth 장애(caller gateway 한 곳) 중 6분 전 20초만 튄 gateway → route 카드가 보관돼 있다. route 로 최근 180초를 다시
    조회해 비어 있으면(ok) 그 카드는 제외 → isolated, EV-13(single_caller), network_delay 0.8. 전에는 25분 내내 caller_slow 로 0.7 이었다."""
    calls = trace_answers(monkeypatch, {})
    inc = auth_incident(ev12_card("tr-auth", AUTH, GW, AUTH))
    old = ev12_card("tr-route-535", ROUTE, GW, ROUTE, p95=900, base=120, window_to=NOW - timedelta(minutes=6))
    assert inc.store.attach_or_open(parse_card(old)[0], 0, NOW - timedelta(minutes=6)) is None     # route 로 온 Trace 카드 — Level 0 보관
    run(inc)
    assert inc.cause == "network_delay" and inc.confidence == 0.8 and inc.cause_reason is None
    assert calls == [AUTH, GW, ROUTE]
    chk = inc.view()["single_caller_check"]
    assert chk["result"] == "isolated" and chk["recent_s"] == load_policy()["single_caller_recent_s"] == 180
    assert chk["stale_segments"] == [{"caller": GW, "callee": ROUTE, "from": f"{ROUTE} 카드 tr-route-535-ev (Level 0 보관)",
                                      "window_to": iso(NOW - timedelta(minutes=6)), "recheck": "excluded"}]
    assert [(d["evidence_id"], d["basis"]) for d in inc.view()["derived_evidence"]] == [(f"rca-ev13-{AUTH}", "single_caller")]
    out = capsys.readouterr().out
    assert "단일 호출자 확인: 오래된 구간 제외" in out and "진단: cause=network_delay confidence=0.8" in out
