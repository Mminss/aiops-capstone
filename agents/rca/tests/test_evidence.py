"""서버를 띄우지 않는다. clients.acall을 mock fixture를 바로 읽는 함수로 바꿔 끼운다."""
import asyncio
from datetime import datetime, timezone

import pytest

from common.envelope import parse_card
from common.mocks.mock_server import MockServer
from rca import clients, evidence
from rca.incidents import IncidentStore

from tests.cards import log_detection, log_prediction, metric_prediction, trace_detection

NOW = datetime(2026, 11, 9, 5, 22, tzinfo=timezone.utc)


def incident(*cards):
    store = IncidentStore()
    inc = None
    for c in cards:
        env, err = parse_card(c)
        assert err is None
        inc, _ = store.attach_or_open(env, 2, NOW)
    return inc


def fake_agents(monkeypatch, down=()):
    """down에 든 에이전트는 None ("확인 불가"), 나머지는 common/mocks fixture를 돌려준다."""
    calls = []

    async def acall(agent, tool, timeout_s=5, **args):
        calls.append((agent, tool, args))
        if agent in down:
            return None
        return await MockServer(agent, 0).call_tool(tool, args)

    monkeypatch.setattr(clients, "acall", acall)
    return calls


def collect(inc):
    return asyncio.run(evidence.collect(inc, now=NOW))


def test_codes_from_three_cards(monkeypatch):
    fake_agents(monkeypatch, down=("metric", "log", "trace", "knowledge"))
    es = collect(incident(metric_prediction(), log_detection(), trace_detection()))
    assert es.codes() == {"EV-17", "EV-05", "EV-10", "EV-12"}
    assert [i.id for i in es.by_code("EV-12")] == ["tr-ev-17"]
    assert es.silent_agents == ["metric", "log", "trace", "knowledge"]


def test_tool_order_and_knowledge_query(monkeypatch, capsys):
    calls = fake_agents(monkeypatch)
    collect(incident(metric_prediction(), log_detection()))
    assert [(a, t) for a, t, _ in calls] == [
        ("metric", "get_burn_rate"), ("log", "get_evidence"), ("trace", "get_evidence"),
        ("metric", "get_series"), ("knowledge", "search_cases")]
    query = calls[-1][2]["query"]
    assert "mem_mib 412MiB → 810MiB" in query and " · " in query


def test_one_agent_down_others_collected(monkeypatch, capsys):
    fake_agents(monkeypatch, down=("log",))
    es = collect(incident(metric_prediction(), trace_detection()))
    assert es.silent_agents == ["log"]
    assert {"EV-17", "EV-05", "EV-12", "EV-15"} <= es.codes()
    assert "EV-06" not in es.codes()             # log mock에서만 오는 것
    assert es.cases[0]["cause"] == "connection_pool_exhaustion"


def test_uncoded_kept_aside(monkeypatch, capsys):
    fake_agents(monkeypatch, down=("metric", "log", "trace", "knowledge"))
    es = collect(incident(log_prediction(), metric_prediction()))
    assert [i.id for i in es.uncoded] == ["log-ev-77"]
    assert "log-ev-77" not in {i.id for i in es.items}


@pytest.mark.parametrize("status,kept", [("validated", True), ("pending", False)])
def test_only_validated_cases_become_ev15(monkeypatch, capsys, status, kept):
    case = {"id": "kn-ev-1", "ev_code": None, "detail": "사례", "data": {"validation_status": status,
                                                                         "cause": "memory_leak"}}

    async def acall(agent, tool, timeout_s=5, **args):
        return {"type": "none", "source": "knowledge", "evidence": [case]} if agent == "knowledge" else None

    monkeypatch.setattr(clients, "acall", acall)
    es = collect(incident(metric_prediction()))
    assert ("EV-15" in es.codes()) is kept
    assert len(es.cases) == (1 if kept else 0)
