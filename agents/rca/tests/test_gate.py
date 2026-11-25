"""안전 게이트. 기준값은 rules/action_policy.yaml·rules/policy.yaml 에서 읽어 비교한다."""
import json
from datetime import datetime, timedelta, timezone

from rca import actuator, gate, planner
from rca.cause import CauseResult
from rca.gate import State
from rca.incidents import Incident

NOW = datetime(2026, 11, 9, 5, 22, tzinfo=timezone.utc)
SERVICE = "ts-order-service"
POLICY = planner.load_policy()
AP = gate.load_action_policy()


def incident(level=2):
    return Incident("INC-20261109-001", SERVICE, level, NOW - timedelta(minutes=2))


def result(confidence=0.87, cause="memory_leak"):
    return CauseResult(cause, confidence)


def cand(action_id, level=2, cause="memory_leak"):
    c = next((c for c in planner.plan(cause, level).candidates if c.action_id == action_id), None)
    assert c is not None, f"{action_id} not a candidate for {cause} L{level}"
    return c


def good_state(**over):
    return State(**{"replicas": 3, "cpu_ratio": 0.41, **over})


def check(inc=None, res=None, c=None, state=None, **kw):
    return gate.check(inc or incident(), res or result(), c or cand("A3"), state or good_state(), now=NOW,
                      target={"name": SERVICE, "value": "1Gi"}, **kw)


def test_a3_auto():
    d = check()
    assert d.result == "auto" and d.gate == 5 and d.gate_name == "policy"
    assert [c["result"] for c in d.checks] == ["pass", "pass", "pass", "pass", "auto"]
    assert d.dry_run["ok"] is None and "경고로 통과" in d.checks[2]["reason"]      # kubectl 없음


def test_low_confidence_requires_approval():
    d = check(res=result(confidence=0.7))
    assert d.result == AP["defaults"]["otherwise"] == "require_approval" and d.gate == 5
    assert f"min_confidence={AP['actions']['A3']['auto_if']['min_confidence']}" in d.reason


def test_high_cpu_holds_at_gate_2():
    d = check(state=good_state(cpu_ratio=0.8))
    assert d.result == "hold" and d.gate == 2 and d.gate_name == "impact"
    assert str(POLICY["impact_check"]["max_cpu_ratio"]) in d.reason
    assert len(d.checks) == 2 and d.dry_run is None       # 게이트 3까지 안 감


def test_insufficient_data_holds_at_gate_2():
    d = check(state=State(replicas=None, cpu_ratio=0.3))
    assert d.result == "hold" and d.gate == 2 and "insufficient_data" in d.reason


def test_third_same_action_requires_approval():
    minutes, limit = gate.repeat_rule(AP)
    assert (minutes, limit) == (10, 3)
    for _ in range(limit - 1):
        gate.record_attempt(SERVICE, "A3", NOW - timedelta(minutes=minutes - 1))
    d = check()
    assert d.result == "require_approval" and d.gate == 4 and f"{limit}번째" in d.reason


def test_old_attempts_do_not_count():
    minutes, limit = gate.repeat_rule(AP)
    for _ in range(limit):
        gate.record_attempt(SERVICE, "A3", NOW - timedelta(minutes=minutes + 1))
    assert check().result == "auto"


def test_kill_switch_blocks():
    d = check(state=good_state(kill_switch_on=True))
    assert d.result == "block" and d.gate == 5 and d.reason == "global_rules.kill_switch"


def test_level_outside_catalog_blocks_at_gate_1():
    d = check(inc=incident(level=2), c=cand("A7", level=3))   # A7 levels [3, 4]
    assert d.result == "block" and d.gate == 1 and len(d.checks) == 1


def test_a11_needs_known_schema_changed():
    unknown = check(c=cand("A11"))
    known = check(c=cand("A11"), state=good_state(schema_changed=False))
    assert unknown.result == "require_approval" and "schema_changed 알 수 없음(state에 없음)" in unknown.reason
    assert known.result == "auto"
    wrong = check(c=cand("A11"), state=good_state(schema_changed=True))
    assert wrong.result == "require_approval" and "schema_changed=False" in wrong.reason     # 값은 있는데 안 맞음


def test_assumed_values_are_marked_in_impact_reason():
    marked = check(state=good_state(assumed=["replicas", "cpu_limit_cores"]))
    plain = check()
    assert marked.result == plain.result == "auto"
    assert marked.checks[1]["reason"].endswith("(가정값)") and "(가정값)" not in plain.checks[1]["reason"]
    held = check(state=good_state(cpu_ratio=0.8, assumed=["cpu_limit_cores"]))
    assert held.gate == 2 and held.reason.endswith("(가정값)")


def test_dry_run_failure_blocks_at_gate_3(monkeypatch):
    monkeypatch.setattr(actuator, "dry_run", lambda c, t: {"ok": False, "command": "x", "output": "NotFound"})
    d = check()
    assert d.result == "block" and d.gate == 3 and "NotFound" in d.reason


def test_decisions_are_logged(tmp_path):
    d = check(data_dir=tmp_path)
    lines = [json.loads(l) for l in (tmp_path / "gate_decisions.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(lines) == len(d.checks) == 5
    assert lines[-1] | {"at": None} == {"incident_id": "INC-20261109-001", "action_id": "A3", "gate": 5,
                                        "gate_name": "policy", "result": "auto", "reason": d.reason, "at": None}
    assert all(l["at"] == "2026-11-09T05:22:00.000Z" for l in lines)
