"""서버를 띄우지 않는다. clients.acall을 mock fixture를 바로 읽는 함수로 바꿔 끼운다."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from common.envelope import parse_card
from common.mocks.mock_server import MockServer
from mcp.server.fastmcp.exceptions import ToolError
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


async def mock_tool(agent, tool, args):
    """common/mocks fixture 를 그대로. fixture 가 없는 도구(metric.get_baseline 등)는 실제 clients.acall 처럼 None ("확인 불가") — 예외를 밖으로 내지 않는다."""
    try:
        return await MockServer(agent, 0).call_tool(tool, args)
    except ToolError:
        return None


def fake_agents(monkeypatch, down=()):
    """down에 든 에이전트는 None ("확인 불가"), 나머지는 common/mocks fixture를 돌려준다."""
    calls = []

    async def acall(agent, tool, timeout_s=5, **args):
        calls.append((agent, tool, args))
        if agent in down:
            return None
        return await mock_tool(agent, tool, args)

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


# ---- (11/29) EV-13 합성: 같은 callee 로 향하는 서로 다른 caller 2개 이상이면 RCA 가 EV-13 하나 ----
def ev12(ev_id, caller, callee):
    return {"id": ev_id, "ev_code": "EV-12", "detail": f"{caller} -> {callee} p95 latency 증가",
            "data": {"caller": caller, "callee": callee, "p95_ms": 620}}


def route_trace(msg_id, *edges):
    return trace_detection(msg_id=msg_id, service="ts-route-service", evidence=[ev12(*e) for e in edges])


def test_ev13_derived_from_two_callers_to_same_callee(monkeypatch, capsys):
    fake_agents(monkeypatch, down=("metric", "log", "trace", "knowledge"))
    inc = incident(route_trace("tr-1", ("tr-ev-a", "ts-gateway-service", "ts-route-service")),
                   route_trace("tr-2", ("tr-ev-b", "ts-basic-service", "ts-route-service")))
    es = collect(inc)
    made = es.by_code("EV-13")
    assert len(made) == 1 and made[0].source == "rca" and made[0].id == "rca-ev13-ts-route-service"
    assert made[0].detail == "ts-route-service 로 향하는 2개 호출자(ts-gateway-service, ts-basic-service)에서 구간 지연 — 전파"
    assert made[0].data == {"callee": "ts-route-service", "callers": ["ts-gateway-service", "ts-basic-service"], "derived_from": "EV-12", "basis": "fan_in"}
    assert inc.single_caller_check is None                                  # 호출자 2곳 — 단일 호출자 확인은 해당 없음
    assert inc.derived_evidence == [{"evidence_id": "rca-ev13-ts-route-service", "ev_code": "EV-13", "basis": "fan_in", "detail": made[0].detail, "data": made[0].data}]
    assert "EV-13 생성" in capsys.readouterr().out


def test_ev13_not_derived_from_one_caller_or_repeated_caller(monkeypatch, capsys):
    fake_agents(monkeypatch, down=("metric", "log", "trace", "knowledge"))
    one = collect(incident(route_trace("tr-1", ("tr-ev-a", "ts-gateway-service", "ts-route-service"))))
    assert one.by_code("EV-13") == []
    same_twice = collect(incident(route_trace("tr-1", ("tr-ev-a", "ts-gateway-service", "ts-route-service")),
                                  route_trace("tr-2", ("tr-ev-b", "ts-gateway-service", "ts-route-service"))))
    assert same_twice.by_code("EV-13") == [] and len(same_twice.by_code("EV-12")) == 2
    other_callee = collect(incident(route_trace("tr-1", ("tr-ev-a", "ts-gateway-service", "ts-route-service")),
                                    route_trace("tr-2", ("tr-ev-b", "ts-basic-service", "ts-station-service"))))
    assert other_callee.by_code("EV-13") == []


def test_ev13_ignores_ev12_without_caller_or_callee(monkeypatch, capsys):
    fake_agents(monkeypatch, down=("metric", "log", "trace", "knowledge"))
    bare = {"id": "tr-ev-b", "ev_code": "EV-12", "detail": "구간 지연 (caller 없음)", "data": {"callee": "ts-route-service", "p95_ms": 500}}
    inc = incident(route_trace("tr-1", ("tr-ev-a", "ts-gateway-service", "ts-route-service")),
                   trace_detection(msg_id="tr-2", service="ts-route-service", evidence=[bare]))
    assert collect(inc).by_code("EV-13") == []


def test_ev13_counts_ev12_from_cards_and_trace_tool_together(monkeypatch, capsys):
    """카드의 EV-12(gateway→route) + trace.get_evidence 응답의 EV-12(basic→route) 를 합쳐 2개 caller → EV-13."""
    async def acall(agent, tool, timeout_s=5, **args):
        if (agent, tool) == ("trace", "get_evidence"):
            return {"type": "none", "source": "trace", "evidence": [ev12("tr-ev-tool", "ts-basic-service", "ts-route-service")]}
        return None

    monkeypatch.setattr(clients, "acall", acall)
    es = collect(incident(route_trace("tr-1", ("tr-ev-a", "ts-gateway-service", "ts-route-service"))))
    assert [i.id for i in es.by_code("EV-13")] == ["rca-ev13-ts-route-service"]
    assert es.silent_agents == ["metric", "log", "knowledge"]


# ---- (11/29) 도구별 마지막 성공 응답 재사용: 이번 호출이 None 이면 evidence_reuse_s 안의 캐시를 쓴다 (silent 아님) ----
def trace_flaky(monkeypatch, fail_from_call=2):
    """trace.get_evidence 가 fail_from_call 번째 호출부터 None. 나머지 에이전트는 늘 None (silent)."""
    count = {"trace": 0}

    async def acall(agent, tool, timeout_s=5, **args):
        if (agent, tool) == ("trace", "get_evidence"):
            count["trace"] += 1
            if count["trace"] < fail_from_call:
                return {"type": "none", "source": "trace", "evidence": [ev12("tr-ev-tool", "ts-order-service", "ts-payment-service")]}
        return None

    monkeypatch.setattr(clients, "acall", acall)
    return count


def test_tool_failure_reuses_cached_response_within_reuse_s(monkeypatch, capsys):
    trace_flaky(monkeypatch)
    inc = incident(metric_prediction())
    first = asyncio.run(evidence.collect(inc, now=NOW, reuse_s=600))
    assert "EV-12" in first.codes() and "trace" not in first.silent_agents
    assert set(inc.evidence_cache) == {("trace", "get_evidence")} and inc.evidence_cache[("trace", "get_evidence")]["at"] == NOW
    second = asyncio.run(evidence.collect(inc, now=NOW + timedelta(seconds=130), reuse_s=600))     # Trace 가 이번엔 10초 넘김
    assert [i.id for i in second.by_code("EV-12")] == ["tr-ev-tool"]
    assert second.silent_agents == ["metric", "log", "knowledge"]                                  # trace 는 감점 없음
    assert "trace.get_evidence 확인 불가 — 직전 응답(130초 전) 사용" in capsys.readouterr().out
    assert inc.evidence_cache[("trace", "get_evidence")]["at"] == NOW                               # 실패한 호출은 캐시를 안 바꾼다
    assert "evidence_cache" not in inc.view()


def test_tool_failure_without_fresh_cache_is_silent(monkeypatch, capsys):
    trace_flaky(monkeypatch)
    inc = incident(metric_prediction())
    asyncio.run(evidence.collect(inc, now=NOW, reuse_s=600))
    stale = asyncio.run(evidence.collect(inc, now=NOW + timedelta(seconds=601), reuse_s=600))      # 캐시가 오래됨 → 지금처럼 silent
    assert "EV-12" not in stale.codes() and "trace" in stale.silent_agents
    monkeypatch.setattr(evidence, "load_policy", lambda: {"evidence_reuse_s": None})               # 정책이 null 이면 재사용 안 함
    off = asyncio.run(evidence.collect(inc, now=NOW + timedelta(seconds=10)))
    assert "trace" in off.silent_agents
    assert "직전 응답" not in capsys.readouterr().out
    fresh_inc = incident(metric_prediction(msg_id="met-2"))                                          # 캐시 자체가 없음
    trace_flaky(monkeypatch, fail_from_call=1)
    none = asyncio.run(evidence.collect(fresh_inc, now=NOW, reuse_s=600))
    assert "trace" in none.silent_agents and fresh_inc.evidence_cache == {}


def test_collect_reads_reuse_s_from_policy_by_default(monkeypatch, capsys):
    from rca.planner import load_policy
    assert load_policy()["evidence_reuse_s"] == 600
    trace_flaky(monkeypatch)
    inc = incident(metric_prediction())
    collect(inc)
    again = collect(inc)                                     # reuse_s 생략 → policy 600 → 같은 NOW 라 0초 전 캐시
    assert "EV-12" in again.codes() and "trace" not in again.silent_agents


# ---- (11/29 → 11/30) 직전 장애(previous_incident_id)의 카드 증거를 이어받는다 — 앞 장애의 "마지막 카드" 에서 evidence_reuse_s 안에 받은 것 ----
def test_previous_incident_cards_within_reuse_s_of_its_last_card_are_included(monkeypatch, capsys):
    """(11/30, #51) 기준이 "지금부터 600초" 였을 때는 escalated_close_s(600) 뒤에 닫힌 앞 장애의 카드가 전부 범위 밖이었다.
    이제 앞 장애의 마지막 카드(last_card_at) 기준이라 닫힌 뒤 relink_s 안에 열린 새 장애가 그 카드를 이어받는다. 더 오래된 카드는 그대로 안 본다."""
    fake_agents(monkeypatch, down=("metric", "log", "trace", "knowledge"))
    store = IncidentStore()
    first, _ = store.attach_or_open(parse_card(route_trace("tr-1", ("tr-ev-a", "ts-gateway-service", "ts-route-service")))[0], 2, NOW)
    store.attach_or_open(parse_card(route_trace("tr-2", ("tr-ev-b", "ts-basic-service", "ts-route-service")))[0], 2,
                         NOW + timedelta(seconds=700))                                       # 마지막 카드 = NOW+700
    first.close("escalated", "원인 없음 (신뢰도 부족)", NOW + timedelta(seconds=1300))     # 마지막 카드 뒤 600초에 닫힘
    second, attached = store.attach_or_open(parse_card(log_detection(msg_id="log-2", service="ts-route-service"))[0], 2,
                                            NOW + timedelta(seconds=1310), relink_s=600)
    assert attached is False and second.previous_incident_id == first.incident_id and second.previous is first
    es = asyncio.run(evidence.collect(second, now=NOW + timedelta(seconds=1310), reuse_s=600))
    assert [i.id for i in es.by_code("EV-12")] == ["tr-ev-b"]            # tr-1 은 앞 장애 마지막 카드보다 700초 전(> 600) 이라 안 들어온다
    assert "EV-10" in es.codes() and es.by_code("EV-13") == []
    assert second.inherited_evidence == [{"source": "trace", "evidence_id": "tr-ev-b", "ev_code": "EV-12", "msg_id": "tr-2",
                                          "from_incident": first.incident_id}]
    assert second.view()["inherited_evidence"] == second.inherited_evidence
    out = capsys.readouterr().out
    assert f"직전 장애 {first.incident_id} 카드 1장의 증거를 이어받는다 (앞 장애 마지막 카드 기준 600초 안): 1개 EV-12" in out
    later = asyncio.run(evidence.collect(second, now=NOW + timedelta(seconds=1900), reuse_s=600))    # 지금 시각과 무관 — 재진단에서도 유지
    assert [i.id for i in later.by_code("EV-12")] == ["tr-ev-b"]
    second.cards.append(parse_card(route_trace("tr-3", ("tr-ev-b", "ts-basic-service", "ts-route-service")))[0])   # 같은 증거 id 가 새 카드에도
    again = asyncio.run(evidence.collect(second, now=NOW + timedelta(seconds=1900), reuse_s=600))
    assert len(again.by_code("EV-12")) == 1 and second.inherited_evidence == []                     # 한 번만 세고, 이어받은 것으로 안 센다


def test_no_previous_incident_or_reuse_off_adds_nothing(monkeypatch, capsys):
    fake_agents(monkeypatch, down=("metric", "log", "trace", "knowledge"))
    store = IncidentStore()
    first, _ = store.attach_or_open(parse_card(route_trace("tr-1", ("tr-ev-a", "ts-gateway-service", "ts-route-service")))[0], 2, NOW)
    first.close("escalated", "원인 없음", NOW + timedelta(seconds=10))
    second, _ = store.attach_or_open(parse_card(log_detection(msg_id="log-2", service="ts-route-service"))[0], 2,
                                     NOW + timedelta(seconds=20), relink_s=600)
    assert second.previous is first
    monkeypatch.setattr(evidence, "load_policy", lambda: {"evidence_reuse_s": None})               # 정책이 null 이면 안 이어받는다
    assert asyncio.run(evidence.collect(second, now=NOW + timedelta(seconds=20))).by_code("EV-12") == []
    third, _ = store.attach_or_open(parse_card(log_detection(msg_id="log-3", service="ts-station-service"))[0], 2,
                                    NOW + timedelta(seconds=20), relink_s=600)
    assert third.previous is None and third.previous_incident_id is None
    assert asyncio.run(evidence.collect(third, now=NOW + timedelta(seconds=20), reuse_s=600)).by_code("EV-12") == []


# ---- (12/02 #67) 단일 호출자 확인: 자기 구간 EV-12 의 caller 가 1곳이면 그 caller 의 다른 구간을 보고 정상이면 EV-13(basis single_caller) ----
AUTH, GW, ROUTE = "ts-auth-service", "ts-gateway-service", "ts-route-service"


def auth_card(msg_id="tr-auth-1", ev_id="tr-ev-auth-1"):
    """12/02 INC-20261201-002 모양: gateway → auth p95 1519ms (평소 183ms, 8.3배). 실환경 Trace 처럼 카드 service 는 callee(auth)."""
    ev = {"id": ev_id, "ev_code": "EV-12", "detail": f"{GW} -> {AUTH} p95 1519ms (baseline 183ms, 8.30배)",
          "data": {"caller": GW, "callee": AUTH, "p95_ms": 1519, "p99_ms": 2485, "baseline": {"p95_ms": 183}}}
    return trace_detection(msg_id=msg_id, service=AUTH, evidence=[ev])


def trace_by_service(responses: dict, down=()):
    """trace.get_evidence 를 service 별로 다르게 답하는 acall. responses[service] = EV-12 목록 (없으면 빈 응답), down 에 든 service 는 None.
    다른 에이전트는 증거 없는 정상 응답. 호출 기록 [service] 을 돌려준다."""
    calls = []

    async def acall(agent, tool, timeout_s=5, **args):
        if (agent, tool) == ("trace", "get_evidence"):
            calls.append(args["service"])
            acall.args.append(dict(args))
            if args["service"] in down:
                return None
            return {"type": "none", "source": "trace", "context": {"data_mode": "tempo_live", "status": "no_evidence"},
                    "evidence": responses.get(args["service"], [])}
        return {"type": "none", "source": agent, "evidence": [], "context": {}}

    acall.args = []                    # (12/03 #79) trace.get_evidence 호출 인자 전부 — 재확인 조회의 from/to 확인용
    return acall, calls


def test_single_caller_isolated_makes_ev13(monkeypatch, capsys):
    """auth 모양(caller gateway 하나): gateway 쪽 조회에 다른 구간 EV-12 없음 → EV-13(single_caller)."""
    acall, calls = trace_by_service({})
    monkeypatch.setattr(clients, "acall", acall)
    inc = incident(auth_card())
    es = collect(inc)
    assert calls == [AUTH, GW]                                               # 자기 서비스 조회 + caller 쪽 한 번 더
    made = es.by_code("EV-13")
    assert len(made) == 1 and made[0].id == f"rca-ev13-{AUTH}" and made[0].source == "rca"
    assert made[0].detail == f"{AUTH} 로 향하는 호출자 1곳({GW}) — caller 의 다른 구간은 정상, 지연이 이 구간에 한정"
    assert made[0].data == {"callee": AUTH, "callers": [GW], "derived_from": "EV-12", "basis": "single_caller",
                            "checked": {"trace_query": {"status": "ok", "ev12": 0, "ev12_as_caller": 0}, "received_cards": 0}}
    assert inc.single_caller_check["result"] == "isolated" and inc.single_caller_check["caller"] == GW
    assert inc.single_caller_check["reason"] == f"caller {GW} 의 다른 구간은 정상 — 지연이 {GW} → {AUTH} 구간에 한정 (EV-13 자리 보강)"
    assert inc.derived_evidence[0]["basis"] == "single_caller" and inc.view()["single_caller_check"] is inc.single_caller_check
    assert es.silent_agents == []
    out = capsys.readouterr().out
    assert f"단일 호출자 확인 (isolated): caller {GW} 의 다른 구간은 정상" in out and "EV-13 생성 (single_caller)" in out


def test_single_caller_other_segment_in_trace_query_means_caller_slow(monkeypatch, capsys):
    """gateway 자체가 느림 — 데모 모드 Trace(service = caller) 처럼 gateway 조회가 gateway → route EV-12 를 주면 보강 없음."""
    acall, calls = trace_by_service({GW: [ev12("tr-ev-gw-route", GW, ROUTE)]})
    monkeypatch.setattr(clients, "acall", acall)
    inc = incident(auth_card())
    es = collect(inc)
    assert es.by_code("EV-13") == [] and inc.derived_evidence == []
    chk = inc.single_caller_check
    assert chk["result"] == "caller_slow" and chk["trace_query"] == {"status": "ok", "ev12": 1, "ev12_as_caller": 1}
    assert chk["other_segments"] == [{"caller": GW, "callee": ROUTE, "from": f"trace.get_evidence(service={GW}) tr-ev-gw-route"}]
    assert chk["reason"] == f"caller {GW} 자체가 느림 — {GW} → {ROUTE} 도 EV-12 (trace.get_evidence(service={GW}) tr-ev-gw-route), 보강 없음"
    assert [i.id for i in es.by_code("EV-12")] == ["tr-ev-auth-1"]          # 조회로 본 gateway → route 는 auth 증거에 넣지 않는다
    assert "단일 호출자 확인 (caller_slow)" in capsys.readouterr().out


def test_single_caller_other_segment_in_received_card_means_caller_slow(monkeypatch, capsys):
    """실환경 모양: Trace 는 카드 service 를 callee 로 보내므로 gateway → route 지연은 route 카드(Level 0 보관)로 RCA 에 와 있다.
    gateway 조회(callee 기준이라 빈 응답)만으론 못 보지만 받은 카드에서 잡혀 보강 없음."""
    acall, calls = trace_by_service({})
    monkeypatch.setattr(clients, "acall", acall)
    inc = incident(auth_card())
    route_env, err = parse_card(trace_detection(msg_id="tr-route-1", service=ROUTE, evidence=[ev12("tr-ev-gw-route", GW, ROUTE)]))
    assert err is None and inc.store.attach_or_open(route_env, 0, NOW) is None     # Trace 카드만이라 Level 0 → 보관
    es = collect(inc)
    assert es.by_code("EV-13") == []
    chk = inc.single_caller_check
    assert chk["result"] == "caller_slow" and chk["received_cards"] == 1 and chk["trace_query"]["ev12"] == 0
    assert chk["other_segments"] == [{"caller": GW, "callee": ROUTE, "from": f"{ROUTE} 카드 tr-ev-gw-route (Level 0 보관)"}]
    # 같은 카드가 route 장애에 붙어 있어도 같다
    inc2 = incident(auth_card(msg_id="tr-auth-2"))
    route_inc, _ = inc2.store.attach_or_open(route_env, 2, NOW)
    collect(inc2)
    chk2 = inc2.single_caller_check
    assert chk2["result"] == "caller_slow" and chk2["other_segments"][0]["from"] == f"{ROUTE} 카드 tr-ev-gw-route ({route_inc.incident_id})"


def test_single_caller_query_unavailable_keeps_confidence_without_silent(monkeypatch, capsys):
    """caller 쪽 조회만 실패(None) → 보강 없음, 그러나 trace 는 silent 가 아니다 (0.7 유지, −0.1 아님)."""
    acall, calls = trace_by_service({}, down=(GW,))
    monkeypatch.setattr(clients, "acall", acall)
    inc = incident(auth_card())
    es = collect(inc)
    assert es.by_code("EV-13") == [] and es.silent_agents == [] and calls == [AUTH, GW]
    chk = inc.single_caller_check
    assert chk["result"] == "unavailable" and chk["trace_query"] == {"status": "unavailable"}
    assert chk["reason"] == f"trace.get_evidence(service={GW}) 확인 불가 — caller 의 다른 구간을 못 봐 보강 없음 (0.7 유지)"
    assert "단일 호출자 확인 (unavailable)" in capsys.readouterr().out


def test_single_caller_query_reuses_cached_response_by_caller(monkeypatch, capsys):
    """caller 쪽 조회의 캐시는 (trace, get_evidence, caller) 로 따로 — 자기 서비스 조회 캐시와 섞이지 않고, 재진단에서 실패하면 직전 응답을 쓴다."""
    acall, calls = trace_by_service({})
    monkeypatch.setattr(clients, "acall", acall)
    inc = incident(auth_card())
    asyncio.run(evidence.collect(inc, now=NOW, reuse_s=600))
    assert ("trace", "get_evidence", GW) in inc.evidence_cache and ("trace", "get_evidence") in inc.evidence_cache
    acall2, _ = trace_by_service({}, down=(GW,))
    monkeypatch.setattr(clients, "acall", acall2)
    es = asyncio.run(evidence.collect(inc, now=NOW + timedelta(seconds=100), reuse_s=600))
    assert inc.single_caller_check["result"] == "isolated" and len(es.by_code("EV-13")) == 1
    assert f"trace.get_evidence(service={GW}) 확인 불가 — 직전 응답(100초 전) 사용" in capsys.readouterr().out


def test_single_caller_skipped_when_service_has_downstream_segment(monkeypatch, capsys):
    """auth 가 caller 인 하위 구간 EV-12(auth → auth-mysql)도 있으면 network_delay 는 반증 대상 — caller 쪽 조회를 하지 않는다."""
    acall, calls = trace_by_service({AUTH: [ev12("tr-ev-auth-mysql", AUTH, "ts-auth-mysql")]})
    monkeypatch.setattr(clients, "acall", acall)
    inc = incident(auth_card())
    es = collect(inc)
    assert calls == [AUTH] and es.by_code("EV-13") == []
    assert inc.single_caller_check == {"caller": GW, "result": "skipped", "trace_query": None, "received_cards": 0, "other_segments": [],
                                       "recent_s": 180, "stale_segments": [],                       # (12/03 #79) 모양은 늘 같다 — skipped 여도 두 키가 있다
                                       "reason": f"하위 구간 EV-12 있음 ({AUTH} → ts-auth-mysql) — network_delay 반증 대상, 조회 안 함"}


def test_single_caller_check_not_run_without_self_segment_or_with_two_callers(monkeypatch, capsys):
    """자기 구간 EV-12 가 없으면(order 누수 모양 — order → payment 하위 구간만) · caller 가 2곳이면(route 모양, fan_in) caller 쪽 조회가 없다."""
    acall, calls = trace_by_service({"ts-order-service": [ev12("tr-ev-op", "ts-order-service", "ts-payment-service")]})
    monkeypatch.setattr(clients, "acall", acall)
    inc = incident(metric_prediction())
    collect(inc)
    assert calls == ["ts-order-service"] and inc.single_caller_check is None and inc.derived_evidence == []
    calls.clear()
    inc = incident(route_trace("tr-1", ("tr-ev-a", GW, ROUTE)), route_trace("tr-2", ("tr-ev-b", "ts-basic-service", ROUTE)))
    es = collect(inc)
    assert calls == [ROUTE] and inc.single_caller_check is None
    assert [d["basis"] for d in inc.derived_evidence] == ["fan_in"] and len(es.by_code("EV-13")) == 1


# ---- (12/03 #79) 다른 구간 EV-12 는 "최근"(policy single_caller_recent_s=180) 일 때만 반증 — 옛 구간은 callee 로 다시 조회해야 반증 ----
RECENT_S = 180


def route_card(ago_s: float | None, msg_id="tr-route-535", ev_id="tr-ev-535", length_s=20):
    """1203b 모양: gateway → route 카드 한 장. ago_s 초 전에 끝난 length_s 초짜리 구간(data.window). ago_s None 이면 window 없음."""
    data = {"caller": GW, "callee": ROUTE, "p95_ms": 900, "baseline": {"p95_ms": 120}}
    if ago_s is not None:
        end = NOW - timedelta(seconds=ago_s)
        data["window"] = {"from": evidence.iso(end - timedelta(seconds=length_s)), "to": evidence.iso(end)}
    return trace_detection(msg_id=msg_id, service=ROUTE, evidence=[{"id": ev_id, "ev_code": "EV-12", "detail": f"{GW} -> {ROUTE} p95 900ms", "data": data}])


def keep_route_card(inc, card, received_ago_s: float):
    """다른 서비스(route)로 온 Trace 카드 — Level 0 라 보관함에 (received_at = NOW − received_ago_s)."""
    env, err = parse_card(card)
    assert err is None and inc.store.attach_or_open(env, 0, NOW - timedelta(seconds=received_ago_s)) is None
    return env


def test_stale_other_segment_is_excluded_after_recheck_and_ev13_made(monkeypatch, capsys):
    """(a) 1203b 재현: 6분 전 20초만 튄 gateway → route 카드가 있어도, route 로 최근 180초를 다시 조회해 비어 있으면 제외 → isolated, EV-13."""
    acall, calls = trace_by_service({})
    monkeypatch.setattr(clients, "acall", acall)
    inc = incident(auth_card())
    keep_route_card(inc, route_card(ago_s=360), received_ago_s=360)
    es = asyncio.run(evidence.collect(inc, now=NOW, reuse_s=600))
    assert calls == [AUTH, GW, ROUTE]                                        # 자기 서비스 · caller 쪽 · 옛 구간의 callee 재확인
    assert acall.args[2] == {"service": ROUTE, "incident_id": inc.incident_id, "from": evidence.iso(NOW - timedelta(seconds=RECENT_S)), "to": evidence.iso(NOW)}
    assert ("trace", "get_evidence", ROUTE) not in inc.evidence_cache         # 재확인은 캐시를 남기지 않는다
    chk = inc.single_caller_check
    assert chk["result"] == "isolated" and chk["recent_s"] == RECENT_S and chk["received_cards"] == 1 and chk["other_segments"] == []
    assert chk["stale_segments"] == [{"caller": GW, "callee": ROUTE, "from": f"{ROUTE} 카드 tr-ev-535 (Level 0 보관)",
                                      "window_to": evidence.iso(NOW - timedelta(seconds=360)), "recheck": "excluded"}]
    assert chk["reason"] == f"caller {GW} 의 다른 구간은 정상 — 지연이 {GW} → {AUTH} 구간에 한정 (EV-13 자리 보강, 오래된 구간 1개 제외)"
    made = es.by_code("EV-13")
    assert len(made) == 1 and made[0].data["basis"] == "single_caller" and inc.derived_evidence[0]["basis"] == "single_caller"
    assert es.silent_agents == []
    out = capsys.readouterr().out
    assert (f"단일 호출자 확인: 오래된 구간 제외 — {GW} → {ROUTE} ({ROUTE} 카드 tr-ev-535 (Level 0 보관), 구간 끝 {chk['stale_segments'][0]['window_to']}, 360초 전) "
            f"최근 180초 재확인(trace.get_evidence(service={ROUTE})) 에 없음") in out
    assert "단일 호출자 확인 (isolated)" in out and "받은 Trace 카드 1장 오래된 구간 1개" in out


def test_recent_other_segment_is_caller_slow_without_recheck(monkeypatch, capsys):
    """(b) 같은 카드가 최근(구간 끝이 180초 안)이면 지금처럼 caller_slow — 재확인 조회 없음."""
    acall, calls = trace_by_service({})
    monkeypatch.setattr(clients, "acall", acall)
    inc = incident(auth_card())
    keep_route_card(inc, route_card(ago_s=60), received_ago_s=60)
    es = asyncio.run(evidence.collect(inc, now=NOW, reuse_s=600))
    assert calls == [AUTH, GW] and es.by_code("EV-13") == []
    chk = inc.single_caller_check
    assert chk["result"] == "caller_slow" and chk["stale_segments"] == []
    assert chk["other_segments"] == [{"caller": GW, "callee": ROUTE, "from": f"{ROUTE} 카드 tr-ev-535 (Level 0 보관)"}]
    assert "오래된 구간" not in capsys.readouterr().out


def test_stale_other_segment_confirmed_by_recheck_is_caller_slow(monkeypatch, capsys):
    """(c) 옛 카드인데 route 재확인 응답에 최근 구간의 gateway → route EV-12 가 있으면 caller 는 아직 느림 → caller_slow (반증은 재확인 응답에서)."""
    now_seg = route_card(ago_s=10, ev_id="tr-ev-gw-route-now")["evidence"]
    acall, calls = trace_by_service({ROUTE: now_seg})
    monkeypatch.setattr(clients, "acall", acall)
    inc = incident(auth_card())
    keep_route_card(inc, route_card(ago_s=360), received_ago_s=360)
    es = asyncio.run(evidence.collect(inc, now=NOW, reuse_s=600))
    assert calls == [AUTH, GW, ROUTE] and es.by_code("EV-13") == [] and inc.derived_evidence == []
    chk = inc.single_caller_check
    assert chk["result"] == "caller_slow"
    assert chk["other_segments"] == [{"caller": GW, "callee": ROUTE, "from": f"trace.get_evidence(service={ROUTE}, 최근 180초) tr-ev-gw-route-now"}]
    assert chk["stale_segments"][0]["recheck"] == "confirmed"
    assert chk["reason"] == f"caller {GW} 자체가 느림 — {GW} → {ROUTE} 도 EV-12 (trace.get_evidence(service={ROUTE}, 최근 180초) tr-ev-gw-route-now), 보강 없음"
    assert [i.id for i in es.by_code("EV-12")] == ["tr-ev-auth-1"]          # 재확인으로 본 gateway → route 는 auth 증거에 넣지 않는다
    out = capsys.readouterr().out
    assert "오래된 구간 재확인됨" in out and "단일 호출자 확인 (caller_slow)" in out


def test_stale_other_segment_recheck_unavailable_keeps_0_7_without_ev13(monkeypatch, capsys):
    """(d) 옛 카드인데 재확인 조회가 실패(None) → unavailable, EV-13 없음, silent 아님. 옛 응답 재사용(evidence_reuse_s) 은 쓰지 않는다."""
    acall, calls = trace_by_service({}, down=(ROUTE,))
    monkeypatch.setattr(clients, "acall", acall)
    inc = incident(auth_card())
    inc.evidence_cache[("trace", "get_evidence", ROUTE)] = {"at": NOW, "response": {"type": "none", "source": "trace", "evidence": []}}   # 있어도 안 쓴다
    keep_route_card(inc, route_card(ago_s=360), received_ago_s=360)
    es = asyncio.run(evidence.collect(inc, now=NOW, reuse_s=600))
    assert calls == [AUTH, GW, ROUTE] and es.by_code("EV-13") == [] and inc.derived_evidence == [] and es.silent_agents == []
    chk = inc.single_caller_check
    assert chk["result"] == "unavailable" and chk["trace_query"] == {"status": "ok", "ev12": 0, "ev12_as_caller": 0}
    assert chk["stale_segments"][0]["recheck"] == "unavailable" and chk["other_segments"] == []
    assert chk["reason"] == (f"옛 구간 {GW} → {ROUTE} ({ROUTE} 카드 tr-ev-535 (Level 0 보관)) 의 최근 180초 재확인 불가 — "
                             f"caller 의 다른 구간이 아직 느린지 몰라 보강 없음 (0.7 유지)")
    out = capsys.readouterr().out
    assert "오래된 구간 재확인 불가" in out and "단일 호출자 확인 (unavailable)" in out and "직전 응답" not in out


@pytest.mark.parametrize("received_ago_s, expect", [(360, "isolated"), (60, "caller_slow")])
def test_segment_without_window_uses_received_at(monkeypatch, received_ago_s, expect):
    """window 가 없는 EV-12 는 카드를 받은 시각으로 최근을 판단한다 — 6분 전에 받았으면 재확인(빈 응답) 뒤 제외, 1분 전이면 그대로 반증."""
    acall, calls = trace_by_service({})
    monkeypatch.setattr(clients, "acall", acall)
    inc = incident(auth_card())
    keep_route_card(inc, route_card(ago_s=None), received_ago_s=received_ago_s)
    asyncio.run(evidence.collect(inc, now=NOW, reuse_s=600))
    chk = inc.single_caller_check
    assert chk["result"] == expect
    if expect == "isolated":
        assert calls == [AUTH, GW, ROUTE] and chk["stale_segments"][0]["window_to"] == evidence.iso(NOW - timedelta(seconds=360))
    else:
        assert calls == [AUTH, GW] and chk["stale_segments"] == []


def test_recent_s_null_in_policy_treats_every_segment_as_recent(monkeypatch):
    """policy single_caller_recent_s 가 null 이면 12/02 동작 — 옛 카드도 바로 반증, 재확인 없음."""
    acall, calls = trace_by_service({})
    monkeypatch.setattr(clients, "acall", acall)
    monkeypatch.setattr(evidence, "load_policy", lambda: {"evidence_reuse_s": 600, "single_caller_recent_s": None})
    inc = incident(auth_card())
    keep_route_card(inc, route_card(ago_s=360), received_ago_s=360)
    asyncio.run(evidence.collect(inc, now=NOW))
    chk = inc.single_caller_check
    assert calls == [AUTH, GW] and chk["result"] == "caller_slow" and chk["recent_s"] is None and chk["stale_segments"] == []


def test_trace_ev12_received_filters_source_time_and_own_incident():
    """IncidentStore.trace_ev12_received: since 이후 받은 Trace 카드의 EV-12 만 (다른 장애의 카드 + Level 0 보관), 자기 장애·Log 카드·오래된 카드는 제외."""
    inc = incident(auth_card())
    store = inc.store
    old = parse_card(trace_detection(msg_id="tr-old", service=ROUTE, evidence=[ev12("tr-ev-old", GW, ROUTE)]))[0]
    store._keep(old, NOW - timedelta(minutes=30))
    store.attach_or_open(parse_card(log_detection(msg_id="log-st", service="ts-station-service"))[0], 2, NOW)
    station = store.open_for("ts-station-service")
    store.attach_or_open(parse_card(trace_detection(msg_id="tr-st", service="ts-station-service",
                                                    evidence=[ev12("tr-ev-st", GW, "ts-station-service")]))[0], 2, NOW)
    got = store.trace_ev12_received(NOW - timedelta(minutes=20), exclude=inc)
    assert [(g["service"], g["incident_id"], g["evidence"].id) for g in got] == [("ts-station-service", station.incident_id, "tr-ev-st")]
    assert store.trace_ev12_received(NOW - timedelta(minutes=40), exclude=inc)[-1]["evidence"].id == "tr-ev-old"
