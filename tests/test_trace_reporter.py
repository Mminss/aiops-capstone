import asyncio
from copy import deepcopy
from pathlib import Path

import pytest

from aiops_common.envelope import make_card
from trace_agent.reporter import RcaReporter
from trace_agent.store import SQLiteEvidenceStore
from test_trace_store import START, END, INC1, INC2, detection


def ack(card, incident=INC1):
    return {"accepted": True, "msg_id": "rca-response-test",
            "reply_to": card["msg_id"], "service": card["service"],
            "incident_id": incident, "level": 0 if incident is None else 1,
            "attached": incident is not None}


class FakeTransport:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    async def call(self, tool, card):
        self.calls.append((tool, deepcopy(card)))
        response = self.replies.pop(0)
        if isinstance(response, Exception):
            card["context"]["mutated"] = True
            raise response
        return deepcopy(response)


@pytest.fixture
def saved(tmp_path):
    store = SQLiteEvidenceStore(tmp_path / "evidence.sqlite3")
    card = detection()
    store.save_card(card)
    return store, card, tmp_path / "receipts.sqlite3"


async def test_retry_uses_identical_saved_card_and_binds_incident(saved):
    store, card, receipts = saved
    transport = FakeTransport([TimeoutError("lost ACK"), ack(card)])
    result = await RcaReporter(store, receipts, transport=transport).report(card["msg_id"])
    assert result["status"] == "accepted"
    assert result["attempts"] == 2
    assert transport.calls == [("report_evidence", card)] * 2
    assert store.get_card(card["msg_id"]) == card
    assert store.get_evidence("A", START, END, incident_id=INC2) == []


async def test_level_zero_ack_is_persisted_even_without_incident(saved):
    store, card, receipts = saved
    transport = FakeTransport([ack(card, None)])
    first = await RcaReporter(store, receipts, transport=transport).report(card["msg_id"])
    reopened = SQLiteEvidenceStore(receipts.parent / "evidence.sqlite3")
    second = await RcaReporter(reopened, receipts, transport=transport).report(card["msg_id"])
    assert first["status"] == second["status"] == "accepted"
    assert second["cached"] is True
    assert second["attempts"] == 0
    assert len(transport.calls) == 1
    assert reopened.get_evidence("A", START, END, incident_id=INC2)


async def test_uncertain_delivery_is_not_recorded_as_success(saved):
    store, card, receipts = saved
    transport = FakeTransport([TimeoutError(), TimeoutError(), ack(card)])
    reporter = RcaReporter(store, receipts, transport=transport)
    assert (await reporter.report(card["msg_id"]))["status"] == "unknown"
    assert (await reporter.report(card["msg_id"]))["status"] == "accepted"
    assert len(transport.calls) == 3


async def test_rejection_is_reported_without_immediate_retry(saved):
    store, card, receipts = saved
    rejected = {"accepted": False, "msg_id": "rca-reject",
                "reply_to": card["msg_id"], "error": {"code": "unknown_incident"}}
    transport = FakeTransport([rejected])
    result = await RcaReporter(store, receipts, transport=transport).report(card["msg_id"])
    assert result["status"] == "rejected"
    assert len(transport.calls) == 1
    assert store.get_card(card["msg_id"]) == card


@pytest.mark.parametrize("field,value", [
    ("accepted", "true"), ("reply_to", "another-card"),
    ("service", "another-service"), ("incident_id", "bad-id"),
    ("level", True), ("attached", "false"),
])
async def test_invalid_ack_is_not_accepted_or_bound(saved, field, value):
    store, card, receipts = saved
    bad = {**ack(card), field: value}
    transport = FakeTransport([bad, bad, ack(card, None)])
    reporter = RcaReporter(store, receipts, transport=transport)
    assert (await reporter.report(card["msg_id"]))["status"] == "unknown"
    assert store.get_evidence("A", START, END, incident_id=INC2)
    assert (await reporter.report(card["msg_id"]))["status"] == "accepted"


async def test_receipts_are_scoped_to_destination(saved):
    store, card, receipts = saved
    transport = FakeTransport([ack(card, None), ack(card, None)])
    for url in ("http://first/mcp", "http://second/mcp"):
        result = await RcaReporter(store, receipts, url=url, transport=transport).report(card["msg_id"])
        assert result["cached"] is False
    assert len(transport.calls) == 2


async def test_local_receipt_failure_retries_original_card(saved, monkeypatch):
    store, card, receipts = saved
    transport = FakeTransport([ack(card), {**ack(card), "duplicate": True}])
    reporter = RcaReporter(store, receipts, transport=transport)
    original = reporter._remember

    def failed(*args):
        raise OSError("disk failure")

    monkeypatch.setattr(reporter, "_remember", failed)
    with pytest.raises(OSError):
        await reporter.report(card["msg_id"])
    monkeypatch.setattr(reporter, "_remember", original)
    assert (await reporter.report(card["msg_id"]))["status"] == "accepted"
    assert transport.calls == [("report_evidence", card)] * 2


async def test_conflicting_incident_is_not_recorded_as_success(saved):
    store, card, receipts = saved
    store.bind_incident(card["msg_id"], INC1)
    transport = FakeTransport([ack(card, INC2), ack(card, INC1)])
    reporter = RcaReporter(store, receipts, transport=transport)
    with pytest.raises(ValueError, match="다른 incident"):
        await reporter.report(card["msg_id"])
    assert (await reporter.report(card["msg_id"]))["cached"] is False
    assert store.get_card(card["msg_id"]) == card


async def test_timeout_is_bounded_and_missing_card_sends_nothing(saved):
    store, card, receipts = saved

    class SlowTransport:
        def __init__(self):
            self.count = 0

        async def call(self, tool, body):
            self.count += 1
            await asyncio.sleep(30)

    transport = SlowTransport()
    reporter = RcaReporter(store, receipts, transport=transport, timeout_s=0.03)
    with pytest.raises(KeyError):
        await reporter.report("missing")
    assert transport.count == 0
    assert (await reporter.report(card["msg_id"]))["status"] == "unknown"
    assert transport.count == 2


@pytest.mark.parametrize("opened", [False, True])
async def test_real_rca_http_ack_and_idempotent_retry(saved, monkeypatch, opened):
    import socket
    import uvicorn
    from mcp.server.fastmcp import FastMCP

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "agents" / "rca"))
    from rca import server as rca

    store, card, receipts = saved
    rca.reset()
    incident_id = None
    if opened:
        seed = make_card(
            msg_id="metric-seed", type="detection", source="metric", service="A",
            observed_at=END, burn_rate={"availability": {"1h": 15}},
        )
        incident_id = rca._report_evidence(seed)["incident_id"]
    # SDK의 HTTP session manager는 재시작할 수 없으므로 매 테스트마다 새로 만든다.
    mcp = FastMCP("rca-integration")
    mcp.add_tool(rca.report_evidence, name="report_evidence")
    app = mcp.streamable_http_app()
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(128)
    listener.setblocking(False)
    url = f"http://127.0.0.1:{listener.getsockname()[1]}/mcp"
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="on"))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        for _ in range(250):
            if server.started:
                break
            if task.done():
                await task
                raise RuntimeError("RCA 테스트 서버 시작 실패")
            await asyncio.sleep(0.02)
        assert server.started
        reporter = RcaReporter(store, receipts, url=url, timeout_s=5)
        first = await reporter.report(card["msg_id"])
        assert first["status"] == "accepted"
        assert first["response"]["incident_id"] == incident_id
        assert first["response"]["attached"] is opened
        if not opened:
            assert first["response"]["level"] == 0
        # 수신 확인 파일이 없는 다른 송신자도 같은 msg_id로 보내면 RCA가 중복 제거한다.
        again = await RcaReporter(
            store, receipts.with_name("other.sqlite3"), url=url, timeout_s=5,
        ).report(card["msg_id"])
        assert again["response"]["duplicate"] is True
        if opened:
            assert len(rca.store.incidents[incident_id].cards) == 2
        else:
            assert len(rca.store.kept["A"]) == 1
        assert (await reporter.report(card["msg_id"]))["cached"] is True
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=5)
        listener.close()
        rca.reset()