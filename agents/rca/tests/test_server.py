"""서버를 띄우지 않고 도구 함수를 직접 호출한다."""
import asyncio

import pytest

from rca import server

from tests.cards import log_detection, log_prediction, metric_prediction, trace_detection
from tests.test_evidence import mock_tool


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


async def drain(decision="reject"):
    """뒤에서 도는 태스크(_tasks)가 다 끝날 때까지. 승인 대기(awaiting_approval)에 걸린 장애가 있으면 decision 으로 답하고 또 기다린다 —
    memory_leak 의 첫 후보 A11 은 schema_changed 를 몰라 늘 require_approval 이라, 기본 reject 로 다음 후보 A3(auto) 경로를 본다.
    decision=None 이면 승인 대기 상태 그대로 둔다."""
    while True:
        while server._tasks:
            await asyncio.gather(*list(server._tasks))
        waiting = [i for i in server.store.incidents.values() if i.status == "awaiting_approval" and i.pending_approval]
        if not waiting or decision is None:
            return
        for inc in waiting:
            server.approve_action(inc.incident_id, inc.pending_approval["action_id"], decision, approver="test")


def _run_cards(monkeypatch, *cards, decision="reject"):
    """이벤트 루프 안에서 카드를 보내고 뒤에서 도는 진단이 끝날 때까지 기다린다. 에이전트는 mock fixture."""
    from common.mocks.mock_server import MockServer
    from rca import clients
    calls = []

    async def acall(agent, tool, timeout_s=5, **args):
        calls.append((agent, tool))
        await asyncio.sleep(0)
        return await mock_tool(agent, tool, args)

    monkeypatch.setattr(clients, "acall", acall)

    async def main():
        res = []
        for c in cards:
            res.append(server.report_evidence(c))
            await asyncio.sleep(0)              # 진단이 첫 도구 호출까지 가게 — 다음 카드는 실행 중에 도착
        await drain(decision)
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


def test_l1_no_candidate_waits_then_l2_card_reruns_to_verifying(monkeypatch, capsys):
    """Metric 예측 카드가 horizon 15분(L1)으로 오고 L1 에서 낼 조치가 없으면 diagnosing 으로 기다린다.
    그 뒤 horizon 10분(L2) 카드가 붙어 단계가 오르면 "단계 오르면 다시 돈다" 경로로 run 이 다시 돌아 verifying."""
    from common.mocks.mock_server import MockServer
    from rca import clients
    calls = []

    async def acall(agent, tool, timeout_s=5, **args):
        calls.append((agent, tool))
        await asyncio.sleep(0)
        return await mock_tool(agent, tool, args)

    monkeypatch.setattr(clients, "acall", acall)
    from tests.test_pipeline import no_level_1_actions
    no_level_1_actions(monkeypatch)                  # L1 에 낼 조치가 없는 원인처럼 (memory_leak 은 A3 가 L1 부터)
    l1 = metric_prediction(msg_id="met-l1-h15", horizon_min=15)
    l2 = metric_prediction(msg_id="met-l2-h10", horizon_min=10)

    async def main():
        first = server.report_evidence(l1)
        await drain()
        inc = server.store.incidents[first["incident_id"]]
        assert first["level"] == 1 and first["attached"] is False
        assert inc.status == "diagnosing" and inc.cause == "memory_leak" and inc.actions == []
        assert inc.note.startswith("조치 가능 단계 대기") and all(a.get("excluded") for a in inc.action_plan)
        assert calls.count(("knowledge", "search_cases")) == 1 and calls.count(("metric", "start_verification")) == 0
        second = server.report_evidence(l2)
        assert second["attached"] is True and second["level"] == 2 and inc.pipeline_running is True
        await drain()
        return first, inc

    first, inc = asyncio.run(main())
    assert inc.level == 2 and inc.status == "verifying" and inc.actions[0]["action_id"] == "A3"
    assert inc.note is None and [a["action_id"] for a in inc.action_plan if "score" in a] == ["A11", "A3"]
    assert calls.count(("knowledge", "search_cases")) == 2 and calls.count(("metric", "start_verification")) == 1
    out = capsys.readouterr().out
    assert f"{first['incident_id']} 카드 수신 metric prediction ts-order-service msg_id=met-l1-h15 level=1 status=received new" in out
    assert f"{first['incident_id']} 카드 수신 metric prediction ts-order-service msg_id=met-l2-h10 level=2 status=diagnosing attached" in out
    assert f"{first['incident_id']} start_verification 보냄 action=A3 t0=" in out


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


def _flow(monkeypatch, cards, then, decision="reject"):
    """카드를 보내 파이프라인이 끝난 뒤(승인 대기는 decision 으로 답함) `await then(inc_id)` 를 돌리고 뒤처리(_tasks)까지 기다린다.
    에이전트는 mock fixture."""
    from common.mocks.mock_server import MockServer
    from rca import clients
    calls = []

    async def acall(agent, tool, timeout_s=5, **args):
        calls.append((agent, tool, args))
        await asyncio.sleep(0)
        return await mock_tool(agent, tool, args)

    monkeypatch.setattr(clients, "acall", acall)

    async def main():
        res = [server.report_evidence(c) for c in cards]
        await drain(decision)
        out = await then(res[0]["incident_id"])
        await drain(decision)
        return res, out

    (res, out), _ = asyncio.run(main()), None
    return res, out, calls


def test_outcome_plus_one_resolves_and_stores_evaluation(monkeypatch, capsys):
    """실제 실행된 조치(가짜 kubectl, RCA_EXECUTE=1) + 검증 +1 → resolved, 보상·점수표 갱신, store_evaluation executed true.
    (11/30) dry-run 까지만인 장애는 +1 이어도 resolved 가 아니다 — 아래 test_dry_run_verification_closes_escalated_without_learning."""
    from rca import planner
    from tests.test_actuator import fake_deployment
    fake_deployment(monkeypatch)
    monkeypatch.setenv("RCA_EXECUTE", "1")
    monkeypatch.setenv("RCA_KUBE_CONTEXT", "kind-aiops")

    async def then(inc_id):
        before = planner.default().cell("memory_leak", 2)["A3"]
        res = server.report_verification(verification_card(inc_id, 1, side_effect=["pod 재시작 1회"]))
        return before, res

    res, (before, ver_res), calls = _flow(monkeypatch, [log_prediction(), metric_prediction()], then)
    inc_id = res[0]["incident_id"]
    inc = server.get_incident(incident_id=inc_id)
    assert ver_res["accepted"] is True and "note" not in ver_res
    assert inc["actions"][0]["executed"]["ok"] is True                                          # 실제 적용됨
    assert inc["status"] == "resolved" and inc["closed_at"] is not None and inc["note"] is None and inc["outcome"] == 1
    assert server.store.incidents[inc_id].verification_timer is None

    # knowledge.store_evaluation: 필수 7 + symptom + executed (SPEC 3절)
    se = [a for ag, t, a in calls if (ag, t) == ("knowledge", "store_evaluation")]
    assert len(se) == 1
    args = se[0]
    required = {"incident_id", "service", "opened_at", "resolved_at", "cause", "action_id", "outcome"}
    assert required <= set(args) and all(args[k] is not None for k in required)
    assert args["executed"] is True
    assert args["incident_id"] == inc_id and args["cause"] == "memory_leak" and args["action_id"] == "A3"
    assert args["outcome"] == 1 and args["resolved_at"] == inc["closed_at"] and args["opened_at"] == inc["opened_at"]
    query = [a for ag, t, a in calls if (ag, t) == ("knowledge", "search_cases")][-1]["query"]
    assert args["symptom"] == query == inc["symptom"] and query
    assert args["recovery_s"] == 95 and args["confidence"] == inc["confidence"] and args["status"] == "resolved"
    assert "resource_shortage" in args["refuted_causes"] and all(isinstance(c, str) for c in args["refuted_causes"])
    # 보상 공식 (SPEC 9절): Δlat (820−500)/820 (after 210 은 정상 기준 500 으로 올림, #75) · ΔSLO 없음 0 · A3 cost 0.2 · disruption 0.3 + side_effect 1개 × 0.2
    # · 95/120 · 예측으로 열려 L2 → pro 1
    w = planner.load_policy()["reward"]
    lat = (820 - max(210, w["normal_p99_ms"])) / 820
    expect = round(w["w_lat"] * lat - w["w_res"] * 0.2 - w["w_dis"] * 0.5 - w["w_rec"] * 95 / 120 + w["w_pro"] * 1, 4)
    assert expect == pytest.approx(0.218, abs=1e-3)
    assert args["actions"] == [{"action_id": "A3", "t0": inc["actions"][0]["t0"], "outcome": 1, "reward": expect,
                                "side_effect": ["pod 재시작 1회"]}]                 # 검증 카드 값 그대로
    assert inc["actions"][0]["reward"]["reward"] == expect and inc["actions"][0]["reward"]["terms"]["dis"] == -0.5
    assert {"source", "evidence_id", "usage"} <= set(args["evidence_refs"][0]) and len(args["evidence_refs"]) >= 3
    assert inc["evaluation"] == {"accepted": True, "knowledge_id": "KN-0032"}       # mock 응답
    assert inc["max_level"] == 2 and inc["opened_by"] == "prediction"

    # 점수표: score = (1-α)·0.6 + α·reward. 로그에 항별 값
    alpha = planner.load_policy()["alpha"]
    assert before == 0.6
    assert planner.default().cell("memory_leak", 2)["A3"] == round((1 - alpha) * 0.6 + alpha * expect, 4)
    out = capsys.readouterr().out
    assert "검증 before/after p99_ms 820 → 210 · error_rate 없음 → 없음" in out                 # (#75) 보상 재료 로그
    assert "점수표 memory_leak/L2/A3 outcome=+1 reward=+0.22 (slo +0.00 lat +0.39 res -0.20 dis -0.50 rec -0.79 pro +1)" in out
    assert "store_evaluation 보냄 status=resolved executed=true" in out and "Knowledge 저장 됨" in out


def test_next_card_after_close_opens_new_incident(monkeypatch, capsys):
    """실제 실행된 조치가 +1 로 resolved 닫힌 뒤 같은 서비스 카드는 새 INC. (dry-run 은 닫히지 않아 붙는다 — 아래 dry-run 테스트)"""
    from tests.test_actuator import fake_deployment
    fake_deployment(monkeypatch)
    monkeypatch.setenv("RCA_EXECUTE", "1")
    monkeypatch.setenv("RCA_KUBE_CONTEXT", "kind-aiops")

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
    """실제 실행된 조치(검증 시점엔 RCA_EXECUTE 꺼짐 → −1 도 롤백 없이): 0·−1 은 escalated + 보상·점수표 갱신 + store_evaluation executed true."""
    from rca import planner
    inc_id, ver_res, calls, _ = _executed_flow(monkeypatch, outcome, env="")
    inc = server.get_incident(incident_id=inc_id)
    assert ver_res["accepted"] is True
    assert inc["status"] == "escalated" and inc["note"] == note and inc["closed_at"] is not None
    assert inc["outcome"] == outcome
    se = [a for ag, t, a in calls if (ag, t) == ("knowledge", "store_evaluation")]
    assert len(se) == 1 and se[0]["outcome"] == outcome and se[0]["actions"][0]["side_effect"] is False
    assert se[0]["status"] == "escalated" and se[0]["executed"] is True
    # 보상: 0 → 비용 항만 (음수) · −1 → −1 고정 (SPEC 9절)
    w = planner.load_policy()["reward"]
    expect = -1.0 if outcome == -1 else round(-w["w_res"] * 0.2 - w["w_dis"] * 0.3 - w["w_rec"] * 95 / 120, 4)
    assert se[0]["actions"][0]["reward"] == expect and expect < 0
    alpha = planner.load_policy()["alpha"]
    assert planner.default().cell("memory_leak", 2)["A3"] == round((1 - alpha) * 0.6 + alpha * expect, 4)


# ---- (11/30, #51 · PR #58 리뷰) 실제 실행이 아니면(dry-run 까지) 검증 카드로 닫지 않는다 — outcome 과 무관하게 열린 escalated(닫기 타이머·닫기 전 확인), 점수표·store_evaluation 없음 ----
def _score_files():
    from rca import planner
    return (planner.default().cell("memory_leak", 2)["A3"], (planner.DATA_DIR / "score_history.jsonl").exists())


def _store_calls(calls):
    return [a for ag, t, a in calls if (ag, t) == ("knowledge", "store_evaluation")]


def _mock_agents(monkeypatch):
    """에이전트 4개를 mock fixture 로 (_flow 와 같게). 호출 목록을 돌려준다."""
    from common.mocks.mock_server import MockServer
    from rca import clients
    calls = []

    async def acall(agent, tool, timeout_s=5, **args):
        calls.append((agent, tool, args))
        await asyncio.sleep(0)
        return await mock_tool(agent, tool, args)

    monkeypatch.setattr(clients, "acall", acall)
    return calls


@pytest.mark.parametrize("outcome", [1, 0, -1])
def test_dry_run_verification_keeps_open_escalated_without_learning(monkeypatch, capsys, outcome):
    """11/29 서버(RCA_EXECUTE 없음): A3 dry-run 인데 +1 로 resolved·점수표 갱신·Knowledge validated 저장 → 틀린 기록.
    이제 outcome 과 무관하게 **열린** escalated(참고) — closed_at 없음, 점수표·score_history 그대로, store_evaluation 안 보냄(evaluation null).
    닫는 것은 escalated_close_s 타이머(+ 닫기 전 확인) — 닫힌 뒤에도 store_evaluation 없음. 그 사이 같은 서비스 카드는 붙는다 (새 INC 아님)."""
    from rca import pipeline
    real = pipeline.load_policy
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real(), "escalated_close_s": 0.8, **NO_RECHECK})   # 열림 확인은 파이프라인 시간만큼 여유가 준다 — 0.5초는 남게
    calls = _mock_agents(monkeypatch)

    async def main():
        res = [server.report_evidence(c) for c in (log_prediction(), metric_prediction())]
        await drain()
        inc_id = res[0]["incident_id"]
        before = _score_files()
        inc = server.store.incidents[inc_id]
        assert inc.actions[0]["executed"] is None and inc.verification_timer is not None        # dry-run 까지, 검증 대기 중
        ver = server.report_verification(verification_card(inc_id, outcome))
        await drain()
        open_view = server.get_incident(incident_id=inc_id)
        assert inc.verification_timer is None and inc.escalate_timer is not None                 # 검증 타이머 취소, 닫기 타이머 걸림
        attached = server.report_evidence(trace_detection())                                     # 열려 있어 붙는다 (닫기 타이머 다시)
        await drain()
        await asyncio.sleep(1.3)                                                                 # 카드 뒤 기한 0.8 + 여유 0.5
        return inc_id, before, ver, open_view, attached

    inc_id, (score_before, history_before), ver, open_view, attached = asyncio.run(main())
    inc = server.get_incident(incident_id=inc_id)
    assert ver["accepted"] is True and "note" not in ver
    assert open_view["status"] == "escalated" and open_view["closed_at"] is None and open_view["outcome"] == outcome
    assert open_view["note"] == f"dry-run 까지만 — 실제 적용 안 됨. 검증 결과({outcome:+d})는 참고. 조치 A3 확인 필요"
    assert attached["attached"] is True and attached["incident_id"] == inc_id
    assert inc["status"] == "escalated" and inc["closed_at"] is not None and inc["note"] == open_view["note"]   # 타이머로 닫힘, note 그대로
    assert "reward" not in inc["actions"][0] and inc["actions"][0]["rolled_back"] is None and inc["evaluation"] is None
    assert _score_files() == (score_before, history_before) == (0.6, False)                     # 점수표·score_history 그대로
    assert _store_calls(calls) == []
    out = capsys.readouterr().out
    assert f"{inc_id} escalated: dry-run 까지만" in out and f"{inc_id} 검증 outcome {outcome:+d} 는 참고 — 실제 실행 아님, 열린 escalated" in out
    assert f"{inc_id} store_evaluation 안 보냄 — 실제 실행 아님" in out and "store_evaluation 보냄" not in out
    assert "점수표 memory_leak" not in out and f"{inc_id} escalated 닫음 (마지막 카드 뒤 0.8초 경과" in out


def test_dry_run_escalated_goes_through_close_recheck(monkeypatch, capsys):
    """dry-run 검증 뒤의 열린 escalated 도 닫기 전 확인을 탄다 — mock Trace 가 EV-12 를 주면 "닫기 보류"."""
    from rca import pipeline
    real = pipeline.load_policy
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real(), "escalated_close_s": 0.1})

    async def then(inc_id):
        server.report_verification(verification_card(inc_id, 1))
        await asyncio.sleep(0.6)                                                                 # 기한 0.1 + 여유 0.5
        return server.get_incident(incident_id=inc_id)

    res, view, _ = _flow(monkeypatch, [log_prediction(), metric_prediction()], then)
    assert view["status"] == "escalated" and view["closed_at"] is None
    out = capsys.readouterr().out
    assert "닫기 보류 — 아직 이상: trace 최근 300초 증거 EV-12" in out and "escalated 닫음" not in out


def test_dry_run_with_assumed_values_note_shows_reason(monkeypatch, capsys):
    """RCA_EXECUTE=1 인데 가정값 때문에 안 돌린 경우(executed {ok: null, reason}) 도 실제 실행이 아니다 — note 에 그 이유, 열린 채."""
    monkeypatch.setenv("RCA_EXECUTE", "1")
    monkeypatch.setenv("RCA_KUBE_CONTEXT", "kind-aiops")

    async def then(inc_id):
        return server.report_verification(verification_card(inc_id, 1))

    res, _, calls = _flow(monkeypatch, [log_prediction(), metric_prediction()], then)
    inc = server.get_incident(incident_id=res[0]["incident_id"])
    assert inc["status"] == "escalated" and inc["closed_at"] is None and inc["actions"][0]["executed"]["ok"] is None
    assert inc["note"] == ("dry-run 까지만 — 실제 적용 안 됨(가정값 있음 — 실행 안 함: replicas, cpu_limit_cores, memory_limit). "
                           "검증 결과(+1)는 참고. 조치 A3 확인 필요")
    assert _store_calls(calls) == []


def test_revised_card_on_dry_run_incident_only_updates_outcome_and_note(monkeypatch, capsys):
    """dry-run 장애의 정정 카드: 열려 있으면(타이머 대기) 닫지 않고 outcome·note 만, 타이머로 닫힌 뒤면 닫힌 채로 outcome·note 만.
    점수표·store_evaluation 은 끝까지 없다. (CI 3.11 에서 깨졌던 '두 closed_at 이 다르다' 단정은 쓰지 않는다 — 닫힌 시각은 그대로여야 한다)"""
    from rca import pipeline
    real = pipeline.load_policy
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real(), "escalated_close_s": 0.8, **NO_RECHECK})   # 열린 채 확인에 파이프라인 시간을 빼고도 0.5초 남게
    calls = _mock_agents(monkeypatch)

    async def main():
        res = [server.report_evidence(c) for c in (log_prediction(), metric_prediction())]
        await drain()
        inc_id = res[0]["incident_id"]
        inc = server.store.incidents[inc_id]
        server.report_verification(verification_card(inc_id, 0))
        await drain()
        timer = inc.escalate_timer
        r_plus = server.report_verification(verification_card(inc_id, 1, msg_id="met-ver-2", revised=True))     # 열린 채
        await drain()
        open_view = server.get_incident(incident_id=inc_id)
        assert inc.escalate_timer is timer and inc.is_open                                       # 타이머 그대로, 닫지 않음
        plain = server.report_verification(verification_card(inc_id, 0, msg_id="met-ver-2b"))        # 정정 아닌 두 번째 카드 — 기록만
        await asyncio.sleep(1.3)                                                                 # 타이머로 닫힘 (기한 0.8 + 여유 0.5)
        closed_at = inc.closed_at
        r_minus = server.report_verification(verification_card(inc_id, -1, msg_id="met-ver-3", revised=True))   # 닫힌 뒤
        await drain()
        late = server.report_verification(verification_card(inc_id, 1, msg_id="met-ver-4"))
        return inc_id, open_view, plain, r_plus, r_minus, late, closed_at

    inc_id, open_view, plain, r_plus, r_minus, late, closed_at = asyncio.run(main())
    inc = server.get_incident(incident_id=inc_id)
    assert r_plus["note"] == "revised (dry-run 참고 — outcome +1, 열림 그대로)"
    assert open_view["status"] == "escalated" and open_view["closed_at"] is None and open_view["outcome"] == 1
    assert open_view["note"] == "정정 — dry-run 까지만 — 실제 적용 안 됨. 검증 결과(+1)는 참고. 조치 A3 확인 필요"
    assert plain["note"] == "already_escalated (escalated, dry-run 참고)"
    assert r_minus["note"] == "revised (dry-run 참고 — outcome -1, 닫힘 그대로)"
    assert late["note"] == "already_closed (escalated, dry-run 참고)"
    assert inc["status"] == "escalated" and inc["outcome"] == -1 and server.store.incidents[inc_id].closed_at == closed_at
    assert inc["note"] == "정정 — dry-run 까지만 — 실제 적용 안 됨. 검증 결과(-1)는 참고. 조치 A3 확인 필요"
    assert inc["actions"][0]["rolled_back"] is None and "reward" not in inc["actions"][0] and inc["evaluation"] is None
    assert _score_files() == (0.6, False) and len(server.store.incidents[inc_id].verifications) == 5 and _store_calls(calls) == []
    out = capsys.readouterr().out
    assert "store_evaluation 보냄" not in out and out.count("정정 카드 (revised") == 2 and "outcome·note 만 고친다" in out


def test_store_evaluation_failure_keeps_incident_closed(monkeypatch, capsys):
    from rca import clients
    from tests.test_actuator import fake_deployment
    fake_deployment(monkeypatch)                                                   # 실제 실행 경로 — dry-run 은 store_evaluation 자체를 안 보낸다
    monkeypatch.setenv("RCA_EXECUTE", "1")
    monkeypatch.setenv("RCA_KUBE_CONTEXT", "kind-aiops")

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
        await asyncio.sleep(0.6)                                                   # 기한 0.1 + 여유 0.5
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
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real(), "verification_timeout_s": 0.5})   # 카드는 기한 0.5초 전에 온다

    async def then(inc_id):
        res = server.report_verification(verification_card(inc_id, 1))
        await asyncio.sleep(1.0)                                                   # 타이머가 살아 있었다면 여기서 escalated 로 덮었을 것 (기한 0.5 + 여유 0.5)
        return res

    res, _, _ = _flow(monkeypatch, [log_prediction(), metric_prediction()], then)
    inc = server.get_incident(incident_id=res[0]["incident_id"])
    assert inc["status"] == "escalated" and inc["note"].startswith("dry-run 까지만")          # 타이머가 살아 있었다면 "검증 응답 없음" 으로 덮였을 것
    assert inc["closed_at"] is None and server.store.incidents[res[0]["incident_id"]].verification_timer is None   # 열린 escalated, 검증 타이머 취소


# ---- outcome −1 + RCA_EXECUTE=1: 롤백 실행 → rolled_back ----
def _executed_flow(monkeypatch, outcome, rollback_rc=0, env="1", drop_context=False):
    """실제 적용된 조치(가짜 kubectl, RCA_EXECUTE=1 + RCA_KUBE_CONTEXT)에 검증 카드를 보낸다. rollback_rc 는 롤백 명령의 반환코드.
    env != "1" 이면 검증 전에 RCA_EXECUTE 를, drop_context 면 RCA_KUBE_CONTEXT 를 지운다 (#59 — 롤백도 거부)."""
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
    monkeypatch.setenv("RCA_KUBE_CONTEXT", "kind-aiops")

    async def then(inc_id):
        inc = server.store.incidents[inc_id]
        assert inc.actions[0]["executed"]["ok"] is True                           # 실제 적용됨
        if env != "1":
            monkeypatch.delenv("RCA_EXECUTE")
        if drop_context:
            monkeypatch.delenv("RCA_KUBE_CONTEXT")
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
    assert a["rolled_back"]["command"] == "kubectl set resources deployment/ts-order-service --limits=memory=2Gi -n default --context kind-aiops"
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


def test_outcome_minus_one_without_kube_context_is_manual_rollback(monkeypatch, capsys):
    """(#59) 조치는 적용됐지만 검증 시점에 RCA_KUBE_CONTEXT 가 없으면(어느 클러스터인지 못 박지 못함) 롤백을 돌리지 않는다 — 수동 롤백 escalated + 로그."""
    inc_id, _, calls, ran = _executed_flow(monkeypatch, -1, drop_context=True)
    inc = server.get_incident(incident_id=inc_id)
    assert inc["status"] == "escalated" and inc["note"] == "악화 — 수동 롤백 필요" and inc["actions"][0]["rolled_back"] is None
    assert inc["closed_at"] is not None and not any("--limits=memory=2Gi" in a for a in ran)
    assert any((ag, t) == ("knowledge", "store_evaluation") for ag, t, _ in calls)                # 실제 실행된 장애라 평가는 보낸다
    assert f"{inc_id} 롤백 거부 (RCA_KUBE_CONTEXT 없음 — 실제 실행 거부) — 수동 롤백 필요: kubectl set resources" in capsys.readouterr().out


# ---- (12/01, #62) 롤아웃 대기 중: status executing, 같은 서비스 카드는 붙기만, 다른 장애는 막히지 않는다 ----
def test_rollout_wait_keeps_executing_and_does_not_block_other_incidents(monkeypatch, capsys):
    from tests.test_pipeline import fake_rollout
    ran, done_at = fake_rollout(monkeypatch, delay=0.6)                                          # order 의 rollout status 만 0.6초 걸린다
    monkeypatch.setenv("RCA_EXECUTE", "1")
    monkeypatch.setenv("RCA_KUBE_CONTEXT", "kind-aiops")
    auth = dict(service="ts-auth-service")
    auth_cards = [log_prediction(msg_id="log-auth", **auth), metric_prediction(msg_id="met-auth", **auth)]

    calls = _mock_agents(monkeypatch)

    async def wait_until(pred, n=200):
        for _ in range(n):
            if pred():
                return True
            await asyncio.sleep(0.01)
        return False

    async def main():
        res = [server.report_evidence(c) for c in (log_prediction(), metric_prediction())]
        order_id = res[0]["incident_id"]
        order = server.store.incidents[order_id]
        # recommend 모드: A11 은 추천만, A3(auto) 가 바로 실행 → order 가 rollout 대기(executing, executed 찍힘)에 들어갈 때까지
        assert await wait_until(lambda: order.status == "executing" and order.actions and order.actions[0]["executed"])
        assert order.actions[0]["executed"]["ok"] is True and order.actions[0]["rollout"] is None
        attached = server.report_evidence(trace_detection(msg_id="tr-during-rollout"))              # 같은 서비스 카드 → 붙기만
        assert attached["attached"] is True and attached["incident_id"] == order_id and order.status == "executing"
        for c in auth_cards:                                                                      # 다른 서비스 장애는 그동안 진행한다
            server.report_evidence(c)
            await asyncio.sleep(0)
        auth_id = server.store.open_for("ts-auth-service").incident_id
        assert await wait_until(lambda: server.store.incidents[auth_id].status == "verifying")       # auth 의 rollout status 는 바로 끝난다
        auth_status, order_status = server.store.incidents[auth_id].status, order.status
        await drain()                                                                             # order 의 rollout 끝
        return res, attached, auth_id, auth_status, order_status

    res, attached, auth_id, auth_status, order_status = asyncio.run(main())
    order_id = res[0]["incident_id"]
    order, auth = server.get_incident(incident_id=order_id), server.get_incident(incident_id=auth_id)
    assert order_status == "executing" and auth_status == "verifying"                            # order 가 기다리는 동안 auth 는 끝까지 갔다
    assert order["status"] == "verifying" and order["actions"][0]["rollout"]["ok"] is True and order["actions"][0]["rollout"]["waited_s"] >= 0.6
    assert auth["status"] == "verifying" and auth["actions"][0]["action_id"] == "A3"
    assert len(order["actions"]) == 1 and [c.msg_id for c in server.store.incidents[order_id].cards][-1] == "tr-during-rollout"
    sv = [a for ag, t, a in calls if (ag, t) == ("metric", "start_verification")]
    assert {a["service"] for a in sv} == {"ts-order-service", "ts-auth-service"} and len(sv) == 2
    out = capsys.readouterr().out
    assert f"{order_id} 카드 수신 trace detection ts-order-service msg_id=tr-during-rollout level=2 status=executing attached" in out
    assert f"{order_id} rollout status 대기 A3 deployment/ts-order-service (최대 600초)" in out and f"{order_id} rollout 완료 A3" in out


def test_outcome_plus_one_after_execute_resolves_without_rollback(monkeypatch, capsys):
    inc_id, _, _, ran = _executed_flow(monkeypatch, 1)
    inc = server.get_incident(incident_id=inc_id)
    assert inc["status"] == "resolved" and inc["actions"][0]["rolled_back"] is None
    assert not any("--limits=memory=2Gi" in a for a in ran)


# ---- 닫힌 장애에 revised: true 검증 카드 (Metric 의 정정) ----
def _revised_flow(monkeypatch, first, revised, env="1"):
    """실제 적용된 조치(가짜 kubectl, RCA_EXECUTE=1)에 검증 카드 first 로 닫은 뒤, 뒤처리까지 끝나고 revised 카드를 보낸다."""
    from tests.test_actuator import fake_deployment
    ran = fake_deployment(monkeypatch)
    monkeypatch.setenv("RCA_EXECUTE", "1")
    monkeypatch.setenv("RCA_KUBE_CONTEXT", "kind-aiops")

    async def then(inc_id):
        inc = server.store.incidents[inc_id]
        assert inc.actions[0]["executed"]["ok"] is True
        r1 = server.report_verification(verification_card(inc_id, first))
        while server._tasks:
            await asyncio.gather(*list(server._tasks))
        closed_at = server.get_incident(incident_id=inc_id)["closed_at"]
        assert closed_at is not None
        if env != "1":
            monkeypatch.delenv("RCA_EXECUTE")
        r2 = server.report_verification(verification_card(inc_id, revised, msg_id="met-ver-2", revised=True))
        return r1, r2, closed_at

    res, (r1, r2, closed_at), calls = _flow(monkeypatch, [log_prediction(), metric_prediction()], then)
    se = [a for ag, t, a in calls if (ag, t) == ("knowledge", "store_evaluation")]
    return res[0]["incident_id"], r1, r2, closed_at, se, ran


def formula_reward(outcome, side_effects=0):
    """verification_card 기본값(p99 820→210, decided_at_s 95, max_wait_s 120, A3 cost 0.2 disruption 0.3, 예측으로 열려 pro 1)의 보상 공식 값."""
    from rca import planner
    w = planner.load_policy()["reward"]
    if outcome == -1:
        return -1.0
    cost = -w["w_res"] * 0.2 - w["w_dis"] * min(1.0, 0.3 + side_effects * w["side_effect_penalty"]) - w["w_rec"] * 95 / 120
    lat = (820 - max(210, w["normal_p99_ms"])) / 820                 # (#75) after 210 은 정상 기준 500 으로 올려 (820−500)/820
    return round(cost, 4) if outcome == 0 else round(cost + w["w_lat"] * lat + w["w_pro"] * 1, 4)


def test_revised_minus_one_after_resolved_rolls_back_and_corrects(monkeypatch, capsys):
    """resolved(+1) 로 닫힌 뒤 revised −1: 실행됐으니 롤백 → rolled_back, store_evaluation 같은 incident_id 로 재전송, 점수표 정정."""
    from rca import planner
    inc_id, r1, r2, closed_at, se, ran = _revised_flow(monkeypatch, 1, -1)
    inc = server.get_incident(incident_id=inc_id)
    assert r1["accepted"] is True and "note" not in r1
    assert r2["accepted"] is True and r2["note"] == "revised (resolved → rolling back)"
    assert inc["status"] == "rolled_back" and inc["outcome"] == -1 and inc["note"] is None
    assert inc["closed_at"] is not None and inc["closed_at"] >= closed_at                  # 다시 닫힘 (같은 밀리초일 수 있어 != 는 안 쓴다)
    a = inc["actions"][0]
    assert a["rolled_back"]["ok"] is True and " ".join(ran[-1]) == a["rolled_back"]["command"]
    assert [s["incident_id"] for s in se] == [inc_id, inc_id]                             # 같은 incident_id 로 두 번 (upsert)
    assert [s["outcome"] for s in se] == [1, -1] and [s["status"] for s in se] == ["resolved", "rolled_back"]
    assert se[1]["resolved_at"] == inc["closed_at"]
    # 정정 때도 보상 공식으로 다시 계산: 첫 카드 +1 은 식 값, revised −1 은 −1 고정 (SPEC 9절)
    assert [s["actions"][0]["reward"] for s in se] == [formula_reward(1), -1.0]
    assert inc["actions"][0]["reward"]["reward"] == -1.0                                 # actions[0].reward 도 정정값으로 덮임
    alpha = planner.load_policy()["alpha"]
    after_plus = round((1 - alpha) * 0.6 + alpha * formula_reward(1), 4)
    assert planner.default().cell("memory_leak", 2)["A3"] == round((1 - alpha) * after_plus + alpha * -1, 4)   # 정정 reward −1 로 한 번 더


def test_revised_zero_after_resolved_escalates_with_correction_note(monkeypatch, capsys):
    from rca import planner
    inc_id, _, r2, closed_at, se, ran = _revised_flow(monkeypatch, 1, 0)
    inc = server.get_incident(incident_id=inc_id)
    assert r2["note"] == "revised (resolved → escalated)"
    assert inc["status"] == "escalated" and inc["note"] == "정정 — 조치 효과 없음" and inc["outcome"] == 0
    assert inc["closed_at"] is not None and inc["closed_at"] >= closed_at                  # 같은 밀리초일 수 있어 != 는 안 쓴다
    assert inc["actions"][0]["rolled_back"] is None and not any("--limits=memory=2Gi" in a for a in ran)   # 롤백 없음
    assert [s["outcome"] for s in se] == [1, 0] and se[1]["status"] == "escalated" and se[1]["incident_id"] == inc_id
    # 정정 0 의 reward 는 공식대로 비용 항만 (음수) — outcome 0 을 그대로 넣지 않는다
    expect0 = formula_reward(0)
    assert se[1]["actions"][0]["reward"] == expect0 and expect0 < 0
    assert inc["actions"][0]["reward"]["reward"] == expect0 and inc["actions"][0]["reward"]["terms"]["lat"] == 0
    alpha = planner.load_policy()["alpha"]
    after_plus = round((1 - alpha) * 0.6 + alpha * formula_reward(1), 4)
    assert planner.default().cell("memory_leak", 2)["A3"] == round((1 - alpha) * after_plus + alpha * expect0, 4)


def test_revised_plus_one_after_escalated_is_recorded_only(monkeypatch, capsys):
    inc_id, _, r2, closed_at, se, _ = _revised_flow(monkeypatch, 0, 1)
    inc = server.get_incident(incident_id=inc_id)
    assert r2["accepted"] is True and r2["note"] == "already_closed (escalated)"
    assert inc["status"] == "escalated" and inc["note"] == "조치 효과 없음 — 사람 확인" and inc["outcome"] == 0
    assert inc["closed_at"] == closed_at and len(se) == 1                                 # 상태·닫힌 시각 그대로, 재전송 없음
    assert len(server.store.incidents[inc_id].verifications) == 2                           # 기록만


def test_revised_minus_one_without_execute_env_is_manual_rollback_note(monkeypatch, capsys):
    """정정 −1 인데 RCA_EXECUTE 가 꺼져 있으면 롤백은 못 돌리고 정정 note 로 escalated."""
    inc_id, _, r2, _, se, ran = _revised_flow(monkeypatch, 1, -1, env="")
    inc = server.get_incident(incident_id=inc_id)
    assert r2["note"] == "revised (resolved → escalated)"
    assert inc["status"] == "escalated" and inc["note"] == "정정 — 악화, 수동 롤백 필요" and inc["outcome"] == -1
    assert not any("--limits=memory=2Gi" in a for a in ran) and [s["outcome"] for s in se] == [1, -1]


def test_revised_card_on_open_incident_is_normal_verification(monkeypatch, capsys):
    """열린(verifying) 장애에 revised: true 가 와도 보통 검증 카드처럼 닫는다."""
    async def then(inc_id):
        return server.report_verification(verification_card(inc_id, 1, revised=True))

    res, r, _ = _flow(monkeypatch, [log_prediction(), metric_prediction()], then)
    inc = server.get_incident(incident_id=res[0]["incident_id"])
    assert "note" not in r and inc["status"] == "escalated" and inc["note"].startswith("dry-run 까지만")   # dry-run → 열린 escalated(참고)
    assert inc["closed_at"] is None and inc["outcome"] == 1


# ---- 파이프라인 escalated 는 policy escalated_close_s 뒤 닫힘 → 같은 서비스 다음 카드는 새 INC ----
NO_RECHECK = {"escalated_recheck_window_s": None}     # mock Trace 는 늘 EV-12 를 돌려줘 닫기 전 확인이 "아직 이상" 으로 보류한다 — 확인은 test_pipeline 에서 따로


def test_pipeline_escalated_closes_after_timeout_then_new_incident(monkeypatch, capsys):
    from rca import pipeline
    real = pipeline.load_policy
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real(), "escalated_close_s": 0.8, **NO_RECHECK})   # early 카드가 붙을 때 파이프라인 시간을 빼고도 0.5초 남게
    ev17_only = [e for e in metric_prediction()["evidence"] if e["ev_code"] == "EV-17"]      # L2 인데 EV-05 없음 → 원인 없음

    async def then(inc_id):
        inc = server.store.incidents[inc_id]
        assert inc.status == "escalated" and inc.is_open and inc.note.startswith("원인 없음")
        early = server.report_evidence(trace_detection())                                  # 닫히기 전 → 붙음 (단계 그대로, 재실행 없음), 기한은 지금부터 0.8
        await asyncio.sleep(1.3)                                                           # 기한 0.8 + 여유 0.5
        nxt = server.report_evidence(metric_prediction(msg_id="met-second-wave", evidence=ev17_only))
        return early, nxt

    res, (early, nxt), calls = _flow(monkeypatch, [metric_prediction(evidence=ev17_only)], then)
    inc = server.get_incident(incident_id=res[0]["incident_id"])
    assert early["attached"] is True and early["incident_id"] == res[0]["incident_id"]
    assert inc["status"] == "escalated" and inc["closed_at"] is not None and inc["note"].startswith("원인 없음")   # note 유지
    assert inc["outcome"] is None and not any((ag, t) == ("knowledge", "store_evaluation") for ag, t, _ in calls)
    assert nxt["attached"] is False and nxt["incident_id"] != res[0]["incident_id"] and nxt["incident_id"].endswith("-002")


def test_level_1_unknown_cause_does_not_close_after_timeout(monkeypatch, capsys):
    from rca import pipeline
    real = pipeline.load_policy
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real(), "escalated_close_s": 0.1})

    async def then(inc_id):
        await asyncio.sleep(0.6)                                                           # escalated 였다면 닫혔을 기한 0.1 + 여유 0.5
        return server.report_evidence(trace_detection())

    res, nxt, _ = _flow(monkeypatch, [log_prediction()], then)
    inc = server.get_incident(incident_id=res[0]["incident_id"])
    assert inc["status"] == "diagnosing" and inc["closed_at"] is None and inc["note"] == "원인 불명 — 추가 증거 대기"
    assert nxt["attached"] is True                                                          # 여전히 열려 있어 붙는다


def test_outcome_minus_one_dry_run_only_is_manual_rollback(monkeypatch, capsys):
    """kubectl 없음(전부 가정값 → dry-run 까지) 이면 RCA_EXECUTE=1 이어도 적용된 게 없으니 롤백 없이 escalated."""
    monkeypatch.setenv("RCA_EXECUTE", "1")
    monkeypatch.setenv("RCA_KUBE_CONTEXT", "kind-aiops")

    async def then(inc_id):
        a = server.store.incidents[inc_id].actions[0]
        assert a["executed"]["ok"] is None and a["executed"]["reason"].startswith("가정값 있음") and a["rollback_command"] is None
        return server.report_verification(verification_card(inc_id, -1))

    res, _, _ = _flow(monkeypatch, [log_prediction(), metric_prediction()], then)
    inc = server.get_incident(incident_id=res[0]["incident_id"])
    assert inc["status"] == "escalated" and inc["closed_at"] is None                 # (11/30) 실제 실행이 아니므로 dry-run note, 열린 채
    assert inc["note"] == ("dry-run 까지만 — 실제 적용 안 됨(가정값 있음 — 실행 안 함: replicas, cpu_limit_cores, memory_limit). "
                           "검증 결과(-1)는 참고. 조치 A3 확인 필요")


# ---- 바인드 주소: RCA_HOST·RCA_PORT 환경변수, 없으면 127.0.0.1:8105 ----
def test_bind_defaults_to_localhost_without_env(monkeypatch):
    monkeypatch.delenv("RCA_HOST", raising=False)
    monkeypatch.delenv("RCA_PORT", raising=False)
    assert server.bind() == ("127.0.0.1", 8105)
    monkeypatch.setenv("RCA_HOST", "")                                                      # 빈 값도 기본값
    monkeypatch.setenv("RCA_PORT", "")
    assert server.bind() == ("127.0.0.1", 8105)


def test_bind_reads_env(monkeypatch):
    monkeypatch.setenv("RCA_HOST", "0.0.0.0")
    monkeypatch.setenv("RCA_PORT", "9105")
    assert server.bind() == ("0.0.0.0", 9105)
    monkeypatch.setenv("RCA_PORT", "abc")
    with pytest.raises(ValueError):
        server.bind()


def test_mcp_settings_come_from_bind():
    assert (server.mcp.settings.host, server.mcp.settings.port) == (server.HOST, server.PORT)
    assert isinstance(server.mcp.settings.port, int)


# ---- 승인 대기: approve_action 도구 ----
def _approvals():
    import json
    from rca import gate
    p = gate.DATA_DIR / "approvals.jsonl"
    return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


async def _settle(inc_id, timeout_s=3.0):
    """뒤에서 이어 도는 파이프라인(승인 뒤·시간 초과 뒤)이 끝나길 기다린다 — 상태가 대기·실행 중이 아니게 될 때까지."""
    for _ in range(int(timeout_s / 0.05)):
        await drain(None)
        inc = server.store.incidents[inc_id]
        if inc.status not in ("awaiting_approval", "planned", "executing", "diagnosing"):
            return inc
        await asyncio.sleep(0.05)
    return server.store.incidents[inc_id]


def test_approve_action_is_a_registered_tool():
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert "approve_action" in names


def test_get_incident_shows_pending_approval_while_waiting(wait_mode, monkeypatch, capsys):
    async def then(inc_id):
        return server.get_incident(incident_id=inc_id)

    res, view, calls = _flow(monkeypatch, [log_prediction(), metric_prediction()], then, decision=None)
    assert view["status"] == "awaiting_approval" and view["actions"] == [] and view["note"] is None
    p = view["pending_approval"]
    assert p["kind"] == "waiting" and p["action_id"] == "A11" and p["gate"] == 5 and "schema_changed" in p["reason"]
    assert p["requested_at"] and p["expires_at"] > p["requested_at"]
    assert p["cards_since"] == 0 and p["last_card_at"] is None
    assert [d["result"] for d in view["gate_decisions"]] == ["require_approval"]
    assert not any((ag, t) == ("metric", "start_verification") for ag, t, _ in calls)
    assert [l["event"] for l in _approvals()] == ["requested"]
    # 대기 중이 아닌 장애(새 서비스 카드로 L1 diagnosing)는 pending_approval null
    server.reset()
    other = server.report_evidence(log_prediction(msg_id="log-other", service="ts-payment-service"))
    assert server.get_incident(incident_id=other["incident_id"])["pending_approval"] is None


def test_approve_action_approve_runs_a11_then_verification_closes(wait_mode, monkeypatch, capsys):
    """approve → 응답 status executing → 뒤에서 승인 뒤 dry-run 재확인 → A11 실행 경로 → verifying. 검증 +1 → resolved, store_evaluation action_id A11."""
    from tests.test_actuator import fake_deployment
    fake_deployment(monkeypatch)                                                   # 승인 뒤 dry-run 재확인 ok True 경로 (None 경로는 test_pipeline)

    async def then(inc_id):
        res = server.approve_action(inc_id, "A11", "approve", approver="minhyuk", note="배포 직후")
        assert res == {"accepted": True, "incident_id": inc_id, "action_id": "A11", "decision": "approve", "status": "executing"}
        again = server.approve_action(inc_id, "A11", "approve", approver="minhyuk")       # 겹친 두 번째 승인은 거절
        inc = await _settle(inc_id)
        assert inc.status == "verifying" and inc.actions[0]["action_id"] == "A11"
        ver = server.report_verification(verification_card(inc_id, 1))
        return res, again, ver

    res, (ok, again, ver), calls = _flow(monkeypatch, [log_prediction(), metric_prediction()], then, decision=None)
    inc_id = res[0]["incident_id"]
    inc = server.get_incident(incident_id=inc_id)
    assert again["accepted"] is False and again["error"]["code"] == "invalid_envelope" and again["error"]["field"] == "action_id"
    assert ver["accepted"] is True and inc["status"] == "escalated" and inc["closed_at"] is None         # dry-run 까지 → +1 은 참고, 열린 채
    assert inc["note"] == "dry-run 까지만 — 실제 적용 안 됨. 검증 결과(+1)는 참고. 조치 A11 확인 필요"
    a = inc["actions"][0]
    assert a["action_id"] == "A11" and a["gate"] == "require_approval" and a["executed"] is None       # RCA_EXECUTE 없음 → dry-run 까지
    assert inc["pending_approval"] is None
    d = inc["gate_decisions"][0]
    assert d["action_id"] == "A11" and d["approved_by"] == "minhyuk" and d["approved_at"]
    assert d["rechecked_at"] and d["recheck_dry_run"]["ok"] is True
    assert [args["action_id"] for ag, t, args in calls if (ag, t) == ("metric", "start_verification")] == ["A11"]
    assert not any((ag, t) == ("knowledge", "store_evaluation") for ag, t, _ in calls)            # 실제 실행 아님 → 안 보냄
    assert [(l["event"], l["approver"], l["note"]) for l in _approvals()] == [("requested", None, None), ("approve", "minhyuk", "배포 직후")]
    out = capsys.readouterr().out
    assert "[approve]" in out and "A11 approve approver=minhyuk → executing" in out


def test_approve_action_reject_moves_to_a3(wait_mode, monkeypatch, capsys):
    async def then(inc_id):
        res = server.approve_action(inc_id, "A11", "reject", approver="minhyuk", note="스키마 바뀜")
        assert res["accepted"] is True and res["status"] == "planned" and res["decision"] == "reject"
        return await _settle(inc_id)

    res, inc, calls = _flow(monkeypatch, [log_prediction(), metric_prediction()], then, decision=None)
    assert inc.status == "verifying" and inc.actions[0]["action_id"] == "A3" and inc.pending_approval is None
    assert [d["action_id"] + ":" + d["result"] for d in inc.gate_decisions] == ["A11:require_approval", "A3:auto"]
    assert [args["action_id"] for ag, t, args in calls if (ag, t) == ("metric", "start_verification")] == ["A3"]
    assert [(l["event"], l["note"]) for l in _approvals()] == [("requested", None), ("reject", "스키마 바뀜")]
    assert len([1 for ag, t, _ in calls if (ag, t) == ("knowledge", "search_cases")]) == 1  # 거절 뒤 다시 수집·진단하지 않음


def test_approval_timeout_moves_to_a3(wait_mode, monkeypatch, capsys):
    from rca import pipeline
    real = pipeline.load_policy
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real(), "approval": {"mode": "wait", "wait_s": 0.1}})

    async def then(inc_id):
        inc = server.store.incidents[inc_id]
        assert inc.status == "awaiting_approval" and inc.approval_timer is not None
        await asyncio.sleep(0.6)                                                   # 기한 0.1 + 여유 0.5
        return await _settle(inc_id)

    res, inc, calls = _flow(monkeypatch, [log_prediction(), metric_prediction()], then, decision=None)
    assert inc.status == "verifying" and inc.actions[0]["action_id"] == "A3" and inc.approval_timer is None
    assert [l["event"] for l in _approvals()] == ["requested", "timeout"]
    assert "A11 승인 시간 초과" in capsys.readouterr().out


def test_card_while_awaiting_approval_attaches_only(wait_mode, monkeypatch, capsys):
    """대기 중에 카드가 와도(단계가 올라도) 붙기만 하고 파이프라인은 다시 돌지 않는다 — pending_approval 은 cards_since·last_card_at 만 오른다."""
    l3 = metric_prediction(msg_id="met-l3", type="detection", probability=None, horizon_min=None,
                           burn_rate={"availability": {"1h": 15.0, "6h": 7.0, "3d": 2.0}})

    async def then(inc_id):
        before = dict(server.store.incidents[inc_id].pending_approval)
        tr = server.report_evidence(trace_detection())
        up = server.report_evidence(l3)
        await drain(None)
        return before, tr, up

    res, (before, tr, up), calls = _flow(monkeypatch, [metric_prediction()], then, decision=None)
    inc = server.get_incident(incident_id=res[0]["incident_id"])
    assert tr["attached"] is True and up["attached"] is True and up["level"] == 3
    assert inc["status"] == "awaiting_approval" and inc["level"] == 3
    assert before["cards_since"] == 0 and before["last_card_at"] is None
    assert inc["pending_approval"] == {**before, "cards_since": 2, "last_card_at": inc["pending_approval"]["last_card_at"]}
    assert isinstance(inc["pending_approval"]["last_card_at"], str) and inc["pending_approval"]["last_card_at"] > before["requested_at"]
    assert len([1 for ag, t, _ in calls if (ag, t) == ("knowledge", "search_cases")]) == 1   # 한 바퀴만
    assert "awaiting_approval 중 — 카드만 붙임" in capsys.readouterr().out


def test_recommend_mode_runs_a3_at_once_and_refuses_approve_on_recommendation(monkeypatch, capsys):
    """기본(recommend): 승인 대기 없이 A3 verifying, get_incident.pending_approval 은 kind recommendation(A11).
    그 상태의 approve_action 은 "추천만, 승인 대기 아님" 으로 거절 — 상태는 안 바뀐다."""
    async def then(inc_id):
        view = server.get_incident(incident_id=inc_id)
        approve = server.approve_action(inc_id, "A11", "approve", approver="x")
        rej = server.approve_action(inc_id, "A11", "reject", approver="x")
        return view, approve, rej

    res, (view, approve, rej), calls = _flow(monkeypatch, [log_prediction(), metric_prediction()], then, decision=None)
    assert view["status"] == "verifying" and view["actions"][0]["action_id"] == "A3"
    p = view["pending_approval"]
    assert p["kind"] == "recommendation" and p["action_id"] == "A11" and p["gate"] == 5 and "expires_at" not in p
    assert [d["result"] for d in view["gate_decisions"]] == ["require_approval", "auto"]
    for r in (approve, rej):
        assert r["accepted"] is False and r["error"]["code"] == "invalid_envelope" and r["error"]["field"] == "action_id"
        assert r["error"]["message"] == "A3 진행 중 — A11은 추천만, 승인 대기 아님 (status 'verifying')"
    assert server.get_incident(incident_id=res[0]["incident_id"])["status"] == "verifying"
    assert [args["action_id"] for ag, t, args in calls if (ag, t) == ("metric", "start_verification")] == ["A3"]
    assert _approvals() == []
    out = capsys.readouterr().out
    assert "추천만 기록: A11" in out and "awaiting_approval" not in out and "REJECTED code=invalid_envelope field=action_id" in out


def test_card_during_reject_continuation_is_blocked_by_rerun_path(wait_mode, monkeypatch, capsys):
    """reject 로 이어 도는 중(A3 dry-run 이 0.3초 걸림) 단계가 오른 카드가 와도 pipeline.run 이 또 뜨지 않고 start_verification 은 1번.
    도는 동안 pipeline_running 이라 카드는 rerun 플래그만 세우고, 끝이 verifying(NO_RERUN) 이라 한 바퀴 더 돌지도 않는다."""
    import time
    from rca import actuator, pipeline
    runs = []
    real_run, real_dry = pipeline.run, actuator.dry_run

    async def counting_run(inc, now=None):
        runs.append(inc.status)
        return await real_run(inc, now=now)

    def slow_dry_run(cand, target):
        time.sleep(0.6)                                            # 카드는 0.1초에 보낸다 — 0.5초 여유
        return real_dry(cand, target)

    monkeypatch.setattr(pipeline, "run", counting_run)
    monkeypatch.setattr(actuator, "dry_run", slow_dry_run)
    l3 = metric_prediction(msg_id="met-l3", type="detection", probability=None, horizon_min=None,
                           burn_rate={"availability": {"1h": 15.0, "6h": 7.0, "3d": 2.0}})

    async def then(inc_id):
        inc = server.store.incidents[inc_id]
        before = len(runs)
        res = server.approve_action(inc_id, "A11", "reject", approver="x")
        assert res["accepted"] is True and inc.pipeline_running is True
        await asyncio.sleep(0.1)                                   # A3 dry-run 이 스레드에서 자는 동안
        up = server.report_evidence(l3)
        assert up["attached"] is True and up["level"] == 3 and inc.rerun is True and inc.status == "planned"
        await _settle(inc_id)
        return before, up

    res, (before, up), calls = _flow(monkeypatch, [log_prediction(), metric_prediction()], then, decision=None)
    inc = server.store.incidents[res[0]["incident_id"]]
    assert inc.status == "verifying" and inc.actions[0]["action_id"] == "A3" and inc.level == 3
    assert len(runs) == before and inc.pipeline_running is False                  # 이어 도는 동안 pipeline.run 추가 없음
    assert [args["action_id"] for ag, t, args in calls if (ag, t) == ("metric", "start_verification")] == ["A3"]
    assert len([1 for ag, t, _ in calls if (ag, t) == ("knowledge", "search_cases")]) == 1   # 진단 한 바퀴뿐 — L3 카드로 다시 수집 안 함
    assert [l["event"] for l in _approvals()] == ["requested", "reject"]


def test_approve_action_rejects_unknown_incident_wrong_action_or_not_waiting(wait_mode, monkeypatch, capsys):
    async def then(inc_id):
        unknown = server.approve_action("INC-20261109-999", "A11", "approve", approver="x")
        wrong = server.approve_action(inc_id, "A3", "approve", approver="x")
        bad = server.approve_action(inc_id, "A11", "maybe", approver="x")
        inc = server.store.incidents[inc_id]
        assert inc.status == "awaiting_approval" and inc.pending_approval["action_id"] == "A11"   # 거절들은 상태를 안 바꿈
        ok = server.approve_action(inc_id, "A11", "reject", approver="x")
        await _settle(inc_id)
        late = server.approve_action(inc_id, "A11", "approve", approver="x")                   # verifying — 대기 중 아님
        return unknown, wrong, bad, ok, late

    res, (unknown, wrong, bad, ok, late), _ = _flow(monkeypatch, [log_prediction(), metric_prediction()], then, decision=None)
    assert unknown["accepted"] is False and unknown["error"]["code"] == "unknown_incident" and unknown["error"]["field"] == "incident_id"
    assert wrong["accepted"] is False and wrong["error"]["code"] == "invalid_envelope" and wrong["error"]["field"] == "action_id"
    assert "A11" in wrong["error"]["message"]
    assert bad["accepted"] is False and bad["error"]["code"] == "invalid_envelope" and bad["error"]["field"] == "decision"
    assert ok["accepted"] is True
    assert late["accepted"] is False and late["error"]["field"] == "action_id" and "verifying" in late["error"]["message"]
    assert [l["event"] for l in _approvals()] == ["requested", "reject"]


# ---- (11/26) 예측만으로 조치: EV-05 + EV-17(확률 ≥ 0.7) → 0.8 · 원인 불명 장애의 재진단(카드·타이머) · 쪼개짐 방지 ----
def prediction_card(msg_id, probability, horizon_min=15):
    """Metric #38 뒤 모양: 예측 카드 한 장에 EV-17(data.value = 예측 확률) + EV-05. horizon 15분 → L1.
    확률이 level.py forecast_prob(0.6) 아래면 장애가 안 열리므로(L0 보관) 약한 예측도 0.6 이상으로 둔다."""
    return metric_prediction(msg_id=msg_id, horizon_min=horizon_min, probability=probability, evidence=[
        {"id": f"{msg_id}-ev17", "ev_code": "EV-17", "detail": f"{horizon_min}분 안 SLO 위반 예측 (확률 {probability})",
         "data": {"metric": "slo_violation_probability", "value": probability, "baseline": 0.6}},
        {"id": f"{msg_id}-ev05", "ev_code": "EV-05", "detail": "mem_mib 412MiB → 810MiB, 20분간 우상향",
         "data": {"metric": "mem_mib", "value": 810, "baseline": 412}}])


def _quiet_agents(monkeypatch, log_evidence=None):
    """Metric 은 mock fixture(get_burn_rate·get_series·start_verification — 증거 없음), Log·Trace·Knowledge 는 증거 없는 빈 응답
    (None 이 아니라 감점 없음) → 원인 점수는 카드 증거만으로 정해진다. log_evidence(call_no) 가 있으면 log.get_evidence 가 그것을 돌려준다."""
    from common.mocks.mock_server import MockServer
    from rca import clients
    calls = []

    async def acall(agent, tool, timeout_s=5, **args):
        calls.append((agent, tool, args))
        await asyncio.sleep(0)
        if agent == "metric":
            return await mock_tool(agent, tool, args)
        evidence = []
        if (agent, tool) == ("log", "get_evidence") and log_evidence is not None:
            evidence = log_evidence(sum(1 for a, t, _ in calls if (a, t) == ("log", "get_evidence")))
        return {"type": "none", "source": agent, "service": "ts-order-service", "evidence": evidence, "context": {}}

    monkeypatch.setattr(clients, "acall", acall)
    return calls


def _count(calls, agent, tool):
    return sum(1 for a, t, _ in calls if (a, t) == (agent, tool))


def test_strong_prediction_card_acts_at_level_1(monkeypatch, capsys):
    """EV-05 + EV-17(0.81) 한 장(L1) → memory_leak 0.8 → A3 auto → verifying. 보강 증거가 EV-17 뿐이어도 min_to_act 에 닿는다."""
    calls = _quiet_agents(monkeypatch)

    async def main():
        res = server.report_evidence(prediction_card("met-strong", 0.81))
        await drain()
        return res

    res = asyncio.run(main())
    inc = server.get_incident(incident_id=res["incident_id"])
    assert res["level"] == 1 and inc["status"] == "verifying" and inc["cause"] == "memory_leak" and inc["confidence"] == 0.8
    assert inc["actions"][0]["action_id"] == "A3" and inc["note"] is None and inc["previous_incident_id"] is None
    assert _count(calls, "metric", "start_verification") == 1 and _count(calls, "knowledge", "search_cases") == 1
    assert server.store.incidents[res["incident_id"]].rediagnose_timer is None           # 원인이 나왔으니 재진단 예약 없음


def test_weak_prediction_stays_diagnosing_then_later_card_rediagnoses(monkeypatch, capsys):
    """EV-17(0.65) → 0.7 신뢰도 부족 → diagnosing. 단계가 안 오른 카드는 직전 실행 60초 안이면 붙기만, 60초 지났으면 다시 진단 →
    EV-17 중 가장 높은 확률(0.85)로 0.8 → A3 verifying. (Metric 예측 카드만 10분마다 와도 두 번째 카드로 조치가 나간다.)"""
    from datetime import timedelta
    calls = _quiet_agents(monkeypatch)

    async def main():
        first = server.report_evidence(prediction_card("met-weak", 0.65))
        await drain()
        inc = server.store.incidents[first["incident_id"]]
        assert first["level"] == 1 and inc.status == "diagnosing" and inc.cause is None and inc.confidence == 0.7
        assert inc.cause_reason == "신뢰도 부족" and inc.note == "원인 불명 — 추가 증거 대기"
        assert inc.rediagnose_timer is not None and inc.diagnosing_timer is not None and inc.last_run_at is not None
        soon = server.report_evidence(prediction_card("met-soon", 0.85))               # 60초 안 → 붙기만
        await drain()
        assert soon["attached"] is True and soon["level"] == 1 and inc.status == "diagnosing"
        assert _count(calls, "knowledge", "search_cases") == 1
        inc.last_run_at -= timedelta(seconds=server.CARD_REDIAGNOSE_GAP_S + 1)        # 직전 실행이 61초 전인 것처럼
        later = server.report_evidence(prediction_card("met-later", 0.85))
        assert later["attached"] is True and later["level"] == 1 and inc.pipeline_running is True
        await drain()
        return first, inc

    first, inc = asyncio.run(main())
    assert inc.status == "verifying" and inc.cause == "memory_leak" and inc.confidence == 0.8 and inc.level == 1
    assert inc.actions[0]["action_id"] == "A3" and inc.rediagnose_timer is None
    assert _count(calls, "knowledge", "search_cases") == 2 and _count(calls, "metric", "start_verification") == 1
    out = capsys.readouterr().out
    assert f"{first['incident_id']} 카드 붙음 — 원인 없는 diagnosing 라 다시 진단 (직전 실행 61초 전)" in out


def test_rediagnose_timer_reruns_until_cause_is_found(monkeypatch, capsys):
    """카드가 더 안 와도 rediagnose_s 뒤 다시 진단한다 — Log 가 뒤늦게 내놓은 EV-06 으로 0.8 → A3. 그 뒤엔 예약하지 않는다."""
    from rca import pipeline
    real = pipeline.load_policy
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real(), "rediagnose_s": 0.1})
    oom = [{"id": "log-ev-9", "ev_code": "EV-06", "detail": "OOMKilled 1회", "data": {"template_id": "T0311", "count": 1, "baseline": 0}}]
    calls = _quiet_agents(monkeypatch, log_evidence=lambda n: [] if n == 1 else oom)   # 첫 진단엔 없고 두 번째부터 보인다

    async def main():
        first = server.report_evidence(prediction_card("met-weak", 0.65))
        await drain()
        inc = server.store.incidents[first["incident_id"]]
        assert inc.status == "diagnosing" and inc.cause is None and inc.rediagnose_timer is not None
        await asyncio.sleep(0.6)                                                   # 기한 0.1 + 여유 0.5
        await drain()
        return first, inc

    first, inc = asyncio.run(main())
    assert inc.status == "verifying" and inc.cause == "memory_leak" and inc.confidence == 0.8 and inc.actions[0]["action_id"] == "A3"
    assert inc.rediagnose_timer is None and _count(calls, "knowledge", "search_cases") == 2
    out = capsys.readouterr().out
    assert f"{first['incident_id']} 재진단 (0.1초 경과, 원인 없는 diagnosing)" in out


def test_escalated_without_cause_rediagnoses_but_still_closes_from_last_card(monkeypatch, capsys):
    """L2 원인 없음 escalated 도 rediagnose_s 마다 다시 진단한다. 매번 원인이 없어도 닫히는 시점은 마지막 카드 + escalated_close_s 그대로."""
    from rca import pipeline
    real = pipeline.load_policy
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real(), "rediagnose_s": 0.1, "escalated_close_s": 0.5, **NO_RECHECK})
    calls = _quiet_agents(monkeypatch)
    ev17_only = [e for e in metric_prediction()["evidence"] if e["ev_code"] == "EV-17"]

    async def main():
        first = server.report_evidence(metric_prediction(evidence=ev17_only))          # L2, EV-05 없음 → 원인 없음
        await drain()
        inc = server.store.incidents[first["incident_id"]]
        assert inc.status == "escalated" and inc.cause is None and inc.is_open and inc.rediagnose_timer is not None
        await asyncio.sleep(1.0)                                                   # 기한 0.5 + 여유 0.5 (그 사이 재진단 여러 번)
        await drain()
        return first, inc

    first, inc = asyncio.run(main())
    assert inc.status == "escalated" and inc.closed_at is not None and inc.note.startswith("원인 없음")
    assert inc.rediagnose_timer is None and inc.escalate_timer is None
    assert 2 <= _count(calls, "knowledge", "search_cases") <= 7                          # 0.1초마다 재진단, 0.5초에 닫힘
    out = capsys.readouterr().out
    assert f"{first['incident_id']} 재진단 (0.1초 경과, 원인 없는 escalated)" in out
    assert "escalated 닫음 (마지막 카드 뒤 0.5초 경과" in out


def test_card_on_escalated_rearms_close_and_next_incident_links_previous(monkeypatch, capsys):
    """escalated 에 카드가 붙으면 닫기 타이머가 마지막 카드 기준으로 다시 간다. 닫힌 뒤 relink_s 안에 열린 새 장애는 previous_incident_id."""
    from rca import pipeline
    real = pipeline.load_policy
    # 타이머는 마지막 카드(= 첫 카드, 파이프라인 전) 기준이고 sleep 은 파이프라인이 끝난 뒤(p 초, CI 느린 러너 0.2~0.3) 시작한다 —
    # 전에는 0.3 기한에 0.2 뒤 카드를 붙여 여유가 0.1−p 라 CI 에서 이미 닫힌 뒤였다. 모든 기한과 sleep 사이를 0.5초 이상으로
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real(), "escalated_close_s": 2.0, **NO_RECHECK})
    ev17_only = [e for e in metric_prediction()["evidence"] if e["ev_code"] == "EV-17"]

    async def then(inc_id):
        inc = server.store.incidents[inc_id]
        await asyncio.sleep(1.0)
        tr = server.report_evidence(trace_detection())                                  # p+1.0초: 카드 붙음 (기한 2.0 까지 ≥ 0.5 남음) → 기한 p+3.0 으로
        assert tr["attached"] is True and inc.status == "escalated"
        await asyncio.sleep(1.5)                                                        # p+2.5초: 원래 기한(2.0)은 0.5+p 전에 지났지만 새 기한(p+3.0)까지 0.5 남아 열려 있다
        still_open = inc.is_open
        await asyncio.sleep(1.0)                                                        # p+3.5초: 새 기한 + 0.5 → 닫힘
        nxt = server.report_evidence(metric_prediction(msg_id="met-second-wave", evidence=ev17_only))
        return still_open, nxt

    res, (still_open, nxt), calls = _flow(monkeypatch, [metric_prediction(evidence=ev17_only)], then)
    first = server.get_incident(incident_id=res[0]["incident_id"])
    assert still_open is True and first["status"] == "escalated" and first["closed_at"] is not None
    assert nxt["attached"] is False and nxt["incident_id"] != res[0]["incident_id"]
    second = server.get_incident(incident_id=nxt["incident_id"])
    assert second["previous_incident_id"] == res[0]["incident_id"] and first["previous_incident_id"] is None
    out = capsys.readouterr().out
    assert (f"{nxt['incident_id']} 카드 수신 metric prediction ts-order-service msg_id=met-second-wave "
            f"level=2 status=received new previous={res[0]['incident_id']}") in out


def test_diagnosing_expires_then_next_card_opens_linked_incident(monkeypatch, capsys):
    """L1 원인 불명 diagnosing 이 diagnosing_close_s 안에 조치 단계로 못 가면 expired 로 닫힌다 → 다음 카드는 새 INC (previous 연결)."""
    from rca import pipeline
    real = pipeline.load_policy
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real(), "diagnosing_close_s": 0.1})

    async def then(inc_id):
        inc = server.store.incidents[inc_id]
        assert inc.status == "diagnosing" and inc.diagnosing_timer is not None
        await asyncio.sleep(0.6)                                                        # 기한 0.1 + 여유 0.5
        late = server.report_evidence(trace_detection())                                # 닫힌 뒤 → L0 보관
        nxt = server.report_evidence(log_prediction(msg_id="log-second-wave"))
        return late, nxt

    res, (late, nxt), calls = _flow(monkeypatch, [log_prediction()], then)
    first = server.get_incident(incident_id=res[0]["incident_id"])
    assert first["status"] == "expired" and first["closed_at"] is not None and first["cause"] is None
    assert first["note"] == "예측 뒤 추가 증거 없음 (0.1초)" and first["outcome"] is None
    assert late["incident_id"] is None and late["level"] == 0
    assert nxt["attached"] is False and nxt["incident_id"] != res[0]["incident_id"]
    assert server.get_incident(incident_id=nxt["incident_id"])["previous_incident_id"] == res[0]["incident_id"]
    assert not any((ag, t) == ("knowledge", "store_evaluation") for ag, t, _ in calls)
    assert f"{res[0]['incident_id']} expired: 예측 뒤 추가 증거 없음 (0.1초)" in capsys.readouterr().out


# ---- (12/01, 팀장 리뷰) 실제로 적용된 조치가 있는 열린 장애는 카드가 붙거나 단계가 올라도 파이프라인을 다시 돌리지 않는다 ----
L3_CARD = dict(msg_id="met-l3", type="detection", probability=None, horizon_min=None,
               burn_rate={"availability": {"1h": 15.0, "6h": 7.0, "3d": 2.0}})
FIRST_ROLLBACK = "kubectl set resources deployment/ts-order-service --limits=memory=2Gi"


def _set_resources(ran):
    """실제 적용 명령(set resources, --dry-run 없음) 목록."""
    return [a for a in ran if "set" in a and "--dry-run=server" not in a]


def _count_runs(monkeypatch):
    from rca import pipeline
    runs, real_run = [], pipeline.run

    async def counting(inc, now=None):
        runs.append(inc.incident_id)
        return await real_run(inc, now=now)

    monkeypatch.setattr(pipeline, "run", counting)
    return runs


def _then_higher_card(monkeypatch, ran, after_first, execute=True):
    """카드 2장(A3) → after_first(inc) → L3 탐지 카드(단계 2 → 3) → 끝까지. (inc, 카드 전 스냅샷, L3 응답, pipeline.run 호출 목록)"""
    runs = _count_runs(monkeypatch)
    if execute:
        monkeypatch.setenv("RCA_EXECUTE", "1")
        monkeypatch.setenv("RCA_KUBE_CONTEXT", "kind-aiops")

    async def main():
        res = [server.report_evidence(c) for c in (log_prediction(), metric_prediction())]
        await drain()
        inc = server.store.incidents[res[0]["incident_id"]]
        await after_first(inc)
        before = dict(status=inc.status, note=inc.note, is_open=inc.is_open, executes=len(_set_resources(ran)), runs=len(runs),
                      rollback=inc.actions[0]["rollback_command"], timer=inc.escalate_timer)
        l3 = server.report_evidence(metric_prediction(**L3_CARD))
        await drain()
        return inc, before, l3

    inc, before, l3 = asyncio.run(main())
    return inc, before, l3, runs


async def _nothing(inc):
    pass


def _assert_not_rerun(inc, before, l3, runs, ran, capsys):
    assert before["executes"] == 1 and before["is_open"] and before["status"] == "escalated"
    assert l3["attached"] is True and l3["level"] == 3 and inc.level == 3                       # 카드는 붙고 단계는 오른다
    assert inc.status == "escalated" and inc.is_open and len(runs) == before["runs"]            # 파이프라인은 다시 안 돎
    assert len(_set_resources(ran)) == 1                                                        # set resources 는 1번뿐 (한도 또 1.5배 아님)
    assert len(inc.actions) == 1 and inc.actions[0]["rollback_command"] == before["rollback"] == FIRST_ROLLBACK   # 처음 롤백 명령 그대로
    assert inc.actions[0]["executed"]["ok"] is True and inc.note == before["note"]
    assert inc.escalate_timer is not None and inc.escalate_timer is not before["timer"]         # 닫기 타이머는 마지막 카드 기준으로 다시
    out = capsys.readouterr().out
    assert f"{inc.incident_id} 재실행 안 함 — 이미 적용된 조치 A3 있음, 사람 확인 필요" in out
    assert out.count("execute A3: ok=True") == 1


def test_rollout_failure_escalated_does_not_rerun_on_higher_level_card(monkeypatch, capsys):
    """A3 적용 → rollout status 실패 → 열린 escalated "롤아웃 미완료". L3 카드가 와도 다시 돌지 않는다 — 전에는 A3 가 또 실행돼 한도가 또 1.5배."""
    from tests.test_pipeline import fake_rollout
    _mock_agents(monkeypatch)
    ran, _ = fake_rollout(monkeypatch, status_rc=1, stderr="error: timed out waiting for the condition")
    inc, before, l3, runs = _then_higher_card(monkeypatch, ran, _nothing)
    assert before["note"].startswith("롤아웃 미완료 — 시간 초과")
    _assert_not_rerun(inc, before, l3, runs, ran, capsys)


def test_start_verification_unavailable_after_execute_does_not_rerun(monkeypatch, capsys):
    """A3 적용 → metric.start_verification 확인 불가 → 열린 escalated. 같은 규칙."""
    from rca import clients
    from tests.test_actuator import fake_deployment
    _mock_agents(monkeypatch)
    real = clients.acall

    async def no_sv(agent, tool, timeout_s=5, **args):
        return None if tool == "start_verification" else await real(agent, tool, timeout_s=timeout_s, **args)

    monkeypatch.setattr(clients, "acall", no_sv)
    ran = fake_deployment(monkeypatch)
    inc, before, l3, runs = _then_higher_card(monkeypatch, ran, _nothing)
    assert before["note"] == "metric.start_verification 확인 불가 (A3 dry-run 뒤)"
    _assert_not_rerun(inc, before, l3, runs, ran, capsys)


def test_verification_timeout_after_execute_keeps_open_and_does_not_rerun(monkeypatch, capsys):
    """A3 적용 → verifying → 검증 카드 없음(타임아웃). 적용된 조치가 있으면 닫지 않고 열린 escalated "검증 응답 없음 (…) — 적용된 조치 A3 확인 필요" —
    닫으면 다음 카드가 새 INC 를 열어 A3 를 또 실행한다. L3 카드는 붙기만."""
    from rca import pipeline
    from tests.test_actuator import fake_deployment
    real_pol = pipeline.load_policy
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real_pol(), "verification_timeout_s": 0.1, **NO_RECHECK})
    _mock_agents(monkeypatch)
    ran = fake_deployment(monkeypatch)

    async def wait_timeout(inc):
        assert inc.status == "verifying" and inc.verification_timer is not None
        await asyncio.sleep(0.6)                                                   # 기한 0.1 + 여유 0.5

    inc, before, l3, runs = _then_higher_card(monkeypatch, ran, wait_timeout)
    assert before["note"] == "검증 응답 없음 (0.1초) — 적용된 조치 A3 확인 필요" and before["timer"] is not None
    _assert_not_rerun(inc, before, l3, runs, ran, capsys)
    assert server.store.open_for("ts-order-service") is inc                          # 새 INC 가 아니다


def test_dry_run_escalated_still_reruns_on_higher_level_card(monkeypatch, capsys):
    """적용된 것이 없는(dry-run) 열린 escalated 는 지금처럼 단계가 오르면 다시 돈다."""
    from rca import pipeline
    real_pol = pipeline.load_policy
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real_pol(), **NO_RECHECK})
    _mock_agents(monkeypatch)

    async def dry_run_verified(inc):
        assert inc.actions[0]["executed"] is None
        server.report_verification(verification_card(inc.incident_id, 1))          # → 열린 escalated "dry-run 까지만"
        await drain()

    inc, before, l3, runs = _then_higher_card(monkeypatch, [], dry_run_verified, execute=False)
    assert before["status"] == "escalated" and before["is_open"] and before["note"].startswith("dry-run 까지만")
    assert l3["attached"] is True and l3["level"] == 3
    assert len(runs) == before["runs"] + 1 and inc.status == "verifying" and inc.level == 3     # 다시 돌아 A3 dry-run → verifying
    assert "재실행 안 함" not in capsys.readouterr().out
