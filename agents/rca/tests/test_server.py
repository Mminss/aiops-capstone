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
