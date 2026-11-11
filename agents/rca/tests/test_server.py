"""서버를 띄우지 않고 도구 함수를 직접 호출한다."""
import asyncio

import pytest

from rca import server

from tests.cards import log_prediction, metric_prediction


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
