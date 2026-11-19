import asyncio
import socket
from pathlib import Path

import httpx
import pytest

import trace_agent.client as client_module
from trace_agent.client import TraceClientError, TraceMcpClient, query_demo
from trace_agent.demo import ORDER
from trace_agent.server import TraceQueryService

# 이전 단계의 실제 HTTP 서버 fixture를 재사용한다.
from test_trace_server import live_server, snapshot  # noqa: F401


async def test_client_receives_stored_evidence_without_changing_ids(live_server):
    url, manifest = live_server
    ids = Path(manifest["ids_path"])
    before = ids.read_bytes()
    card = await TraceMcpClient(url).get_evidence(
        ORDER, manifest["query_from"], manifest["query_to"],
        expected_run_id=manifest["run_id"],
    )
    assert card["reply_to"].startswith("tr-query-")
    assert card["evidence"][0]["ev_code"] == "EV-12"
    assert card["context"]["status"] == "evidence_available"
    assert ids.read_bytes() == before


async def test_client_empty_result_is_no_evidence(live_server):
    url, manifest = live_server
    card = await TraceMcpClient(url).get_evidence(
        "missing-service", manifest["query_from"], manifest["query_to"],
    )
    assert card["evidence"] == []
    assert card["context"]["status"] == "no_evidence"


async def test_tool_error_is_raised_and_server_remains_usable(live_server):
    url, manifest = live_server
    client = TraceMcpClient(url)
    with pytest.raises(TraceClientError, match="get_evidence 요청 오류"):
        await client.get_evidence(
            ORDER, manifest["query_from"], manifest["query_to"], top_n=0,
        )
    assert (await client.get_evidence(
        ORDER, manifest["query_from"], manifest["query_to"],
    ))["evidence"]


async def test_query_demo_uses_manifest(snapshot, live_server):
    path, manifest = snapshot
    url, _ = live_server
    card = await query_demo(path, url=url)
    assert card["context"]["run_id"] == manifest["run_id"]
    assert card["service"] == ORDER


async def test_different_run_requires_server_restart(live_server):
    url, manifest = live_server
    with pytest.raises(TraceClientError, match="같은 manifest로 다시 시작"):
        await TraceMcpClient(url).get_evidence(
            ORDER, manifest["query_from"], manifest["query_to"],
            expected_run_id="a-different-run",
        )


@pytest.mark.parametrize("field,value", [
    ("reply_to", "wrong-request"), ("service", "wrong-service"),
    ("source", "log"), ("type", "detection"),
])
async def test_response_must_match_query(live_server, monkeypatch, field, value):
    original = TraceQueryService.get_evidence

    def changed(self, *args, **kwargs):
        card = original(self, *args, **kwargs)
        card[field] = value
        return card

    monkeypatch.setattr(TraceQueryService, "get_evidence", changed)
    url, manifest = live_server
    with pytest.raises(TraceClientError):
        await TraceMcpClient(url).get_evidence(
            ORDER, manifest["query_from"], manifest["query_to"],
        )


async def test_unavailable_server_has_actionable_error():
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
        with pytest.raises(TraceClientError, match="서버가 실행 중인지|실행 중인지 확인"):
            await TraceMcpClient(f"http://127.0.0.1:{port}/mcp").get_evidence(
                ORDER, "2026-11-12T00:00:00.000Z", "2026-11-12T00:01:00.000Z",
            )


async def test_timeout_covers_session_initialization(monkeypatch):
    async def stalled(request):
        await asyncio.sleep(30)
        return httpx.Response(500)

    original = httpx.AsyncClient
    monkeypatch.setattr(client_module.httpx, "AsyncClient", lambda **kwargs: original(
        transport=httpx.MockTransport(stalled), **kwargs,
    ))
    with pytest.raises(TraceClientError, match="응답 시간 초과"):
        await TraceMcpClient(timeout_s=0.05).get_evidence(
            ORDER, "2026-11-12T00:00:00.000Z", "2026-11-12T00:01:00.000Z",
        )