"""서버를 띄우지 않고 도구 함수를 직접 호출한다."""
import asyncio

import pytest

from rca import server

from tests.cards import log_detection, log_prediction, metric_prediction, trace_detection


@pytest.fixture(autouse=True)
def clean():
    server.reset()


def test_prediction_card_opens_incident_level_2():
    res = server.report_evidence(metric_prediction())
    assert res["accepted"] is True
    assert res["reply_to"] == "met-20261109-052100-ts-order"
    assert res["incident_id"].startswith("INC-")
    assert res["level"] == 2
    assert res["attached"] is False


def test_second_card_is_attached():
    first = server.report_evidence(log_prediction())
    second = server.report_evidence(metric_prediction())
    assert first["level"] == 1 and first["attached"] is False
    assert second["incident_id"] == first["incident_id"]
    assert second["attached"] is True and second["level"] == 2


def test_duplicate_msg_id_returns_first_result():
    first = server.report_evidence(metric_prediction())
    again = server.report_evidence(metric_prediction())
    assert again["duplicate"] is True
    assert again["incident_id"] == first["incident_id"]
    assert len(server.store.incidents) == 1
    assert len(server.store.incidents[first["incident_id"]].cards) == 1


def test_level_zero_is_kept_only():
    res = server.report_evidence(metric_prediction(probability=0.3))
    assert res["incident_id"] is None and res["level"] == 0
    assert res["note"] == "kept_as_supporting_evidence_600s"


def test_unknown_field_rejected_by_tool():
    res = server.report_evidence(metric_prediction(severity="high"))
    assert res["accepted"] is False
    assert res["error"]["code"] == "unknown_field"


def test_verification_unknown_incident():
    card = metric_prediction(msg_id="met-ver-1", type="verification", incident_id="INC-20261109-999",
                             context={"action_id": "A3", "outcome": 1})
    res = server.report_verification(card)
    assert res["accepted"] is False
    assert res["error"]["code"] == "unknown_incident"


def test_verification_recorded_on_incident():
    inc_id = server.report_evidence(metric_prediction())["incident_id"]
    card = metric_prediction(msg_id="met-ver-1", type="verification", incident_id=inc_id,
                             context={"action_id": "A3", "outcome": 1})
    res = server.report_verification(card)
    assert res["accepted"] is True and res["reply_to"] == "met-ver-1"
    assert len(server.store.incidents[inc_id].verifications) == 1


def test_verification_without_valid_outcome_is_rejected():
    inc_id = server.report_evidence(metric_prediction())["incident_id"]
    for ctx in ({"action_id": "A3"}, {"action_id": "A3", "outcome": 2}, {"action_id": "A3", "outcome": "ok"}):
        res = server.report_verification(metric_prediction(msg_id=f"met-ver-{ctx.get('outcome')}", type="verification",
                                                           incident_id=inc_id, context=ctx))
        assert res["accepted"] is False and res["error"]["code"] == "invalid_envelope"
        assert res["error"]["field"] == "context.outcome"
    assert server.get_incident(incident_id=inc_id)["closed_at"] is None


def test_aliases_behave_like_originals():
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert {"submit_card", "submit_verification"} <= names
    first = server.submit_card(log_prediction())
    second = server.report_evidence(metric_prediction())
    assert first["attached"] is False and second["attached"] is True
    assert server.submit_card(log_prediction())["duplicate"] is True
    card = metric_prediction(msg_id="met-ver-1", type="verification", incident_id=first["incident_id"],
                             context={"action_id": "A3", "outcome": 1})
    assert server.submit_verification(card)["accepted"] is True
    assert server.report_verification(card)["duplicate"] is True


def test_get_incident():
    inc_id = server.report_evidence(metric_prediction())["incident_id"]
    by_id = server.get_incident(incident_id=inc_id)
    by_service = server.get_incident(service="ts-order-service")
    assert by_id == by_service
    assert by_id["found"] is True and by_id["level"] == 2 and by_id["closed_at"] is None
    assert server.get_incident(incident_id="INC-20261109-999")["found"] is False


def test_trace_detection_without_open_incident_is_kept():
    res = server.report_evidence(trace_detection())
    assert res["accepted"] is True
    assert res["level"] == 0 and res["incident_id"] is None and res["attached"] is False


def test_trace_detection_attaches_without_changing_level():
    opened = server.report_evidence(metric_prediction())
    res = server.report_evidence(trace_detection())
    assert res["attached"] is True and res["incident_id"] == opened["incident_id"]
    assert res["level"] == opened["level"] == 2


def test_log_detection_without_open_incident_opens_level_1():
    res = server.report_evidence(log_detection())
    assert res["accepted"] is True and res["attached"] is False
    assert res["level"] == 1 and res["incident_id"].startswith("INC-")
    assert server.get_incident(incident_id=res["incident_id"])["level"] == 1


def test_log_detection_attaches_without_changing_level():
    opened = server.report_evidence(metric_prediction())
    res = server.report_evidence(log_detection())
    assert res["attached"] is True and res["incident_id"] == opened["incident_id"]
    assert res["level"] == opened["level"] == 2


def low_metric_detection(msg_id="met-20261109-052200-low"):
    """burn_rate가 모든 창 기준 미만인 Metric 탐지 카드 → 판정기는 0."""
    return metric_prediction(msg_id=msg_id, type="detection", probability=None, horizon_min=None,
                             burn_rate={"availability": {"1h": 0.5, "6h": 0.3, "3d": 0.2}}, evidence=[])


def test_low_metric_card_does_not_lower_level_1_opened_by_log():
    opened = server.report_evidence(log_detection())
    res = server.report_evidence(low_metric_detection())
    assert opened["level"] == 1 and res["attached"] is True and res["level"] == 1
    assert server.get_incident(incident_id=opened["incident_id"])["level"] == 1


def test_low_metric_card_does_not_lower_level_2():
    opened = server.report_evidence(metric_prediction())
    first = server.report_evidence(low_metric_detection())
    second = server.report_evidence(low_metric_detection("met-20261109-052300-low"))
    third = server.report_evidence(low_metric_detection("met-20261109-052400-low"))   # 히스테리시스 횟수 넘겨도
    assert opened["level"] == first["level"] == second["level"] == third["level"] == 2
    assert server.get_incident(incident_id=opened["incident_id"])["level"] == 2


def test_low_metric_card_alone_is_kept_as_level_0():
    res = server.report_evidence(low_metric_detection())
    assert res["level"] == 0 and res["incident_id"] is None


def test_two_trace_cards_in_a_row_keep_level_2():
    opened = server.report_evidence(metric_prediction())
    first = server.report_evidence(trace_detection())
    second = server.report_evidence(trace_detection(msg_id="tr-20261106-052101-ts-order"))
    assert opened["level"] == first["level"] == second["level"] == 2
    assert second["attached"] is True
    assert server.get_incident(incident_id=opened["incident_id"])["level"] == 2


def _run_cards(monkeypatch, *cards):
    """이벤트 루프 안에서 카드를 보내고 뒤에서 도는 진단이 끝날 때까지 기다린다. 에이전트는 mock fixture."""
    from common.mocks.mock_server import MockServer
    from rca import clients
    calls = []

    async def acall(agent, tool, timeout_s=5, **args):
        calls.append((agent, tool))
        await asyncio.sleep(0)
        return await MockServer(agent, 0).call_tool(tool, args)

    monkeypatch.setattr(clients, "acall", acall)

    async def main():
        res = []
        for c in cards:
            res.append(server.report_evidence(c))
            await asyncio.sleep(0)              # 진단이 첫 도구 호출까지 가게 — 다음 카드는 실행 중에 도착
        while server._tasks:
            await asyncio.gather(*list(server._tasks))
        return res

    return asyncio.run(main()), calls


def test_pipeline_runs_in_background_and_fills_incident(monkeypatch, capsys):
    res, calls = _run_cards(monkeypatch, log_prediction(), metric_prediction())
    inc = server.get_incident(incident_id=res[0]["incident_id"])
    assert inc["cause"] == "memory_leak" and inc["confidence"] >= 0.8
    assert inc["status"] == "verifying" and inc["actions"][0]["action_id"] == "A3"
    assert [d["result"] for d in inc["gate_decisions"]] == ["require_approval", "auto"]
    assert inc["silent_agents"] == []
    assert {r["cause"] for r in inc["refuted_causes"]} >= {"resource_shortage", "connection_pool_exhaustion"}
    # 로그 카드로 열림(L1) → 실행 중 메트릭 카드로 L2 → 겹쳐 돌지 않고 끝난 뒤 한 번 더 = 두 바퀴
    assert calls.count(("knowledge", "search_cases")) == 2
    assert calls.count(("metric", "start_verification")) == 1       # 첫 바퀴는 원인 불명 → 조치 없음


def test_log_prediction_alone_stays_diagnosing(monkeypatch, capsys):
    res, calls = _run_cards(monkeypatch, log_prediction())
    inc = server.get_incident(incident_id=res[0]["incident_id"])
    assert inc["level"] == 1 and inc["status"] == "diagnosing" and inc["cause"] is None
    assert inc["note"] == "원인 불명 — 추가 증거 대기"
    assert calls.count(("metric", "start_verification")) == 0


def test_attach_without_level_rise_does_not_rerun(monkeypatch, capsys):
    res, calls = _run_cards(monkeypatch, metric_prediction(), trace_detection())
    assert res[1]["attached"] is True
    assert calls.count(("knowledge", "search_cases")) == 1


def test_no_rerun_while_verifying(monkeypatch, capsys):
    """verifying 뒤에 단계가 올라도 (burn_rate L3) 파이프라인을 다시 돌리지 않는다 — 검증 결과를 기다림."""
    l3 = metric_prediction(msg_id="met-l3", type="detection", probability=None, horizon_min=None,
                           burn_rate={"availability": {"1h": 15.0, "6h": 7.0, "3d": 2.0}})
    res, calls = _run_cards(monkeypatch, metric_prediction(), l3)
    inc = server.get_incident(incident_id=res[0]["incident_id"])
    assert res[1]["level"] == 3 and inc["status"] == "verifying"
    assert calls.count(("metric", "start_verification")) == 1


# ---- 종료 경로: 검증 카드 → resolved / escalated → planner.update + knowledge.store_evaluation ----
def verification_card(inc_id, outcome, msg_id="met-ver-1", **ctx):
    a = server.store.incidents[inc_id].actions[0]
    context = {"action_id": a["action_id"], "t0": a["t0"], "outcome": outcome, "decided_at_s": 95, "confidence": 0.9,
               "method": "checkpoints", "revised": False, "before": {"p99_ms": 820}, "after": {"p99_ms": 210},
               "side_effect": False, **ctx}
    return metric_prediction(msg_id=msg_id, type="verification", incident_id=inc_id, probability=None, horizon_min=None,
                             burn_rate=None, evidence=[], context=context)


def _flow(monkeypatch, cards, then):
    """카드를 보내 파이프라인이 끝난 뒤 `await then(inc_id)` 를 돌리고 뒤처리(_tasks)까지 기다린다. 에이전트는 mock fixture."""
    from common.mocks.mock_server import MockServer
    from rca import clients
    calls = []

    async def acall(agent, tool, timeout_s=5, **args):
        calls.append((agent, tool, args))
        await asyncio.sleep(0)
        return await MockServer(agent, 0).call_tool(tool, args)

    monkeypatch.setattr(clients, "acall", acall)

    async def drain():
        while server._tasks:
            await asyncio.gather(*list(server._tasks))

    async def main():
        res = [server.report_evidence(c) for c in cards]
        await drain()
        out = await then(res[0]["incident_id"])
        await drain()
        return res, out

    (res, out), _ = asyncio.run(main()), None
    return res, out, calls


def test_outcome_plus_one_resolves_and_stores_evaluation(monkeypatch, capsys):
    from rca import planner

    async def then(inc_id):
        before = planner.default().cell("memory_leak", 2)["A3"]
        res = server.report_verification(verification_card(inc_id, 1, side_effect=["pod 재시작 1회"]))
        return before, res

    res, (before, ver_res), calls = _flow(monkeypatch, [log_prediction(), metric_prediction()], then)
    inc_id = res[0]["incident_id"]
    inc = server.get_incident(incident_id=inc_id)
    assert ver_res["accepted"] is True and "note" not in ver_res
    assert inc["status"] == "resolved" and inc["closed_at"] is not None and inc["note"] is None and inc["outcome"] == 1
    assert server.store.incidents[inc_id].verification_timer is None

    # knowledge.store_evaluation: 필수 7 + symptom (SPEC 3절)
    se = [a for ag, t, a in calls if (ag, t) == ("knowledge", "store_evaluation")]
    assert len(se) == 1
    args = se[0]
    required = {"incident_id", "service", "opened_at", "resolved_at", "cause", "action_id", "outcome"}
    assert required <= set(args) and all(args[k] is not None for k in required)
    assert args["incident_id"] == inc_id and args["cause"] == "memory_leak" and args["action_id"] == "A3"
    assert args["outcome"] == 1 and args["resolved_at"] == inc["closed_at"] and args["opened_at"] == inc["opened_at"]
    query = [a for ag, t, a in calls if (ag, t) == ("knowledge", "search_cases")][-1]["query"]
    assert args["symptom"] == query == inc["symptom"] and query
    assert args["recovery_s"] == 95 and args["confidence"] == inc["confidence"]
    assert "resource_shortage" in args["refuted_causes"] and all(isinstance(c, str) for c in args["refuted_causes"])
    assert args["actions"] == [{"action_id": "A3", "t0": inc["actions"][0]["t0"], "outcome": 1, "reward": 1,
                                "side_effect": ["pod 재시작 1회"]}]                 # 검증 카드 값 그대로
    assert {"source", "evidence_id", "usage"} <= set(args["evidence_refs"][0]) and len(args["evidence_refs"]) >= 3
    assert inc["evaluation"] == {"accepted": True, "knowledge_id": "KN-0032"}       # mock 응답

    # 점수표: reward = outcome 그대로. score = (1-α)·0.6 + α·1
    alpha = planner.load_policy()["alpha"]
    assert before == 0.6
    assert planner.default().cell("memory_leak", 2)["A3"] == round((1 - alpha) * 0.6 + alpha * 1, 4)


def test_next_card_after_close_opens_new_incident(monkeypatch, capsys):
    async def then(inc_id):
        server.report_verification(verification_card(inc_id, 1))
        return server.report_evidence(metric_prediction(msg_id="met-second-wave"))

    res, second, calls = _flow(monkeypatch, [log_prediction(), metric_prediction()], then)
    assert second["accepted"] is True and second["attached"] is False
    assert second["incident_id"] != res[0]["incident_id"] and second["incident_id"].endswith("-002")
    assert server.get_incident(incident_id=res[0]["incident_id"])["status"] == "resolved"
    assert server.get_incident(service="ts-order-service")["incident_id"] == second["incident_id"]


@pytest.mark.parametrize("outcome,note", [(0, "조치 효과 없음 — 사람 확인"), (-1, "악화 — 수동 롤백 필요")])
def test_outcome_zero_or_minus_one_escalates_and_closes(monkeypatch, capsys, outcome, note):
    from rca import planner

    async def then(inc_id):
        return server.report_verification(verification_card(inc_id, outcome, side_effect=None))

    res, ver_res, calls = _flow(monkeypatch, [log_prediction(), metric_prediction()], then)
    inc = server.get_incident(incident_id=res[0]["incident_id"])
    assert ver_res["accepted"] is True
    assert inc["status"] == "escalated" and inc["note"] == note and inc["closed_at"] is not None
    assert inc["outcome"] == outcome
    se = [a for ag, t, a in calls if (ag, t) == ("knowledge", "store_evaluation")]
    assert len(se) == 1 and se[0]["outcome"] == outcome and se[0]["actions"][0]["side_effect"] is None
    alpha = planner.load_policy()["alpha"]
    assert planner.default().cell("memory_leak", 2)["A3"] == round((1 - alpha) * 0.6 + alpha * outcome, 4)


def test_store_evaluation_failure_keeps_incident_closed(monkeypatch, capsys):
    from rca import clients

    async def then(inc_id):
        real = clients.acall

        async def no_knowledge(agent, tool, timeout_s=5, **args):
            return None if tool == "store_evaluation" else await real(agent, tool, timeout_s, **args)

        monkeypatch.setattr(clients, "acall", no_knowledge)
        return server.report_verification(verification_card(inc_id, 1))

    res, ver_res, _ = _flow(monkeypatch, [log_prediction(), metric_prediction()], then)
    inc = server.get_incident(incident_id=res[0]["incident_id"])
    assert ver_res["accepted"] is True and inc["status"] == "resolved" and inc["closed_at"] is not None
    assert inc["evaluation"] is None                                               # 확인 불가 — 장애는 닫힌 채로
    assert "store_evaluation 확인 불가" in capsys.readouterr().out


def test_verification_timeout_escalates_and_closes(monkeypatch, capsys):
    from rca import pipeline
    real = pipeline.load_policy
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real(), "verification_timeout_s": 0.1})

    async def then(inc_id):
        inc = server.store.incidents[inc_id]
        assert inc.status == "verifying" and inc.verification_timer is not None
        await asyncio.sleep(0.3)
        late = server.report_verification(verification_card(inc_id, 1))           # 늦게 온 검증 카드 → 기록만
        nxt = server.report_evidence(metric_prediction(msg_id="met-second-wave"))
        return late, nxt

    res, (late, nxt), calls = _flow(monkeypatch, [log_prediction(), metric_prediction()], then)
    inc = server.get_incident(incident_id=res[0]["incident_id"])
    assert inc["status"] == "escalated" and inc["note"] == "검증 응답 없음" and inc["closed_at"] is not None
    assert inc["outcome"] is None
    assert late["accepted"] is True and late["note"].startswith("already_closed")
    assert not any((ag, t) == ("knowledge", "store_evaluation") for ag, t, _ in calls)
    assert nxt["attached"] is False and nxt["incident_id"] != res[0]["incident_id"]


def test_verification_card_cancels_timeout(monkeypatch, capsys):
    from rca import pipeline
    real = pipeline.load_policy
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real(), "verification_timeout_s": 0.2})

    async def then(inc_id):
        res = server.report_verification(verification_card(inc_id, 1))
        await asyncio.sleep(0.4)                                                   # 타이머가 살아 있었다면 여기서 escalated 로 덮었을 것
        return res

    res, _, _ = _flow(monkeypatch, [log_prediction(), metric_prediction()], then)
    inc = server.get_incident(incident_id=res[0]["incident_id"])
    assert inc["status"] == "resolved" and inc["note"] is None


# ---- outcome −1 + RCA_EXECUTE=1: 롤백 실행 → rolled_back ----
def _executed_flow(monkeypatch, outcome, rollback_rc=0, env="1"):
    """실제 적용된 조치(가짜 kubectl, RCA_EXECUTE=1)에 검증 카드를 보낸다. rollback_rc 는 롤백 명령의 반환코드."""
    from tests.test_actuator import fake_deployment
    ran = fake_deployment(monkeypatch)                                             # get -o json → 2Gi, 나머지 returncode 0
    real_run = server.actuator.subprocess.run

    def run_(args, **kw):
        if "--limits=memory=2Gi" in args:                                          # 롤백 명령만 rollback_rc
            ran.append(args)
            return server.actuator.subprocess.CompletedProcess(args, rollback_rc, "deployment.apps/ts-order-service resource requirements updated" if rollback_rc == 0 else "", "" if rollback_rc == 0 else "Error from server (Forbidden): cannot patch")
        return real_run(args, **kw)

    monkeypatch.setattr(server.actuator.subprocess, "run", run_)
    monkeypatch.setenv("RCA_EXECUTE", "1")

    async def then(inc_id):
        inc = server.store.incidents[inc_id]
        assert inc.actions[0]["executed"]["ok"] is True                           # 실제 적용됨
        if env != "1":
            monkeypatch.delenv("RCA_EXECUTE")
        return server.report_verification(verification_card(inc_id, outcome))

    res, ver_res, calls = _flow(monkeypatch, [log_prediction(), metric_prediction()], then)
    return res[0]["incident_id"], ver_res, calls, ran


def test_outcome_minus_one_rolls_back_and_closes_rolled_back(monkeypatch, capsys):
    inc_id, ver_res, calls, ran = _executed_flow(monkeypatch, -1)
    inc = server.get_incident(incident_id=inc_id)
    assert ver_res["accepted"] is True
    assert inc["status"] == "rolled_back" and inc["note"] is None and inc["closed_at"] is not None and inc["outcome"] == -1
    a = inc["actions"][0]
    assert a["rolled_back"]["ok"] is True and a["rolled_back"]["at"]
    assert a["rolled_back"]["command"] == "kubectl set resources deployment/ts-order-service --limits=memory=2Gi -n default"
    assert " ".join(ran[-1]) == a["rolled_back"]["command"]                       # 롤백이 마지막 kubectl
    se = [a for ag, t, a in calls if (ag, t) == ("knowledge", "store_evaluation")]
    assert len(se) == 1 and se[0]["outcome"] == -1 and se[0]["resolved_at"] == inc["closed_at"]
    assert inc["evaluation"] == {"accepted": True, "knowledge_id": "KN-0032"}
    assert server.store.incidents[inc_id].verification_timer is None


def test_rollback_failure_escalates(monkeypatch, capsys):
    inc_id, _, calls, _ = _executed_flow(monkeypatch, -1, rollback_rc=1)
    inc = server.get_incident(incident_id=inc_id)
    assert inc["status"] == "escalated" and inc["note"].startswith("롤백 실패: ") and "Forbidden" in inc["note"]
    assert inc["closed_at"] is not None and inc["actions"][0]["rolled_back"]["ok"] is False
    assert any((ag, t) == ("knowledge", "store_evaluation") for ag, t, _ in calls)


def test_outcome_minus_one_without_execute_env_is_manual_rollback(monkeypatch, capsys):
    """조치는 적용됐지만 검증 시점에 RCA_EXECUTE 가 꺼져 있으면 롤백을 돌리지 않는다 — 수동 롤백 escalated."""
    inc_id, _, _, ran = _executed_flow(monkeypatch, -1, env="")
    inc = server.get_incident(incident_id=inc_id)
    assert inc["status"] == "escalated" and inc["note"] == "악화 — 수동 롤백 필요" and inc["actions"][0]["rolled_back"] is None
    assert not any("--limits=memory=2Gi" in a for a in ran)


def test_outcome_plus_one_after_execute_resolves_without_rollback(monkeypatch, capsys):
    inc_id, _, _, ran = _executed_flow(monkeypatch, 1)
    inc = server.get_incident(incident_id=inc_id)
    assert inc["status"] == "resolved" and inc["actions"][0]["rolled_back"] is None
    assert not any("--limits=memory=2Gi" in a for a in ran)


def test_outcome_minus_one_dry_run_only_is_manual_rollback(monkeypatch, capsys):
    """kubectl 없음(dry-run 까지) 이면 RCA_EXECUTE=1 이어도 적용된 게 없으니 롤백 없이 escalated."""
    monkeypatch.setenv("RCA_EXECUTE", "1")

    async def then(inc_id):
        assert server.store.incidents[inc_id].actions[0]["executed"] is None
        return server.report_verification(verification_card(inc_id, -1))

    res, _, _ = _flow(monkeypatch, [log_prediction(), metric_prediction()], then)
    inc = server.get_incident(incident_id=res[0]["incident_id"])
    assert inc["status"] == "escalated" and inc["note"] == "악화 — 수동 롤백 필요"
