"""파이프라인 한 바퀴. 에이전트는 common/mocks fixture (clients.acall 을 바꿔 끼움), kubectl 은 없음."""
import asyncio

from rca import pipeline
from rca.planner import load_policy

from tests.cards import log_prediction, metric_prediction, trace_detection
from tests.test_evidence import NOW, fake_agents, incident


def run(inc):
    return asyncio.run(pipeline.run(inc, now=NOW))


def test_full_run_reaches_verifying(monkeypatch, capsys):
    calls = fake_agents(monkeypatch)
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
    assert sv == [{"incident_id": inc.incident_id, "service": "ts-order-service", "action_id": "A3", "t0": a["t0"]}]


def test_state_from_series_and_policy(monkeypatch, capsys):
    fake_agents(monkeypatch)
    ic = load_policy()["impact_check"]
    inc = run(incident(metric_prediction()))
    # get_series mock: cpu_cores [0.61, 0.63, null, 0.70] → 0.70 / cpu_limit_cores, replicas 는 가정값
    assert f"cpu_cores 0.7 / limit {ic['cpu_limit_cores']}" in inc.actions[0]["state"]
    assert f"replicas 가정 {ic['assume_replicas']}" in inc.actions[0]["state"]
    assert all(d["checks"][1]["reason"].endswith("(가정값)") for d in inc.gate_decisions)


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
