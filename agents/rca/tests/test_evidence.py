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
    es = collect(incident(metric_prediction(), log_detection()))
    assert es.query == calls[-1][2]["query"] and "mem_mib 412MiB" in es.query      # store_evaluation.symptom 에 그대로
    assert [(a, t) for a, t, _ in calls] == [
        ("metric", "get_burn_rate"), ("log", "get_evidence"), ("log", "get_k8s_reasons"),
        ("trace", "get_evidence"), ("metric", "get_series"), ("knowledge", "search_cases")]
    k8s_args = calls[2][2]
    assert set(k8s_args) == {"service", "from", "to"} and k8s_args["service"] == "ts-order-service"
    query = calls[-1][2]["query"]
    assert "mem_mib 412MiB → 810MiB" in query and " · " in query


def test_k8s_reasons_become_ev06_ev08(monkeypatch, capsys):
    reasons = [{"pod": "p-1", "reason": "OOMKilled", "at": "2026-11-09T05:18:00.000Z"},
               {"pod": "p-2", "reason": "CrashLoopBackOff", "at": "2026-11-09T05:19:00.000Z"},
               {"pod": "p-3", "reason": "Evicted", "at": "2026-11-09T05:19:30.000Z"},
               {"pod": "p-4", "reason": "Unhealthy", "at": "2026-11-09T05:19:40.000Z"},    # 매핑 없음
               {"pod": "p-5", "reason": "BackOff", "at": "2026-11-09T05:19:50.000Z"},
               {"pod": "p-6", "reason": "NodeNotReady", "at": "2026-11-09T05:19:55.000Z"}]

    async def acall(agent, tool, timeout_s=5, **args):
        if (agent, tool) == ("log", "get_k8s_reasons"):
            return {"type": "none", "source": "log", "context": {"reasons": reasons}, "evidence": []}
        return None

    monkeypatch.setattr(clients, "acall", acall)
    es = collect(incident(metric_prediction()))
    assert {"EV-06", "EV-08"} <= es.codes()
    assert sorted(i.data["reason"] for i in es.by_code("EV-06")) == ["BackOff", "CrashLoopBackOff", "OOMKilled"]
    assert [i.data["pod"] for i in es.by_code("EV-08")] == ["p-3", "p-6"]
    assert not any(i.data.get("reason") == "Unhealthy" for i in es.items + es.uncoded)


def test_k8s_reason_already_coded_in_evidence_counted_once(monkeypatch, capsys):
    """Log가 evidence[]에 EV-06을 붙여 보내고 context.reasons에도 같은 (pod, reason)이 있으면 한 번만."""
    pod = {"pod": "p-1", "reason": "OOMKilled", "at": "2026-11-09T05:18:00.000Z", "count": 2}

    async def acall(agent, tool, timeout_s=5, **args):
        if (agent, tool) == ("log", "get_k8s_reasons"):
            return {"type": "none", "source": "log", "context": {"reasons": [pod]},
                    "evidence": [{"id": "log-ev-k8s-1", "ev_code": "EV-06", "detail": "p-1 OOMKilled 2회", "data": pod}]}
        return None

    monkeypatch.setattr(clients, "acall", acall)
    es = collect(incident(metric_prediction()))
    assert [i.id for i in es.by_code("EV-06")] == ["log-ev-k8s-1"]


def test_k8s_reasons_from_mock_fixture(monkeypatch, capsys):
    """공용 mock(common/mocks/log/get_k8s_reasons.json): reason BackOff → EV-06.
    mock이 evidence[]에 EV-06(log-ev-k8s-1)을 이미 붙여 보내므로 같은 (pod, reason)의 context.reasons 쪽(log-k8s-N)은
    만들지 않는다 — 같은 BackOff가 두 번 집계되지 않는다."""
    fake_agents(monkeypatch, down=("metric", "trace", "knowledge"))
    es = collect(incident(metric_prediction()))
    k8s = [i for i in es.by_code("EV-06") if i.data.get("reason") == "BackOff"]
    assert [i.id for i in k8s] == ["log-ev-k8s-1"]
    assert k8s[0].data["pod"] == "ts-order-service-7c9f-x2k" and k8s[0].data["count"] == 3
    assert not any(i.id.startswith("log-k8s-") for i in es.items + es.uncoded)


def test_one_agent_down_others_collected(monkeypatch, capsys):
    fake_agents(monkeypatch, down=("log",))
    es = collect(incident(metric_prediction(), trace_detection()))
    assert es.silent_agents == ["log"]
    assert {"EV-17", "EV-05", "EV-12", "EV-15"} <= es.codes()
    assert "EV-06" not in es.codes()             # log mock에서만 오는 것
    assert es.cases[0]["cause"] == "connection_pool_exhaustion"


def test_uncoded_kept_aside(monkeypatch, capsys):
    fake_agents(monkeypatch, down=("metric", "log", "trace", "knowledge"))
    bare = [{k: v for k, v in ev.items() if k != "ev_code"} for ev in log_prediction()["evidence"]]
    es = collect(incident(log_prediction(evidence=bare), metric_prediction()))
    assert [i.id for i in es.uncoded] == ["log-ev-77"]
    assert "log-ev-77" not in {i.id for i in es.items}


def test_log_prediction_ev16_is_counted(monkeypatch, capsys):
    fake_agents(monkeypatch, down=("metric", "log", "trace", "knowledge"))
    es = collect(incident(log_prediction(), metric_prediction()))
    assert "EV-16" in es.codes() and es.uncoded == []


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
