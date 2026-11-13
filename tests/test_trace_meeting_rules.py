"""11/9 합의의 봉투·도구·재시도 총 시간 제한 회귀 검사."""

import asyncio
from copy import deepcopy
from pathlib import Path

import httpx
import pytest

from common.envelope import parse_card
from common.mocks.mock_server import MockServer
import aiops_common.rca_client as common_rca
import trace_agent.client as query_client
import trace_agent.mcp_retry as retry
import trace_agent.reporter as reporter_module
from trace_agent.client import TraceClientError, TraceMcpClient
from trace_agent.reporter import RcaReporter
from test_trace_reporter import FakeTransport, ack, saved  # noqa: F401
from test_trace_server import live_server, snapshot  # noqa: F401
from test_trace_store import detection


@pytest.mark.parametrize("basis", ["trend", "pattern", "case", None])
def test_registered_basis_values_are_accepted(basis):
    card = detection()
    card["basis"] = basis
    parsed, rejected = parse_card(card)
    assert rejected is None
    assert parsed.basis == basis


@pytest.mark.parametrize("basis", ["rule", "", 123])
def test_unregistered_basis_is_rejected(basis):
    card = detection()
    card["basis"] = basis
    parsed, rejected = parse_card(card)
    assert parsed is None
    assert rejected["error"]["field"] == "basis"


def test_structured_evidence_uses_data_and_rejects_case_key():
    card = detection()
    item = card["evidence"][0]
    item["case"] = item.pop("data")
    parsed, rejected = parse_card(card)
    assert parsed is None
    assert rejected["error"]["field"] == "evidence.0.case"


async def test_shared_trace_mock_advertises_only_supported_tool():
    server = MockServer("trace", 0)
    assert {tool.name for tool in await server.list_tools()} == {"get_evidence"}
    raw = await server.call_tool("get_evidence", {})
    card, rejected = parse_card(raw)
    assert rejected is None
    item = card.evidence[0]
    assert item.ev_code == "EV-12"
    assert {"caller", "callee", "p95_ms", "p99_ms", "baseline", "window",
            "sample_count", "error_span_count", "representative_trace_id",
            "metric_context"} <= item.data.keys()


@pytest.mark.parametrize("first_failure", [False, True])
async def test_reporter_shares_total_budget_and_never_records_timeout(
    saved, monkeypatch, first_failure,
):
    store, card, receipts = saved
    monkeypatch.setattr(retry, "MAX_TOTAL_S", 0.12)
    calls = []

    class SlowTransport:
        async def call(self, tool, payload):
            calls.append(deepcopy(payload))
            if first_failure and len(calls) == 1:
                await asyncio.sleep(0.02)
                raise OSError("temporary failure")
            await asyncio.sleep(30)

    reporter = RcaReporter(store, receipts, timeout_s=30, transport=SlowTransport())
    started = asyncio.get_running_loop().time()
    async with asyncio.timeout(1):
        result = await reporter.report(card["msg_id"])
    assert asyncio.get_running_loop().time() - started < 0.8
    assert result["status"] == "unknown"
    assert result["attempts"] == (2 if first_failure else 1)
    assert "호출 총합" in result["reason"]
    assert all(sent == card for sent in calls)
    reporter.transport = FakeTransport([ack(card, None)])
    assert (await reporter.report(card["msg_id"]))["cached"] is False


async def test_trace_reader_caps_large_timeout_including_initialization(monkeypatch):
    monkeypatch.setattr(retry, "MAX_TOTAL_S", 0.12)

    async def stalled(request):
        await asyncio.sleep(30)
        return httpx.Response(500)

    original = httpx.AsyncClient
    monkeypatch.setattr(query_client.httpx, "AsyncClient", lambda **kwargs: original(
        transport=httpx.MockTransport(stalled), **kwargs,
    ))
    async with asyncio.timeout(1):
        with pytest.raises(TraceClientError, match="확인 불가.*호출 총합"):
            await TraceMcpClient(timeout_s=30).get_evidence(
                "A", "2026-11-12T00:00:00.000Z", "2026-11-12T00:01:00.000Z",
            )


async def test_trace_reader_retry_keeps_identical_application_request(live_server, monkeypatch):
    url, manifest = live_server
    original = query_client.ClientSession.call_tool
    calls = []

    async def lost_first_reply(self, name, arguments, **kwargs):
        calls.append(deepcopy(arguments))
        response = await original(self, name, arguments, **kwargs)
        if len(calls) == 1:
            raise OSError("reply lost after server processed request")
        return response

    monkeypatch.setattr(query_client.ClientSession, "call_tool", lost_first_reply)
    response = await TraceMcpClient(url).get_evidence(
        "ts-order-service", manifest["query_from"], manifest["query_to"],
    )
    assert len(calls) == 2
    assert calls[0] == calls[1]
    assert response["reply_to"] == calls[0]["msg_id"]


async def test_caller_cancellation_is_not_swallowed():
    async def stalled():
        await asyncio.sleep(30)

    task = asyncio.create_task(retry.call_with_retry(stalled, timeout_s=10))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_shared_rca_client_retries_with_remaining_total_budget(monkeypatch):
    monkeypatch.setattr(common_rca, "MAX_CALL_S", 0.12)
    calls = []

    class SlowTransport:
        async def call(self, tool, payload):
            calls.append(deepcopy(payload))
            if len(calls) == 1:
                await asyncio.sleep(0.02)
                raise OSError("temporary failure")
            await asyncio.sleep(30)

    card = detection()
    async with asyncio.timeout(1):
        result = await common_rca.RcaClient(SlowTransport()).report_evidence(card)
    assert result is None
    assert calls == [card, card]


async def test_unknown_incident_recovery_does_not_reset_time_budget(monkeypatch):
    monkeypatch.setattr(common_rca, "MAX_CALL_S", 0.12)
    calls = []

    class RecoveringTransport:
        async def call(self, tool, payload):
            calls.append(deepcopy(payload))
            if len(calls) == 1:
                await asyncio.sleep(0.02)
                return {"accepted": False, "error": {"code": "unknown_incident"}}
            await asyncio.sleep(30)

    client = common_rca.RcaClient(RecoveringTransport())
    client.incidents.remember("A", "INC-20261112-001")
    async with asyncio.timeout(1):
        assert await client.report_evidence(detection()) is None
    assert len(calls) == 2
    assert calls[0]["msg_id"] == calls[1]["msg_id"]
    assert calls[0]["incident_id"] == "INC-20261112-001"
    assert calls[1]["incident_id"] is None


async def test_rca_outbound_client_shares_total_budget(monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "agents" / "rca"))
    from rca import clients

    monkeypatch.setattr(clients, "MAX_TIMEOUT_S", 0.12)
    calls = []

    async def delayed(url, tool, args):
        calls.append(deepcopy(args))
        if len(calls) == 1:
            await asyncio.sleep(0.02)
            raise OSError("temporary failure")
        await asyncio.sleep(30)

    monkeypatch.setattr(clients, "_call_once", delayed)
    async with asyncio.timeout(1):
        assert await clients.acall("trace", "get_evidence", timeout_s=30,
                                   service="A", msg_id="rca-budget-test") is None
    assert len(calls) == 2 and calls[0] == calls[1]
    assert "확인 불가" in capsys.readouterr().out


def test_unknown_delivery_prints_agreed_status(monkeypatch, capsys):
    async def failed(*args, **kwargs):
        return [{"msg_id": "tr-test", "status": "unknown", "attempts": 1,
                 "response": None, "reason": "total budget expired"}]

    monkeypatch.setattr(reporter_module, "report_demo", failed)
    with pytest.raises(SystemExit) as exited:
        reporter_module.main([])
    assert exited.value.code == 1
    assert "확인 불가" in capsys.readouterr().out
