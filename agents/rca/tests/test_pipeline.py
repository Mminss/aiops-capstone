"""파이프라인 한 바퀴. 에이전트는 common/mocks fixture (clients.acall 을 바꿔 끼움), kubectl 은 없음."""
import asyncio
import time

import pytest

from rca import actuator, clients, pipeline
from rca.evidence import EvidenceSet
from rca.planner import load_policy

from tests.cards import log_prediction, metric_prediction, trace_detection
from tests.test_evidence import NOW, fake_agents, incident


def run(inc):
    return asyncio.run(pipeline.run(inc, now=NOW))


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
                   "target": "deployment/ts-order-service", "parameters": {"memory": "1Gi"},      # kubectl 없음 → default_value
                   "affected_services": expected_services, "level": 2}]
    assert a["parameters"] == {"memory": "1Gi"} and a["target"]["assumed"] == ["memory_limit"]


def test_state_from_series_and_policy(monkeypatch, capsys):
    fake_agents(monkeypatch)
    ic = load_policy()["impact_check"]
    inc = run(incident(metric_prediction()))
    # get_series mock: cpu_cores [0.61, 0.63, null, 0.70] → 0.70 / (replicas × cpu_limit_cores), replicas 는 가정값
    assert f"cpu_cores 0.7 / (replicas {ic['assume_replicas']} × limit {ic['cpu_limit_cores']})" in inc.actions[0]["state"]
    assert f"replicas 가정 {ic['assume_replicas']}" in inc.actions[0]["state"]
    assert all(d["checks"][1]["reason"].endswith("(가정값)") for d in inc.gate_decisions)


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


def test_no_candidate_at_level_1_escalates(monkeypatch, capsys):
    fake_agents(monkeypatch)
    inc = incident(log_prediction(), metric_prediction())
    inc.level = 1                                            # memory_leak 조치는 전부 levels ≥ 2
    run(inc)
    assert inc.status == "escalated" and inc.cause == "memory_leak"
    assert inc.actions == [] and all(a.get("excluded") for a in inc.action_plan)
    assert "후보 없음" in inc.note


def test_metric_silent_at_verification_escalates(monkeypatch, capsys):
    from common.mocks.mock_server import MockServer
    from rca import clients

    async def acall(agent, tool, timeout_s=5, **args):
        if tool == "start_verification":
            return None
        return await MockServer(agent, 0).call_tool(tool, args)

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
        inc = await pipeline.run(incident(log_prediction(), metric_prediction()), now=NOW)
        stop.set()
        await t
        return inc

    inc = asyncio.run(main())
    assert inc.status == "verifying" and len(inc.gate_decisions) == 2          # dry-run 두 번 = 1초
    assert ticks >= 5


# ---- A3 메모리 한도: 현재 값(kubectl) × increase_factor, max_value 로 제한 ----
def test_a3_raises_current_limit_by_factor(monkeypatch, capsys):
    calls = fake_agents(monkeypatch)
    monkeypatch.setattr(actuator, "current_memory_limit", lambda name: "2Gi")
    inc = run(incident(log_prediction(), metric_prediction()))
    a = inc.actions[0]
    assert a["action_id"] == "A3" and a["target"]["value"] == "3072Mi" and a["target"]["current_memory"] == "2Gi"
    assert a["target"]["assumed"] == [] and "--limits=memory=3072Mi" in a["dry_run"]["command"]
    assert a["parameters"] == {"memory": "3072Mi"}
    sv = next(args for ag, t, args in calls if (ag, t) == ("metric", "start_verification"))
    assert sv["parameters"] == {"memory": "3072Mi"}


def test_a3_unknown_current_limit_uses_default_and_marks_assumed(monkeypatch, capsys):
    fake_agents(monkeypatch)
    monkeypatch.setattr(actuator, "current_memory_limit", lambda name: None)
    inc = run(incident(log_prediction(), metric_prediction()))
    a = inc.actions[0]
    assert a["target"]["value"] == "1Gi" and a["target"]["current_memory"] is None
    assert a["target"]["assumed"] == ["memory_limit"]
    assert "가정값: memory_limit" in a["dry_run"]["reason"]
    assert "가정값: memory_limit" in next(d for d in inc.gate_decisions if d["action_id"] == "A3")["checks"][2]["reason"]


def test_a3_at_max_value_is_blocked_at_gate_3(monkeypatch, capsys):
    fake_agents(monkeypatch)
    monkeypatch.setattr(actuator, "current_memory_limit", lambda name: "4Gi")      # max_value 4Gi → 새 값 4096Mi = 현재
    inc = run(incident(log_prediction(), metric_prediction()))
    d = next(d for d in inc.gate_decisions if d["action_id"] == "A3")
    assert d["result"] == "block" and d["gate"] == 3
    assert "한도 상향 아님(현재 4Gi ≥ 새 값 4096Mi)" in d["reason"]
    assert inc.status == "escalated" and inc.actions == []                          # A11 승인 필요 · A3 block → auto 없음
