import json

from common.mocks.mock_server import FIXTURES
from rca.adapters import evidence_data, parse_response

VALUES = {"template_id": "T0042", "text": "Connection pool exhausted <*>", "count": 52, "baseline": 3}


def fixture(agent, tool):
    return json.loads((FIXTURES / agent / f"{tool}.json").read_text(encoding="utf-8"))


def test_three_shapes_give_same_dict():
    in_data = {"id": "log-ev-1", "detail": "…", "data": dict(VALUES)}         # 봉투 규격
    in_case = {"id": "kn-ev-1", "detail": "…", "case": dict(VALUES)}         # Knowledge
    top_level = {"id": "log-ev-1", **VALUES}                                  # Log get_evidence
    assert evidence_data(in_data) == evidence_data(in_case) == evidence_data(top_level) == VALUES


def test_data_wins_over_case_and_top_level():
    item = {"id": "x", "data": {"a": 1}, "case": {"b": 2}, "template_id": "T1"}
    assert evidence_data(item) == {"a": 1}


def test_unknown_fields_are_ignored():
    res = parse_response({"msg_id": "m", "severity": "high",
                          "evidence": [{"id": "e", "first_seen_at": "…", **VALUES}]})
    assert res is not None and not hasattr(res, "severity")
    assert evidence_data(res.evidence[0]) == VALUES


def test_real_fixtures():
    log = parse_response(fixture("log", "get_evidence"))
    assert evidence_data(log.evidence[0]) == VALUES
    kn = parse_response(fixture("knowledge", "search_cases"))
    assert evidence_data(kn.evidence[0])["cause"] == "connection_pool_exhaustion"


def test_non_dict_response_is_none():
    assert parse_response(None) is None
    assert parse_response("oops") is None
