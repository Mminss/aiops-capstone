"""Regression checks for 11/26 lag, MCP stalls, and sparse auth traffic."""

import asyncio
from datetime import datetime, timedelta
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from aiops_common.envelope import IdGen, to_iso
from trace_agent.live import LiveAnalyzer, SERVICES, calibrated_settings
from trace_agent.live_config import BaselineGroup, load_groups, save_groups, service_windows
from trace_agent.live_query import LiveQueryService
from trace_agent.live_state import LiveStore
from trace_agent.server import build_server
from trace_agent.tempo import TempoQueryClient
from trace_agent.topology import build_topology

from test_trace_live import START, WIDTH, INCIDENT, points, encode, setup, running, response


def sparse_points(at, slow=None):
    rows = points(at, slow)
    auth = [r for r in rows if r.service == SERVICES[1]]
    return [r for r in rows if r.service != SERVICES[1]] + auth[:2]


class SparseTraffic:
    def __init__(self):
        self.rows = []
        self.bodies = {}
        self.slow = None

    def __call__(self, request):
        if request.url.path == "/api/search":
            at = START.fromtimestamp(int(request.url.params["start"]), START.tzinfo)
            width = int(request.url.params["end"]) - int(request.url.params["start"])
            ids = []
            for offset in range(0, width, 10):
                rows = sparse_points(at + timedelta(seconds=offset), self.slow)
                self.bodies[rows[0].trace_id] = encode(rows)
                ids.append(rows[0].trace_id)
            return httpx.Response(200, json={"traces": [{"traceID": tid} for tid in ids]})
        return httpx.Response(200, json=self.bodies[request.url.path.rsplit("/", 1)[1]])


def mixed_setup(tmp_path):
    traffic = SparseTraffic()
    client = TempoQueryClient("http://tempo.invalid", transport=httpx.MockTransport(traffic))
    windows = {SERVICES[0]: 10, SERVICES[1]: 60, SERVICES[2]: 10}
    observations = list(build_topology(sparse_points(START)).edge_observations) * 20
    groups = [BaselineGroup(width, tuple(s for s, w in windows.items() if w == width),
                            calibrated_settings(observations, tuple(s for s, w in windows.items() if w == width), window_s=width))
              for width in (10, 60)]
    store = LiveStore(tmp_path / "live.sqlite3")
    events = []
    emit = lambda event, **fields: events.append({"event": event, **fields})
    ids = IdGen("trace", tmp_path / "ids.json")
    analyzers = {g.window_s: LiveAnalyzer(client, store.scoped(g.services), g.settings, ids, emit,
                                         services=g.services) for g in groups}
    return traffic, client, store, events, emit, analyzers, groups


@pytest.mark.asyncio
async def test_overloaded_collector_moves_to_latest_and_marks_the_gap(tmp_path, monkeypatch):
    import trace_agent.live as live
    _, store, _, events, _, analyzer = setup(tmp_path)
    clock = [START + timedelta(seconds=120)]
    calls = []
    monkeypatch.setattr(live, "now_utc", lambda: clock[0])

    async def process(start, end):
        calls.append((start, end))
        if len(calls) == 1:
            clock[0] += timedelta(seconds=95)
        else:
            raise asyncio.CancelledError()

    analyzer.process = process
    with pytest.raises(asyncio.CancelledError):
        await live.collect_loop(analyzer, window_s=10, settle_s=15, poll_s=5, max_lag_s=20)
    assert calls[1][1] == live.floor_window(clock[0] - timedelta(seconds=15), 10)
    skipped = next(e for e in events if e["event"] == "windows_skipped")
    assert skipped["skipped_windows"] >= 8
    assert not store.coverage(datetime.fromisoformat(skipped["window_from"]),
                              datetime.fromisoformat(skipped["window_to"]))["complete"]


@pytest.mark.asyncio
async def test_low_load_backlog_is_processed_without_a_fixed_sleep(tmp_path, monkeypatch):
    import trace_agent.live as live
    _, _, _, _, _, analyzer = setup(tmp_path)
    clock = [START + timedelta(seconds=120)]
    calls = []
    monkeypatch.setattr(live, "now_utc", lambda: clock[0])

    async def process(start, end):
        calls.append((start, end))
        if len(calls) == 1:
            clock[0] += timedelta(seconds=30)
        if len(calls) == 4:
            raise asyncio.CancelledError()

    async def unexpected_sleep(_):
        raise AssertionError("A closed backlog window must be processed immediately")

    analyzer.process = process
    monkeypatch.setattr(live.asyncio, "sleep", unexpected_sleep)
    with pytest.raises(asyncio.CancelledError):
        await live.collect_loop(analyzer, window_s=10, settle_s=15, poll_s=5, max_lag_s=60)
    assert all(calls[i][1] == calls[i+1][0] for i in range(3))


@pytest.mark.asyncio
async def test_auth_accumulates_60_seconds_without_lowering_the_sample_threshold(tmp_path):
    traffic, client, store, events, _, analyzers, _ = mixed_setup(tmp_path)
    traffic.slow = SERVICES[1]
    async with client:
        for n in range(12):
            await analyzers[10].process(START + timedelta(seconds=10*n), START + timedelta(seconds=10*(n+1)))
            if (n + 1) % 6 == 0:
                right = START + timedelta(seconds=10*(n+1))
                await analyzers[60].process(right - timedelta(seconds=60), right)
            if n < 11:
                assert not store.pending_reports("rca", START + timedelta(minutes=3))
    auth = [e for e in events if e["event"] == "edge_assessed" and e["service"] == SERVICES[1]]
    assert len(auth) == 2 and all(e["sample_count"] == 12 for e in auth)
    fast = [e for e in events if e["event"] == "edge_assessed" and e["service"] != SERVICES[1]]
    assert len(fast) == 24
    ids = store.pending_reports("rca", START + timedelta(minutes=3))
    assert len(ids) == 1
    card = store.get_card(ids[0])
    evidence = card["evidence"][0]["data"]
    assert card["service"] == SERVICES[1] and evidence["callee"] == SERVICES[1]
    assert evidence["caller"] == "ts-travel-service"
    assert evidence["window"] == {"from": to_iso(START + timedelta(minutes=1)), "to": to_iso(START + timedelta(minutes=2))}
    assert card["context"]["baseline_version"].endswith("-w60")


@pytest.mark.asyncio
async def test_auth_confirmation_does_not_bridge_a_skipped_minute(tmp_path):
    traffic, client, store, events, _, analyzers, _ = mixed_setup(tmp_path)
    traffic.slow = SERVICES[1]
    async with client:
        analyzer = analyzers[60]
        await analyzer.process(START, START + timedelta(minutes=1))
        await analyzer.skip(START + timedelta(minutes=1), START + timedelta(minutes=2))
        await analyzer.process(START + timedelta(minutes=2), START + timedelta(minutes=3))
        assert not store.pending_reports("rca", START + timedelta(minutes=5))
        await analyzer.process(START + timedelta(minutes=3), START + timedelta(minutes=4))
    assert len(store.pending_reports("rca", START + timedelta(minutes=5))) == 1
    summary = LiveQueryService(store, client, lambda *a, **k: None).get_incident_summary(
        INCIDENT, SERVICES[1], to_iso(START), to_iso(START + timedelta(minutes=4)))
    assert summary["context"]["status"] == "partial"
    assert summary["context"]["coverage"]["complete"] is False


@pytest.mark.asyncio
async def test_order_route_gap_does_not_mark_auth_unavailable(tmp_path):
    traffic, client, store, events, _, analyzers, _ = mixed_setup(tmp_path)
    traffic.slow = SERVICES[1]
    async with client:
        await analyzers[10].skip(START, START + timedelta(minutes=2))
        await analyzers[60].process(START, START + timedelta(minutes=1))
        await analyzers[60].process(START + timedelta(minutes=1), START + timedelta(minutes=2))
    auth = [e for e in events if e["event"] == "edge_assessed" and e["service"] == SERVICES[1]]
    assert len(auth) == 2 and auth[-1]["transition"] == "latency_started"
    assert len(store.pending_reports("rca", START + timedelta(minutes=3))) == 1
    assert store.coverage(START, START + timedelta(minutes=2), service=SERVICES[1])["complete"]
    assert not store.coverage(START, START + timedelta(minutes=2), service=SERVICES[0])["complete"]


@pytest.mark.asyncio
async def test_real_http_mcp_responds_while_collection_is_saving(tmp_path, monkeypatch):
    _, store, client, _, emit, analyzer = setup(tmp_path)
    entered = threading.Event()
    original = store.save_spans

    def slow_save(spans):
        entered.set()
        time.sleep(0.6)
        return original(spans)

    monkeypatch.setattr(store, "save_spans", slow_save)
    server = build_server(LiveQueryService(store, client, emit))
    async with running(server.streamable_http_app()) as url:
        async with httpx.AsyncClient(timeout=5, trust_env=False) as http:
            async with streamable_http_client(url, http_client=http) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    work = asyncio.create_task(analyzer.process(START, START + WIDTH))
                    try:
                        async with asyncio.timeout(3):
                            while not entered.is_set():
                                await asyncio.sleep(0.005)
                        assert not work.done(), "Collection blocked the MCP event loop"
                        before = time.perf_counter()
                        result = response(await session.call_tool("get_evidence", {
                            "service": SERVICES[0], "from": to_iso(START), "to": to_iso(START + WIDTH),
                            "msg_id": "live-load-probe"}))
                        assert result["reply_to"] == "live-load-probe"
                        assert time.perf_counter() - before < 0.4
                    finally:
                        await work


@pytest.mark.asyncio
async def test_a_slow_sync_summary_does_not_block_an_evidence_query(tmp_path):
    _, store, client, _, emit, _ = setup(tmp_path)
    query = LiveQueryService(store, client, emit)
    original = query.get_incident_summary
    entered = threading.Event()

    def slow(*args, **kwargs):
        entered.set()
        time.sleep(0.6)
        return original(*args, **kwargs)

    query.get_incident_summary = slow
    server = build_server(query)
    summary = asyncio.create_task(server.call_tool("get_incident_summary", {
        "incident_id": INCIDENT, "service": SERVICES[0], "from": to_iso(START), "to": to_iso(START + WIDTH)}))
    try:
        while not entered.is_set():
            await asyncio.sleep(0.005)
        assert not summary.done()
        before = time.perf_counter()
        await server.call_tool("get_evidence", {
            "service": SERVICES[0], "from": to_iso(START), "to": to_iso(START + WIDTH)})
        assert time.perf_counter() - before < 0.4
    finally:
        await summary


@pytest.mark.asyncio
async def test_shutdown_waits_for_card_storage_instead_of_losing_the_window(tmp_path, monkeypatch):
    fixture, store, _, _, _, analyzer = setup(tmp_path)
    fixture.slow = SERVICES[0]
    await analyzer.process(START, START + WIDTH)
    original = store.save_spans
    entered = threading.Event()

    def slow(spans):
        entered.set()
        time.sleep(0.2)
        return original(spans)

    monkeypatch.setattr(store, "save_spans", slow)
    task = asyncio.create_task(analyzer.process(START + WIDTH, START + 2*WIDTH))
    while not entered.is_set():
        await asyncio.sleep(0.005)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store.window_done(START + WIDTH, START + 2*WIDTH)
    assert len(store.pending_reports("rca", START + 3*WIDTH)) == 1


@pytest.mark.asyncio
async def test_live_client_reuses_the_http_pool_and_closes_it(monkeypatch):
    seen = []
    client = TempoQueryClient("http://tempo.invalid", transport=httpx.MockTransport(
        lambda _: httpx.Response(200, json={"traces": []})))
    original = client._new_http

    def create():
        value = original()
        seen.append(value)
        return value

    monkeypatch.setattr(client, "_new_http", create)
    async with client:
        for _ in range(5):
            await client.search("{}", START, START + WIDTH)
    assert len(seen) == 1 and seen[0].is_closed


def test_mixed_baselines_preserve_versions_and_reject_wrong_window(tmp_path):
    *_, groups = mixed_setup(tmp_path)
    path = tmp_path / "normal.json"
    save_groups(path, groups)
    windows = service_windows(SERVICES, 10, [SERVICES[1] + "=60"])
    loaded = load_groups(path, windows)
    assert [g.window_s for g in loaded] == [10, 60]
    with pytest.raises(ValueError):
        load_groups(path, dict.fromkeys(SERVICES, 10))
    save_groups(path, groups[:1])
    assert "format" not in json.loads(path.read_text())
    with pytest.raises(ValueError, match="newly calibrated"):
        load_groups(path, windows)


@pytest.mark.parametrize("overrides", [["unknown=60"], [SERVICES[1] + "=11"],
    [SERVICES[1] + "=0"], [SERVICES[1] + "=600"], ["bad"], [SERVICES[1] + "=-10"]])
def test_service_windows_validate_active_services_and_alignment(overrides):
    with pytest.raises(ValueError):
        service_windows(SERVICES, 10, overrides)


@pytest.mark.asyncio
async def test_calibration_supports_auth_60_seconds_and_preserves_old_file_on_limit(tmp_path, monkeypatch):
    import trace_agent.live as live
    traffic, client, _, _, emit, _, _ = mixed_setup(tmp_path)
    monkeypatch.setattr(live, "TempoQueryClient", lambda _: client)
    async def no_sleep(_):
        pass
    monkeypatch.setattr(live.asyncio, "sleep", no_sleep)
    args = SimpleNamespace(tempo_url="http://tempo.invalid", end=to_iso(START + timedelta(minutes=3)),
        window_s=10, services=SERVICES, service_window=[SERVICES[1] + "=60"],
        settle_s=15, minutes=3, limit=200, baseline=tmp_path / "normal.json", calibration_max_traces=100)
    await live.calibrate(args, emit)
    groups = load_groups(args.baseline, service_windows(SERVICES, 10, args.service_window))
    assert {g.window_s for g in groups} == {10, 60}
    before = args.baseline.read_bytes()
    args.calibration_max_traces = 5
    with pytest.raises(ValueError, match="상한"):
        await live.calibrate(args, emit)
    assert args.baseline.read_bytes() == before


def test_pruning_keeps_old_parent_when_its_trace_has_a_recent_child(tmp_path):
    store = LiveStore(tmp_path / "live.sqlite3")
    rows = points(START - timedelta(days=2))
    rows[-1].start_ts = START
    store.save_spans(rows)
    store.prune(START - timedelta(days=1))
    assert len(store.spans_for_ids([rows[0].trace_id])) == len(rows)


def test_old_unlabelled_windows_are_not_claimed_as_auth_coverage(tmp_path):
    store = LiveStore(tmp_path / "live.sqlite3")
    store.finish_window(START, START + timedelta(minutes=1), "processed")
    store.scoped((SERVICES[1],))
    assert not store.coverage(START, START + timedelta(minutes=1), service=SERVICES[1])["complete"]


@pytest.mark.asyncio
async def test_run_keeps_auth_collector_independent_of_stalled_order_route(tmp_path, monkeypatch):
    import trace_agent.live as live
    traffic, _, _, events, emit, _, groups = mixed_setup(tmp_path)
    path = tmp_path / "normal.json"
    save_groups(path, groups)
    monkeypatch.setattr(live, "TempoQueryClient", lambda _: TempoQueryClient(
        "http://tempo.invalid", transport=httpx.MockTransport(traffic)))
    metric = AsyncMock()
    metric.get_context.return_value = None
    monkeypatch.setattr(live, "MetricContextClient", lambda _: metric)
    fast_started, auth_done, fast_done = asyncio.Event(), asyncio.Event(), asyncio.Event()
    traffic.slow = SERVICES[1]
    query = None

    async def collector(analyzer, *, window_s, **kwargs):
        if window_s == 10:
            fast_started.set()
            await auth_done.wait()
            traffic.slow = SERVICES[2]
            for n in (12, 13):
                await analyzer.process(START + timedelta(seconds=10*n), START + timedelta(seconds=10*(n+1)))
            fast_done.set()
            await asyncio.Event().wait()
        else:
            await fast_started.wait()
            await analyzer.process(START, START + timedelta(minutes=1))
            await analyzer.process(START + timedelta(minutes=1), START + timedelta(minutes=2))
            auth_done.set()
            await asyncio.Event().wait()

    def build(service, **kwargs):
        nonlocal query
        query = service

        async def serve():
            async with asyncio.timeout(3):
                await fast_done.wait()
            result = query.get_incident_summary(INCIDENT, SERVICES[1], to_iso(START),
                                                to_iso(START + timedelta(minutes=2)))
            assert result["context"]["coverage"]["complete"]
            assert result["context"]["data"]["counts"]["trace_count"] == 12
            assert not query.store.coverage(START, START + timedelta(minutes=1), service=SERVICES[0])["complete"]
            created = [e for e in events if e["event"] == "card_created"]
            assert {e["service"] for e in created} == {SERVICES[1], SERVICES[2]}
            assert len({eid for e in created for eid in e["evidence_ids"]}) == 2
        return SimpleNamespace(run_streamable_http_async=serve)

    monkeypatch.setattr(live, "collect_loop", collector)
    monkeypatch.setattr(live, "build_server", build)
    args = SimpleNamespace(baseline=path, window_s=10, services=SERVICES,
        service_window=[SERVICES[1] + "=60"], data_dir=tmp_path,
        tempo_url="http://tempo.invalid", metric_url="http://127.0.0.1:1/mcp",
        rca_url="http://127.0.0.1:1/mcp", id_state=tmp_path / "ids.json",
        limit=200, port=8103, settle_s=15, poll_s=5)
    await live.run_service(args, emit)
    assert auth_done.is_set() and events[-1]["event"] == "live_stopped"
