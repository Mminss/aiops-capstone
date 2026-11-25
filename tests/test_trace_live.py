import asyncio
import base64
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.fastmcp import FastMCP

from aiops_common.envelope import IdGen, to_iso
from common.envelope import parse_card
from trace_agent.live import LiveAnalyzer, LoggedRcaTransport, SERVICES, calibrated_settings, service_query
from trace_agent.live_query import LiveQueryService
from trace_agent.live_state import LiveStore
from trace_agent.reporter import RcaReporter
from trace_agent.span import CommonSpan
from trace_agent.server import build_server
from trace_agent.tempo import TempoQueryClient
from trace_agent.topology import build_topology


START = datetime(2026, 11, 23, 0, 0, tzinfo=timezone.utc)
WIDTH = timedelta(seconds=30)
INCIDENT = "INC-20261123-001"


def points(at=START, slow=None):
    tid = f"{int(at.timestamp()):032x}"
    rows = [CommonSpan(trace_id=tid, span_id="0000000000000001", service="ts-travel-service",
                       operation="request", start_ts=at, duration_ms=500.0)]
    for index, service in enumerate((*SERVICES, "ts-travel-service")):
        for sample in range(6):
            rows.append(CommonSpan(
                trace_id=tid, span_id=f"{2 + index * 6 + sample:016x}", parent_span_id=rows[0].span_id,
                service=service, operation="request", start_ts=at + timedelta(milliseconds=sample),
                duration_ms=140.0 if service == slow else 12.0,
            ))
    return rows


def settings():
    return calibrated_settings(list(build_topology(points()).edge_observations) * 4, SERVICES)


def encode(spans):
    groups = {}
    for span in spans:
        ns = int(span.start_ts.timestamp()) * 10**9 + span.start_ts.microsecond * 1000
        groups.setdefault(span.service, []).append({
            "traceId": base64.b64encode(bytes.fromhex(span.trace_id)).decode(),
            "spanId": base64.b64encode(bytes.fromhex(span.span_id)).decode(),
            "parentSpanId": base64.b64encode(bytes.fromhex(span.parent_span_id)).decode() if span.parent_span_id else "",
            "name": span.operation, "status": {}, "startTimeUnixNano": str(ns),
            "endTimeUnixNano": str(ns + int(span.duration_ms * 10**6)),
        })
    return {"batches": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
                         "instrumentationLibrarySpans": [{"spans": rows}]} for service, rows in groups.items()]}


class Fixture:
    slow = None
    unavailable = False

    def __init__(self):
        self.rows = points()
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        if self.unavailable:
            return httpx.Response(503)
        if request.url.path == "/api/search":
            assert request.url.params["q"] == service_query(SERVICES)
            at = datetime.fromtimestamp(int(request.url.params["start"]), timezone.utc)
            self.rows = points(at, self.slow)
            return httpx.Response(200, json={"traces": [{"traceID": self.rows[0].trace_id.lstrip("0")}], "metrics": {}})
        return httpx.Response(200, json=encode(self.rows))


def setup(tmp_path):
    fixture = Fixture()
    client = TempoQueryClient("http://tempo.invalid", transport=httpx.MockTransport(fixture))
    store = LiveStore(tmp_path / "trace.sqlite3")
    events = []
    emit = lambda event, **fields: events.append({"event": event, **fields})
    metric = AsyncMock()

    async def context(service, start, end):
        return {"service": service, "window": {"from": to_iso(start), "to": to_iso(end)},
                "cpu_cores": 0.4, "mem_mib": 640.0, "job_type": "service"}
    metric.get_context.side_effect = context
    analyzer = LiveAnalyzer(client, store, settings(), IdGen("trace", tmp_path / "ids.json"), emit, metric=metric)
    return fixture, store, client, events, emit, analyzer


@pytest.mark.asyncio
@pytest.mark.parametrize("service", SERVICES)
async def test_tempo_to_callee_card_ack_and_knowledge_summary(tmp_path, service):
    fixture, store, client, events, emit, analyzer = setup(tmp_path)
    await analyzer.process(START, START + WIDTH)
    fixture.slow = service
    await analyzer.process(START + WIDTH, START + 2 * WIDTH)
    await analyzer.process(START + 2 * WIDTH, START + 3 * WIDTH)
    ids = store.pending_reports("rca", START + 4 * WIDTH)
    assert len(ids) == 1
    card = store.get_card(ids[0])
    assert parse_card(card)[1] is None and card["service"] == service
    data = card["evidence"][0]["data"]
    assert data["caller"] == "ts-travel-service" and data["callee"] == service
    assert data["unset_span_count"] == 6 and data["error_span_count"] == 0
    assert data["metric_context"]["service"] == service
    assert data["baseline"]["p95_ms"] == 12.0 and data["p95_ms"] == 140.0

    transport = AsyncMock()
    transport.call.return_value = {"msg_id": "rca-ack", "reply_to": ids[0], "accepted": True,
                                   "service": service, "incident_id": INCIDENT, "level": 1, "attached": True}
    reporter = RcaReporter(store, tmp_path / "trace.sqlite3", url="rca",
                           transport=LoggedRcaTransport(transport, emit))
    assert (await reporter.report(ids[0]))["status"] == "accepted"
    assert (await reporter.report(ids[0]))["cached"] is True
    assert transport.call.call_count == 1
    assert not store.pending_reports("rca", START + 4 * WIDTH)

    query = LiveQueryService(store, client, emit)
    evidence = query.get_evidence(service, to_iso(START), to_iso(START + 3 * WIDTH), incident_id=INCIDENT, msg_id="req-1")
    assert evidence["reply_to"] == "req-1" and evidence["evidence"] == card["evidence"]
    summary = query.get_incident_summary(INCIDENT, service, to_iso(START), to_iso(START + 3 * WIDTH))
    assert parse_card(summary)[1] is None
    assert summary["context"]["data"]["association_status"] == "confirmed"
    assert summary["context"]["data"]["evidence_summary"][0]["caller"] == "ts-travel-service"
    assert summary["context"]["coverage"]["complete"] is True
    before = (tmp_path / "ids.json").read_bytes()
    await analyzer.process(START + 2 * WIDTH, START + 3 * WIDTH)
    assert (tmp_path / "ids.json").read_bytes() == before
    assert {e["event"] for e in events} >= {"tempo_received", "card_created", "card_sent", "rca_response_received", "mcp_response_sent"}


@pytest.mark.asyncio
async def test_normal_does_not_invent_latency_or_travel_card(tmp_path):
    fixture, store, client, events, emit, analyzer = setup(tmp_path)
    for n in range(4):
        await analyzer.process(START + n * WIDTH, START + (n + 1) * WIDTH)
    assert not store.pending_reports("rca", START + 5 * WIDTH)
    assert not any(e["service"] == "ts-travel-service" for e in events if e["event"] == "edge_assessed")
    query = LiveQueryService(store, client, emit)
    summary = query.get_incident_summary(INCIDENT, SERVICES[0], to_iso(START), to_iso(START + 4 * WIDTH))
    assert summary["context"]["data"]["counts"]["trace_count"] == 4
    assert summary["context"]["data"]["request_path"][0]["services"][0] == "ts-travel-service"


@pytest.mark.asyncio
async def test_lookup_tempo_miss_and_unknown_preserve_query_state(tmp_path):
    fixture, store, client, events, emit, analyzer = setup(tmp_path)
    query = LiveQueryService(store, client, emit)
    tid = fixture.rows[0].trace_id
    result = await query.check_trace_ids([tid.lstrip("0")], SERVICES[0], msg_id="log-1")
    row = result["context"]["results"][0]
    assert row["found"] and row["span_status"] == "UNSET" and row["trace_id"] == tid.lstrip("0")
    assert not (tmp_path / "ids.json").exists() and not store.spans_for_ids([tid])
    assert result["reply_to"] == "log-1"
    fixture.unavailable = True
    result = await query.check_trace_ids([tid], SERVICES[0])
    assert result["context"]["status"] == "partial"
    assert result["context"]["results"][0]["lookup_status"] == "unavailable"


def test_calibration_needs_samples_and_covers_all_target_services():
    with pytest.raises(ValueError, match="표본"):
        calibrated_settings(build_topology(points()).edge_observations, SERVICES)
    assert {row.callee for row in settings().baselines} == set(SERVICES)


@pytest.mark.asyncio
async def test_storage_retry_keeps_original_card_ids(tmp_path, monkeypatch):
    fixture, store, client, events, emit, analyzer = setup(tmp_path)
    fixture.slow = SERVICES[0]
    await analyzer.process(START, START + WIDTH)
    original = store.save_card
    monkeypatch.setattr(store, "save_card", lambda _: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(OSError):
        await analyzer.process(START + WIDTH, START + 2 * WIDTH)
    before = (tmp_path / "ids.json").read_bytes()
    monkeypatch.setattr(store, "save_card", original)
    await analyzer.process(START + WIDTH, START + 2 * WIDTH)
    assert (tmp_path / "ids.json").read_bytes() == before
    assert len(store.pending_reports("rca", START + 4 * WIDTH)) == 1


def test_missing_window_is_not_complete_coverage(tmp_path):
    _, store, client, _, emit, _ = setup(tmp_path)
    store.finish_window(START, START + WIDTH, "unavailable")
    result = LiveQueryService(store, client, emit).get_evidence(SERVICES[0], to_iso(START), to_iso(START + WIDTH))
    assert result["context"]["status"] == "unavailable"
    assert result["context"]["coverage"]["unavailable_windows"] == 1


@asynccontextmanager
async def running(app):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(128)
    listener.setblocking(False)
    url = f"http://127.0.0.1:{listener.getsockname()[1]}/mcp"
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="on"))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        async with asyncio.timeout(5):
            while not server.started:
                if task.done():
                    task.result()
                await asyncio.sleep(0.01)
        yield url
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 5)
        listener.close()


def response(result):
    assert result.isError is False
    return result.structuredContent if result.structuredContent is not None else json.loads(result.content[0].text)


@pytest.mark.asyncio
async def test_http_three_tools_show_new_data_and_rca_transport_ack(tmp_path):
    # HTTP MCP는 실제로 띄우되, 조치 파이프라인 대신 수신 응답 대역을 쓴다.
    opened = INCIDENT
    fixture, store, client, events, emit, analyzer = setup(tmp_path)
    query = LiveQueryService(store, client, emit)
    mcp = build_server(query)
    peer = FastMCP("rca", stateless_http=True)
    received = {}
    @peer.tool()
    def report_evidence(card: dict) -> dict:
        assert parse_card(card)[1] is None
        received[card["msg_id"]] = card
        return {"accepted": True, "msg_id": "rca-http-ack", "reply_to": card["msg_id"],
                "service": card["service"], "incident_id": opened, "level": 1, "attached": True}
    try:
        async with running(mcp.streamable_http_app()) as url, running(peer.streamable_http_app()) as rca_url:
            async with httpx.AsyncClient(timeout=5) as http:
                async with streamable_http_client(url, http_client=http) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        assert {t.name for t in (await session.list_tools()).tools} == {
                            "get_evidence", "check_trace_ids", "get_incident_summary"}
                        args = {"service": SERVICES[1], "from": to_iso(START), "to": to_iso(START + 3 * WIDTH), "msg_id": "rca-query"}
                        assert not response(await session.call_tool("get_evidence", args))["evidence"]
                        fixture.slow = SERVICES[1]
                        await analyzer.process(START, START + WIDTH)
                        await analyzer.process(START + WIDTH, START + 2 * WIDTH)
                        mid = store.pending_reports(rca_url, START + 3 * WIDTH)[0]
                        reporter = RcaReporter(store, tmp_path / "trace.sqlite3", url=rca_url, timeout_s=5)
                        ack = await reporter.report(mid)
                        assert ack["status"] == "accepted" and ack["response"]["incident_id"] == opened
                        evidence = response(await session.call_tool("get_evidence", args))
                        assert evidence["reply_to"] == "rca-query" and len(evidence["evidence"]) == 1
                        lookup = response(await session.call_tool("check_trace_ids", {
                            "service": SERVICES[1], "trace_ids": [fixture.rows[0].trace_id], "msg_id": "log-query"}))
                        assert lookup["context"]["results"][0]["found"] is True
                        summary = response(await session.call_tool("get_incident_summary", {
                            **args, "incident_id": opened, "msg_id": "knowledge-query"}))
                        assert summary["reply_to"] == "knowledge-query"
                        assert summary["context"]["data"]["counts"]["confirmed_evidence_count"] == 1
                        assert len(received) == 1
                        from trace_agent.live import check_mcp
                        await check_mcp(url)
    finally:
        pass


@pytest.mark.asyncio
async def test_lookup_deadline_is_bounded_and_coverage_query_is_responsive(tmp_path):
    fixture, store, client, events, emit, analyzer = setup(tmp_path)
    entered = asyncio.Event()
    async def slow(_):
        entered.set()
        await asyncio.sleep(30)
    client.get_trace = slow
    query = LiveQueryService(store, client, emit)
    task = asyncio.create_task(query.check_trace_ids([fixture.rows[0].trace_id], SERVICES[0]))
    await entered.wait()
    evidence = query.get_evidence(SERVICES[0], to_iso(START), to_iso(START + WIDTH))
    assert evidence["context"]["status"] == "unavailable" and not task.done()
    async with asyncio.timeout(5):
        result = await task
    assert result["context"]["results"][0]["lookup_status"] == "unavailable"


@pytest.mark.asyncio
async def test_metric_failure_and_unbound_ack_do_not_block_or_confirm_incident(tmp_path):
    fixture, store, client, events, emit, analyzer = setup(tmp_path)
    analyzer.metric.get_context.side_effect = RuntimeError("metric down")
    fixture.slow = SERVICES[0]
    for n in range(2):
        await analyzer.process(START + n * WIDTH, START + (n + 1) * WIDTH)
    mid = store.pending_reports("rca", START + 3 * WIDTH)[0]
    card = store.get_card(mid)
    assert card["evidence"][0]["data"]["metric_context"] is None
    transport = AsyncMock()
    transport.call.return_value = {"accepted": True, "msg_id": "ack", "reply_to": mid,
                                   "service": SERVICES[0], "incident_id": None, "level": 0, "attached": False}
    reporter = RcaReporter(store, tmp_path / "trace.sqlite3", url="rca", transport=transport)
    await reporter.report(mid)
    result = LiveQueryService(store, client, emit).get_incident_summary(
        INCIDENT, SERVICES[0], to_iso(START), to_iso(START + 2 * WIDTH))
    assert result["context"]["data"]["association_status"] == "unconfirmed"
    assert result["context"]["data"]["counts"]["confirmed_evidence_count"] == 0
    assert any(e["event"] == "metric_context_unavailable" for e in events)


@pytest.mark.asyncio
async def test_saturated_or_partial_search_never_creates_healthy_window(tmp_path):
    fixture, store, client, events, emit, analyzer = setup(tmp_path)
    from trace_agent.tempo import TempoQueryError
    for body in ({"traces": [], "metrics": {}, "partial": True},
                 {"traces": [{"traceID": "a"}] * 100, "metrics": {}}):
        analyzer.client = TempoQueryClient("http://tempo.invalid", transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json=body)))
        with pytest.raises(TempoQueryError):
            await analyzer.process(START, START + WIDTH)
        assert not store.window_done(START, START + WIDTH)
        assert not store.pending_reports("rca", START + WIDTH)


def test_pruning_preserves_cards_and_full_parent_chains(tmp_path):
    _, store, _, _, _, _ = setup(tmp_path)
    old = points(START - timedelta(days=2))
    recent = points(START)
    store.save_spans(old + recent)
    store.prune(START - timedelta(days=1))
    assert not store.spans_for_ids([old[0].trace_id])
    assert len(store.spans_for_ids([recent[0].trace_id])) == len(recent)


@pytest.mark.asyncio
async def test_gap_policy_continues_after_three_failed_reads(tmp_path, monkeypatch):
    import trace_agent.live as live
    from trace_agent.tempo import TempoQueryError
    _, store, _, events, emit, analyzer = setup(tmp_path)
    calls = []
    async def unavailable(start, end):
        calls.append((start, end))
        if len(calls) == 4:
            raise asyncio.CancelledError()
        raise TempoQueryError("tempo down")
    analyzer.process = unavailable
    ticks = iter([START + 3 * WIDTH])
    monkeypatch.setattr(live, "now_utc", lambda: next(ticks, START + 5 * WIDTH))
    async def no_delay(_):
        pass
    monkeypatch.setattr(live.asyncio, "sleep", no_delay)
    with pytest.raises(asyncio.CancelledError):
        await live.collect_loop(analyzer, window_s=30, settle_s=15, poll_s=5)
    assert calls[0] == calls[1] == calls[2]
    assert calls[3][0] == calls[0][1]
    coverage = store.coverage(*calls[0])
    assert coverage["unavailable_windows"] == 1 and not coverage["complete"]


@pytest.mark.asyncio
async def test_calibrate_freezes_actual_window_data_to_loadable_settings(tmp_path, monkeypatch):
    import trace_agent.live as live
    from trace_agent.baseline import load_baseline_settings
    _, _, client, _, emit, _ = setup(tmp_path)
    monkeypatch.setattr(live, "TempoQueryClient", lambda _: client)
    async def no_delay(_):
        pass
    monkeypatch.setattr(live.asyncio, "sleep", no_delay)
    path = tmp_path / "normal.json"
    args = SimpleNamespace(tempo_url="http://tempo.invalid", end=to_iso(START + 4 * WIDTH),
                           settle_s=15, window_s=30, minutes=2, services=SERVICES, limit=100, baseline=path)
    await live.calibrate(args, emit)
    saved = load_baseline_settings(path)
    assert saved.version.endswith("-w30") and len(saved.baselines) == 3
    assert all(b.p95_ms == 12.0 and b.baseline_ready for b in saved.baselines)


def test_timeline_exports_actual_event_times_as_csv(tmp_path, capsys):
    import csv
    import io
    from trace_agent.live import configure_logging, export_timeline
    emit = configure_logging(tmp_path)
    emit("card_sent", msg_id="tr-test", service=SERVICES[0])
    emit("rca_response_received", msg_id="tr-test", incident_id=INCIDENT)
    export_timeline(tmp_path)
    rows = list(csv.DictReader(io.StringIO(capsys.readouterr().out)))
    assert [r["event"] for r in rows] == ["card_sent", "rca_response_received"]
    assert all(r["at"].endswith("Z") and r["msg_id"] == "tr-test" for r in rows)


@pytest.mark.asyncio
async def test_delivery_unknown_waits_before_same_id_retry(tmp_path):
    fixture, store, client, events, emit, analyzer = setup(tmp_path)
    fixture.slow = SERVICES[0]
    for n in range(2):
        await analyzer.process(START + n * WIDTH, START + (n + 1) * WIDTH)
    now = START + 3 * WIDTH
    mid = store.pending_reports("rca", now)[0]
    store.delivery_result(mid, "unknown", now)
    assert store.pending_reports("rca", now + timedelta(seconds=29)) == []
    assert store.pending_reports("rca", now + timedelta(seconds=30)) == [mid]
    store.delivery_result(mid, "rejected", now)
    assert store.pending_reports("rca", now + timedelta(hours=1)) == []


@pytest.mark.asyncio
async def test_run_command_serves_mcp_while_collecting_and_stops_its_workers(tmp_path, monkeypatch):
    import trace_agent.live as live
    from trace_agent.baseline import load_baseline_settings
    fixture, _, client, events, emit, _ = setup(tmp_path)
    normal = tmp_path / "normal.json"
    normal.write_text(settings().model_dump_json(), encoding="utf-8")
    monkeypatch.setattr(live, "TempoQueryClient", lambda _: client)
    monkeypatch.setattr(live, "now_utc", lambda: START + 3 * WIDTH)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(128)
    listener.setblocking(False)
    url = f"http://127.0.0.1:{listener.getsockname()[1]}/mcp"
    server = None
    def build(query, *, host, port):
        nonlocal server
        assert host == "127.0.0.1"
        mcp = build_server(query, host=host, port=port)
        server = uvicorn.Server(uvicorn.Config(mcp.streamable_http_app(), log_level="error", lifespan="on"))
        async def serve():
            await server.serve(sockets=[listener])
        mcp.run_streamable_http_async = serve
        return mcp
    monkeypatch.setattr(live, "build_server", build)
    args = SimpleNamespace(baseline=normal, window_s=30, services=list(SERVICES), data_dir=tmp_path,
                           tempo_url="http://tempo.invalid", metric_url="http://127.0.0.1:1/mcp",
                           rca_url="http://127.0.0.1:1/mcp", id_state=tmp_path / "ids.json", limit=100,
                           port=8103, settle_s=15, poll_s=0.01)
    task = asyncio.create_task(live.run_service(args, emit))
    try:
        async with asyncio.timeout(5):
            while server is None or not server.started:
                if task.done():
                    task.result()
                await asyncio.sleep(0.01)
        await live.check_mcp(url)
        assert any(e["event"] == "tempo_received" for e in events)
        assert not task.done()
    finally:
        if server:
            server.should_exit = True
        await asyncio.wait_for(task, 5)
        listener.close()
    assert events[-1]["event"] == "live_stopped"
