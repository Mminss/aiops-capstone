from __future__ import annotations

from datetime import timedelta

import pytest

from aiops_common.envelope import IdGen, to_iso
from log_agent.agent import FixedLogPredictor, LogAgent
from log_agent.server import build_server
from log_agent.source import FakeLogSource
from log_agent.templates import TemplateBook, level_of
from mcp.shared.memory import create_connected_server_and_client_session as Client
from conftest import T0

SVC = "ts-order-service"
OK = "INFO order {n} created for user {n}"
DB_ERR = "ERROR Failed to connect to db 10.0.0.{n}:3306 after {n} ms"
OOM = "FATAL java.lang.OutOfMemoryError: Java heap space in thread pool-{n}"


def fill(source, start, minutes, template, per_min):
    for m in range(minutes):
        for i in range(per_min):
            source.add(SVC, start + timedelta(minutes=m, seconds=i), template.format(n=m * 100 + i))


@pytest.fixture
def source():
    s = FakeLogSource()
    fill(s, T0 - timedelta(minutes=70), 70, OK, 6)  # 평소 정상 로그
    fill(s, T0 - timedelta(minutes=70), 60, DB_ERR, 1)  # 평소에도 분당 1번 나는 에러
    return s


@pytest.fixture
def agent(source, rca, clock):
    return LogAgent(source, rca, ids=IdGen("log"), book=TemplateBook(), clock=clock,
                    predictor=FixedLogPredictor(f"{SVC}:15:0.82"))


def test_template_masking_groups_variable_values():
    book = TemplateBook()
    a = book.add(DB_ERR.format(n=1))
    b = book.add(DB_ERR.format(n=250))
    assert a == b == "T0001"
    assert "<IP>" in book.text(a) and "<NUM>" in book.text(a)
    assert level_of(OOM) == "FATAL" and level_of(OK) == "INFO"


async def test_no_card_when_error_rate_is_usual(agent, rca_transport):
    assert await agent.detect(SVC) is None
    assert rca_transport.calls == []


async def test_detection_on_3x_spike_sent_once(agent, source, clock, rca_transport):
    fill(source, T0 - timedelta(minutes=10), 10, DB_ERR, 4)  # 분당 1 → 5 (평소 10분 10회, 지금 50회)
    card = await agent.detect(SVC)
    assert card["type"] == "detection" and card["basis"] == "trend" and card["burn_rate"] is None
    data = card["evidence"][0]["data"]
    assert data["count"] >= 3 * data["baseline"] and data["template_id"].startswith("T")
    clock.now += timedelta(minutes=1)
    assert await agent.detect(SVC) is None  # 아직 높아도 같은 템플릿은 다시 안 보냄
    assert len(rca_transport.cards()) == 1


async def test_new_fatal_template_triggers(agent, source):
    fill(source, T0 - timedelta(minutes=3), 3, OOM, 3)
    card = await agent.detect(SVC)
    assert "OutOfMemoryError" in card["evidence"][0]["detail"]
    assert card["evidence"][0]["data"]["baseline"] == 0


async def test_info_spike_is_not_a_detection(agent, source):
    fill(source, T0 - timedelta(minutes=10), 10, OK, 50)
    assert await agent.detect(SVC) is None


async def test_prediction_fixed_probability(agent, source, clock, rca_transport):
    fill(source, T0 - timedelta(minutes=5), 5, DB_ERR, 3)
    await agent.ingest(SVC)
    card = await agent.predict(SVC)
    assert (card["horizon_min"], card["probability"]) == (15, 0.82)
    assert card["evidence"] and card["evidence"][0]["data"]["template_id"]
    clock.now += timedelta(minutes=5)
    assert await agent.predict(SVC) is None  # 10분 안 같은 확률이면 안 보냄
    agent.predictor.table[SVC] = (15, 0.95)
    assert (await agent.predict(SVC))["probability"] == 0.95  # 0.1 넘게 오르면 보냄
    clock.now += timedelta(minutes=11)
    assert await agent.predict(SVC)  # 10분 지나면 다시


async def test_get_evidence_and_templates(agent, source):
    fill(source, T0 - timedelta(minutes=5), 5, OOM, 2)
    res = await agent.get_evidence(SVC, "INC-20261109-001", to_iso(T0 - timedelta(minutes=10)), to_iso(T0), 5, "rca-req-3")
    assert res["reply_to"] == "rca-req-3" and res["incident_id"] == "INC-20261109-001"
    top = res["evidence"][0]["data"]
    assert "OutOfMemoryError" in top["text"] and top["count"] == 10 and top["baseline"] == 0
    assert all(set(e) == {"id", "ev_code", "detail", "data"} for e in res["evidence"])
    assert res["evidence"][0]["ev_code"] == "EV-06"  # OutOfMemoryError → OOMKilled·재시작
    t = agent.get_templates([top["template_id"], "T9999"])
    assert "OutOfMemoryError" in t[top["template_id"]] and t["T9999"] is None


async def test_mcp_tools(agent, source):
    fill(source, T0 - timedelta(minutes=5), 5, OOM, 2)
    async with Client(build_server(agent)) as c:
        assert {t.name for t in (await c.list_tools()).tools} == {"get_evidence", "get_weak_precursors", "get_templates", "get_k8s_reasons"}
        r = await c.call_tool("get_evidence", {
            "service": SVC, "incident_id": "INC-20261109-001", "from": to_iso(T0 - timedelta(minutes=10)), "to": to_iso(T0),
        })
        assert not r.isError and "OutOfMemoryError" in r.content[0].text


WARN_SLOW = "WARN slow query on orders took {n} ms"


async def test_weak_precursors_below_card_threshold(agent, source):
    fill(source, T0 - timedelta(minutes=15), 15, WARN_SLOW, 1)  # 평소에 없던 WARN, 분당 1번 (카드 대상 아님)
    fill(source, T0 - timedelta(minutes=3), 3, OOM, 3)  # 카드 기준을 넘는 FATAL → 이미 카드로 감
    res = await agent.get_weak_precursors(
        SVC, "INC-20261116-001", to_iso(T0 - timedelta(minutes=15)), to_iso(T0), msg_id="kn-req-1")
    assert res["reply_to"] == "kn-req-1" and res["type"] == "none" and res["incident_id"] == "INC-20261116-001"
    pre = res["context"]["precursors"]
    assert len(pre) == 1  # INFO 는 평소와 비슷, FATAL 은 카드 기준을 넘어 빠짐
    assert "slow query" in pre[0]["text"] and pre[0]["count"] == 15 and pre[0]["baseline"] == 0
    assert pre[0]["first_seen_at"] == to_iso(T0 - timedelta(minutes=15))


async def test_weak_precursors_keeps_small_error_increase(agent, source):
    fill(source, T0 - timedelta(minutes=10), 10, DB_ERR, 2)  # 평소 10분 10회 → 20회: 1.5배 이상, 3배 미달
    res = await agent.get_weak_precursors(SVC, None, to_iso(T0 - timedelta(minutes=10)), to_iso(T0))
    pre = res["context"]["precursors"]
    assert len(pre) == 1 and "connect to db" in pre[0]["text"] and pre[0]["count"] == 20


async def test_weak_precursors_mcp_from_alias(agent, source):
    fill(source, T0 - timedelta(minutes=15), 15, WARN_SLOW, 1)
    async with Client(build_server(agent)) as c:
        r = await c.call_tool("get_weak_precursors", {
            "service": SVC, "incident_id": "INC-20261116-001", "from": to_iso(T0 - timedelta(minutes=15)), "to": to_iso(T0),
        })
        assert not r.isError and "first_seen_at" in r.content[0].text


async def test_get_k8s_reasons(source, rca, clock):
    ev = FakeLogSource()
    pod = f"{SVC}-7c9f-x2k"
    lines = [
        '{"type":"Warning","reason":"BackOff","involvedObject":{"kind":"Pod","name":"%s"}}' % pod,
        '{"type":"Warning","reason":"BackOff","involvedObject":{"kind":"Pod","name":"%s"}}' % pod,
        f'name={pod} kind=Pod reason=Evicted type=Warning msg="The node was low on resource: memory."',
        f'name={pod} kind=Pod reason=Pulled type=Normal msg="ok"',  # Normal 은 뺀다
        'name=ts-user-service-1 kind=Pod reason=OOMKilling type=Warning',  # 다른 서비스
        "not an event",
    ]
    for i, line in enumerate(lines):
        ev.add(SVC, T0 - timedelta(minutes=5 - i), line)
    agent = LogAgent(source, rca, ids=IdGen("log"), book=TemplateBook(), clock=clock, k8s_events=ev)
    res = await agent.get_k8s_reasons(SVC, to_iso(T0 - timedelta(minutes=10)), to_iso(T0), "rca-req-4")
    assert res["reply_to"] == "rca-req-4"
    assert [(e["ev_code"], e["data"]["reason"]) for e in res["evidence"]] == [("EV-06", "BackOff"), ("EV-08", "Evicted")]
    assert res["context"]["reasons"] == [
        {"pod": pod, "reason": "BackOff", "at": to_iso(T0 - timedelta(minutes=5)), "count": 2},
        {"pod": pod, "reason": "Evicted", "at": to_iso(T0 - timedelta(minutes=3)), "count": 1},
    ]
