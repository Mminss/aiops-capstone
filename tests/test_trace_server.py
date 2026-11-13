import asyncio
import json
import socket
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
import uvicorn
import yaml
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from common.envelope import parse_card
from trace_agent import demo
from trace_agent.server import TraceQueryService, build_server


@pytest.fixture
def snapshot(tmp_path):
    config = tmp_path / "baseline.yaml"
    config.write_text(yaml.safe_dump({
        "version": "server-test-v1",
        "policy": {"min_sample_count": 2, "p95_ratio_threshold": 2.0,
                   "persistence_windows": 1},
        "baselines": [{
            "caller": caller, "callee": callee, "baseline_ready": True,
            "p95_ms": 100, "p99_ms": 150, "median_ms": 50, "mad_ms": 5,
        } for caller, callee in [(demo.ORDER, demo.PAYMENT), (demo.PAYMENT, demo.DATABASE)]],
    }), encoding="utf-8")
    manifest = demo.run_demo(tmp_path / "data", config,
                             now=datetime(2026, 11, 12, 0, 3, 30, tzinfo=timezone.utc))
    return tmp_path / "data" / "latest.json", manifest


@pytest_asyncio.fixture
async def live_server(snapshot):
    path, manifest = snapshot
    app = build_server(TraceQueryService(path), port=0).streamable_http_app()
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(128)
    listener.setblocking(False)
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="on"))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        for _ in range(250):
            if server.started:
                break
            if task.done():
                await task
                raise RuntimeError("테스트 서버가 시작되지 않았습니다")
            await asyncio.sleep(0.02)
        if not server.started:
            raise RuntimeError("테스트 서버 시작 시간 초과")
        yield f"http://127.0.0.1:{port}/mcp", manifest
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=5)
        listener.close()


@asynccontextmanager
async def connect(live_server):
    url, manifest = live_server
    async with httpx.AsyncClient(timeout=5) as client:
        async with streamable_http_client(url, http_client=client) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session, manifest


def arguments(manifest, **changes):
    result = {
        "service": demo.ORDER, "from": manifest["query_from"],
        "to": manifest["query_to"], "msg_id": "rca-request-test",
    }
    result.update(changes)
    return result


def response(result):
    assert result.isError is False
    if result.structuredContent is not None:
        return result.structuredContent
    return json.loads(next(part.text for part in result.content if part.type == "text"))


async def test_http_mcp_tool_schema_and_evidence_response(live_server):
    async with connect(live_server) as (session, manifest):
        listed = await session.list_tools()
        assert {tool.name for tool in listed.tools} == {"get_evidence", "check_trace_ids", "get_incident_summary"}
        properties = next(tool for tool in listed.tools if tool.name == "get_evidence").inputSchema["properties"]
        assert "from" in properties
        assert "from_" not in properties
        raw = response(await session.call_tool("get_evidence", arguments(manifest)))
        parsed, rejected = parse_card(raw)
        assert rejected is None
        assert parsed.type == "none"
        assert parsed.source == "trace"
        assert parsed.reply_to == "rca-request-test"
        assert len(parsed.evidence) == 1
        assert parsed.evidence[0].ev_code == "EV-12"
        assert parsed.context["run_id"] == manifest["run_id"]
        assert parsed.context["data_mode"] == "synthetic_replay"


async def test_repeated_queries_do_not_change_evidence_ids(live_server):
    async with connect(live_server) as (session, manifest):
        ids_path = Path(manifest["ids_path"])
        before = ids_path.read_bytes()
        first = response(await session.call_tool("get_evidence", arguments(manifest)))
        second = response(await session.call_tool("get_evidence", arguments(manifest)))
        assert first["evidence"] == second["evidence"]
        assert first["msg_id"] != second["msg_id"]
        assert ids_path.read_bytes() == before


async def test_missing_evidence_is_not_reported_as_normal(live_server):
    async with connect(live_server) as (session, manifest):
        raw = response(await session.call_tool("get_evidence", arguments(manifest, service="unknown")))
        assert raw["evidence"] == []
        assert raw["context"]["status"] == "no_evidence"


@pytest.mark.parametrize("case", ["reversed", "naive", "top_n", "incident"])
async def test_invalid_request_returns_tool_error(live_server, case):
    async with connect(live_server) as (session, manifest):
        changes = {
            "reversed": {"from": manifest["query_to"], "to": manifest["query_from"]},
            "naive": {"from": "2026-11-12T00:00:00"},
            "top_n": {"top_n": 0},
            "incident": {"incident_id": "wrong-id"},
        }[case]
        result = await session.call_tool("get_evidence", arguments(manifest, **changes))
        assert result.isError is True
        assert response(await session.call_tool("get_evidence", arguments(manifest)))["evidence"]


def test_missing_database_is_not_silently_created(snapshot):
    path, manifest = snapshot
    missing = path.parent / "missing.sqlite3"
    manifest["database_path"] = str(missing)
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(FileNotFoundError):
        TraceQueryService(path)
    assert not missing.exists()


def test_non_demo_manifest_is_rejected(snapshot):
    path, manifest = snapshot
    manifest["mode"] = "other"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError):
        TraceQueryService(path)
