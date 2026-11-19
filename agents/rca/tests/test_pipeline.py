"""파이프라인 한 바퀴. 에이전트는 common/mocks fixture (clients.acall 을 바꿔 끼움), kubectl 은 없음."""
import asyncio
import time

import pytest

from common.envelope import parse_card
from rca import actuator, clients, pipeline
from rca.evidence import EvidenceSet
from rca.planner import load_policy

from tests.cards import log_prediction, metric_prediction, trace_detection
from tests.test_actuator import fake_deployment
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
    # get_series mock: cpu_cores [0.61, 0.63, null, 0.70] → 0.70 / (replicas × cpu_limit_cores), kubectl 없음 → 둘 다 가정값
    assert f"cpu_cores 0.7 / (replicas {ic['assume_replicas']} × limit {ic['cpu_limit_cores']} (가정))" in inc.actions[0]["state"]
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
    assert inc.status == "escalated" and inc.actions == []                          # A11 승인 필요 · A3 block → auto 없음


# ---- 실제 적용 경로: RCA_EXECUTE=1 + 게이트 auto + dry-run ok True 일 때만 actuator.execute ----
def kubectl_commands(ran):
    """kubectl 호출 순서 (조회 `get` 은 뺀다 — Deployment snapshot 은 바퀴 첫머리에 한 번)."""
    return [" ".join(a) for a in ran if a[1] != "get"]


def test_execute_runs_when_enabled_and_dry_run_ok(monkeypatch, capsys):
    fake_agents(monkeypatch)
    ran = fake_deployment(monkeypatch)                                 # get -o json: replicas 2 · cpu 2 · memory 2Gi, dry-run·execute 는 returncode 0
    monkeypatch.setenv("RCA_EXECUTE", "1")
    inc = run(incident(log_prediction(), metric_prediction()))
    assert inc.status == "verifying"
    a = inc.actions[0]
    assert a["action_id"] == "A3" and a["dry_run"]["ok"] is True
    assert a["executed"]["ok"] is True and a["executed"]["at"] and a["executed"]["output"] == ""
    assert a["executed"]["command"] == "kubectl set resources deployment/ts-order-service --limits=memory=3072Mi -n default"
    assert a["rollback_command"] == "kubectl set resources deployment/ts-order-service --limits=memory=2Gi"   # 실행 전 한도
    assert a["rolled_back"] is None
    cmds = kubectl_commands(ran)
    assert cmds[-1] == a["executed"]["command"]                                    # 실제 적용은 맨 마지막, --dry-run 없이
    assert len(cmds) == 3 and all("--dry-run=server" in c for c in cmds[:-1])       # 그 앞은 A11·A3 dry-run 뿐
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
    inc = run(incident(log_prediction(), metric_prediction()))
    a = inc.actions[0]
    assert a["executed"] == {"ok": None, "reason": "가정값 있음 — 실행 안 함: replicas, cpu_limit_cores, memory_limit"}
    assert a["rollback_command"] is None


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
        await pipeline.run(inc, now=NOW)                                                    # 증거가 갖춰져 verifying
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
    for d in inc.gate_decisions:
        assert d["checks"][1]["reason"] == "대체 규칙 만족: replicas 2 ≥ 2, cpu_ratio 0.17 < 0.6"     # (가정값) 없음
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
    assert all(d["checks"][1]["reason"].endswith("(가정값)") for d in inc.gate_decisions)
    assert a["target"]["current"] == 2 and a["target"]["assumed"] == ["memory_limit"]


def test_snapshot_partial_values_fall_back_per_field(monkeypatch, capsys):
    """limit 이 안 걸린 Deployment: replicas 는 snapshot, CPU limit 은 가정값, A3 메모리는 default_value + 가정값 표시."""
    fake_agents(monkeypatch)
    fake_deployment(monkeypatch, replicas=3, cpu=None, memory=None)
    inc = run(incident(log_prediction(), metric_prediction()))
    a = inc.actions[0]
    assert a["state"] == "replicas 3 (deployment), cpu_cores 0.7 / (replicas 3 × limit 2.0 (가정))"
    assert all(d["checks"][1]["reason"].endswith("(가정값)") for d in inc.gate_decisions)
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
