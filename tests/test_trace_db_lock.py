"""12/1 regressions: SQLite contention must not stop MCP/collection/reporting."""

import asyncio
from contextlib import closing
from datetime import timedelta
import sqlite3
import threading
from time import perf_counter
from types import SimpleNamespace

import pytest

from aiops_common.envelope import to_iso
from trace_agent import live
from trace_agent.live_state import LiveStore
from trace_agent.reporter import RcaReporter
from trace_agent.store import connect_sqlite, sqlite_busy
from test_trace_live import START, WIDTH, SERVICES, INCIDENT, points, setup, settings


def test_all_evidence_and_receipt_connections_wait_30_seconds(tmp_path, monkeypatch):
    store = LiveStore(tmp_path / "live.sqlite3")
    with store._connect() as db:
        assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 30_000
    import trace_agent.reporter as module
    connections = []

    def connect(path):
        db = connect_sqlite(path)
        connections.append(db.execute("PRAGMA busy_timeout").fetchone()[0])
        return db

    monkeypatch.setattr(module, "connect_sqlite", connect)
    reporter = RcaReporter(store, store._path)
    reporter._remember("existing", {"accepted": True})
    assert reporter._receipt("existing") == {"accepted": True}
    assert connections == [30_000] * 3


def test_real_busy_codes_are_retriable_but_other_sqlite_failures_are_not(tmp_path):
    with closing(sqlite3.connect(tmp_path / "locked.db")) as owner:
        owner.execute("CREATE TABLE items(id)")
        owner.execute("BEGIN IMMEDIATE")
        with closing(connect_sqlite(tmp_path / "locked.db", timeout_s=0.01)) as contender:
            with pytest.raises(sqlite3.OperationalError) as failure:
                contender.execute("INSERT INTO items VALUES (1)")
        assert sqlite_busy(failure.value)
    assert sqlite_busy(sqlite3.OperationalError("database is locked"))
    assert not sqlite_busy(sqlite3.OperationalError("no such table: items"))
    assert not sqlite_busy(sqlite3.OperationalError("database disk image is malformed"))


def test_foreground_write_can_wait_beyond_old_five_second_timeout(tmp_path):
    store = LiveStore(tmp_path / "live.sqlite3")
    locked, release = threading.Event(), threading.Event()

    def owner():
        with closing(sqlite3.connect(store._path)) as db:
            db.execute("BEGIN IMMEDIATE")
            locked.set()
            release.wait(5.2)
            db.rollback()

    thread = threading.Thread(target=owner)
    thread.start()
    try:
        assert locked.wait(2)
        began = perf_counter()
        # WAL readers can still answer while another connection owns the write lock.
        assert store.pending_reports("rca", START) == []
        store.finish_window(START, START + WIDTH, "processed")
        assert perf_counter() - began >= 5
        assert store.window_done(START, START + WIDTH)
    finally:
        release.set()
        thread.join(2)
    assert not thread.is_alive()


def test_prune_lock_wait_is_short_and_retry_works_after_writer_releases(tmp_path):
    store = LiveStore(tmp_path / "live.sqlite3")
    store.save_spans(points(START - timedelta(days=1)))
    with closing(sqlite3.connect(store._path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        began = perf_counter()
        with pytest.raises(sqlite3.OperationalError) as failure:
            store.prune(START)
        assert sqlite_busy(failure.value)
        assert perf_counter() - began < 2
        writer.rollback()
    result = store.prune(START)
    assert result["deleted_rows"]["live_spans"] == 25
    with store._connect() as db:
        assert db.execute("SELECT count(*) FROM live_spans").fetchone()[0] == 0
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_expired_window_at_exact_cutoff_cannot_claim_partial_spans_are_complete(tmp_path):
    store = LiveStore(tmp_path / "live.sqlite3")
    store.save_spans(points(START - WIDTH))
    store.finish_window(START - WIDTH, START, "processed")
    assert store.coverage(START - WIDTH, START)["complete"]
    result = store.prune(START, batch_size=3)
    assert result["deleted_rows"]["live_spans"] == 3
    assert not store.coverage(START - WIDTH, START)["complete"]


@pytest.mark.asyncio
async def test_pruning_commits_bounded_rows_and_keeps_cards_receipts_and_recent_parents(tmp_path):
    fixture, store, _, _, _, analyzer = setup(tmp_path)
    fixture.slow = SERVICES[2]
    for index in range(7):
        left = START + index * WIDTH
        await analyzer.process(left, left + WIDTH)
        store.finish_window(left, left + WIDTH, "processed", services=(SERVICES[2],))
    mid = store.pending_reports("rca", START + 10 * WIDTH)[0]
    store.bind_incident(mid, INCIDENT)
    reporter = RcaReporter(store, store._path, url="rca")
    reporter._remember(mid, {"accepted": True, "incident_id": INCIDENT})
    protected = points(START - timedelta(days=1))
    protected[-1].start_ts = START + 10 * WIDTH
    store.save_spans(protected)
    tables = ("live_spans", "live_windows", "live_service_windows", "live_latency_observations")

    def counts():
        with store._connect() as db:
            return {t: db.execute("SELECT count(*) FROM " + t).fetchone()[0] for t in tables}

    before = counts()
    result = store.prune(START + 8 * WIDTH, batch_size=3)
    after = counts()
    assert result["more"]
    assert all(before[t] - after[t] == 3 for t in tables[1:])
    # Coverage expires first. A partly drained Trace must never retain complete coverage.
    assert before["live_spans"] == after["live_spans"]
    assert result["deleted_rows"] == {"live_spans": 0, **dict.fromkeys(tables[1:], 3)}
    # A foreground writer can commit between maintenance calls.
    store.finish_window(START + 10 * WIDTH, START + 11 * WIDTH, "processed")
    for _ in range(100):
        result = store.prune(START + 8 * WIDTH, batch_size=3)
        if not result["more"]:
            break
    else:
        pytest.fail("retention did not drain bounded batches")
    assert len(store.spans_for_ids([protected[0].trace_id])) == 25
    assert store.window_done(START + 10 * WIDTH, START + 11 * WIDTH)
    assert store.get_card(mid)
    assert reporter._receipt(mid)["incident_id"] == INCIDENT
    with store._connect() as db:
        assert db.execute("SELECT bound_incident_id FROM trace_cards WHERE msg_id=?", (mid,)).fetchone()[0] == INCIDENT


def test_sql_budget_interrupt_rolls_back_and_the_next_call_can_make_progress(tmp_path, monkeypatch):
    import trace_agent.live_state as module
    store = LiveStore(tmp_path / "live.sqlite3")
    for n in range(30):
        store.save_spans(points(START - timedelta(days=1) + n * WIDTH))
    store.finish_window(START - WIDTH, START, "processed")
    clock_calls = 0

    def clock():
        nonlocal clock_calls
        clock_calls += 1
        return clock_calls

    with monkeypatch.context() as patch:
        patch.setattr(module, "perf_counter", clock)
        result = store.prune(START, batch_size=500)
    assert "live_spans" in result["budget_exhausted"]
    assert result["more"]
    with store._connect() as db:
        assert db.execute("SELECT count(*) FROM live_spans").fetchone()[0] == 750
    assert store.prune(START)["deleted_rows"]["live_spans"] == 500


@pytest.mark.asyncio
async def test_report_pending_failure_logs_and_recovers_next_cycle(monkeypatch):
    calls, events, delivered = [], [], []

    def pending(*args):
        calls.append(args)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return ["same-message"]

    async def report(mid):
        return {"status": "accepted", "attempts": 1, "cached": False,
                "response": {"incident_id": INCIDENT, "attached": True}}

    async def sleep(_):
        if delivered:
            raise asyncio.CancelledError()

    monkeypatch.setattr(live.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await live.report_loop(SimpleNamespace(url="rca", report=report),
            SimpleNamespace(pending_reports=pending, delivery_result=lambda *args: delivered.append(args)),
            lambda event, **fields: events.append({"event": event, **fields}), poll_s=1)
    assert len(calls) == 2 and delivered[0][0] == "same-message"
    assert [e["event"] for e in events] == ["rca_report_failed", "rca_report_result"]
    assert events[0]["stage"] == "pending_reports" and events[0]["traceback"]


@pytest.mark.asyncio
async def test_a_failed_card_does_not_block_another_pending_card(monkeypatch):
    events, sent, delivered = [], [], []

    async def report(mid):
        sent.append(mid)
        if mid == "failed":
            raise RuntimeError("receipt write failed")
        return {"status": "accepted", "attempts": 1, "cached": False, "response": {}}

    async def sleep(_):
        raise asyncio.CancelledError()

    monkeypatch.setattr(live.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await live.report_loop(SimpleNamespace(url="rca", report=report),
            SimpleNamespace(pending_reports=lambda *args: ["failed", "next"],
                            delivery_result=lambda *args: delivered.append(args)),
            lambda event, **fields: events.append({"event": event, **fields}), poll_s=1)
    assert sent == ["failed", "next"] and delivered[0][0] == "next"
    assert events[0]["stage"] == "report_card" and events[0]["msg_id"] == "failed"


@pytest.mark.asyncio
async def test_report_retries_same_message_after_ack_persistence_failure(tmp_path, monkeypatch):
    fixture, store, _, _, _, analyzer = setup(tmp_path)
    fixture.slow = SERVICES[0]
    for n in range(2):
        await analyzer.process(START + n * WIDTH, START + (n + 1) * WIDTH)
    mid = store.pending_reports("rca", START + 3 * WIDTH)[0]
    sent, events, delivered = [], [], []

    async def send(tool, card):
        sent.append(card)
        return {"accepted": True, "msg_id": "rca-response", "reply_to": card["msg_id"],
                "service": card["service"], "incident_id": INCIDENT, "level": 1, "attached": True}

    reporter = RcaReporter(store, store._path, url="rca", transport=SimpleNamespace(call=send))
    remember = reporter._remember
    failures = 0

    def busy_once(*args):
        nonlocal failures
        failures += 1
        if failures == 1:
            raise sqlite3.OperationalError("database is locked")
        remember(*args)

    monkeypatch.setattr(reporter, "_remember", busy_once)

    async def sleep(_):
        if reporter._receipt(mid) is not None:
            raise asyncio.CancelledError()

    monkeypatch.setattr(live.asyncio, "sleep", sleep)
    await_time = START + 4 * WIDTH
    monkeypatch.setattr(live, "now_utc", lambda: await_time)
    with pytest.raises(asyncio.CancelledError):
        await live.report_loop(reporter, store,
            lambda event, **fields: events.append({"event": event, **fields}), poll_s=1)
    assert len(sent) == 2 and sent[0] == sent[1]
    assert sent[0]["msg_id"] == mid
    assert reporter._receipt(mid)["incident_id"] == INCIDENT
    assert store.pending_reports("rca", START + 10 * WIDTH) == []


@pytest.mark.asyncio
async def test_maintenance_failure_retries_and_continues_with_real_pruning(tmp_path, monkeypatch):
    store = LiveStore(tmp_path / "live.sqlite3")
    store.save_spans(points(START - timedelta(days=1)))
    prune, calls, events, sleeps = store.prune, [], [], []

    def busy_once(before):
        calls.append(before)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return prune(before)

    async def sleep(seconds):
        sleeps.append(seconds)
        if len(calls) >= 2:
            raise asyncio.CancelledError()

    monkeypatch.setattr(store, "prune", busy_once)
    monkeypatch.setattr(live.asyncio, "sleep", sleep)
    monkeypatch.setattr(live, "now_utc", lambda: START)
    with pytest.raises(asyncio.CancelledError):
        await live.maintenance_loop(store, lambda event, **fields: events.append({"event": event, **fields}))
    assert sleeps == [60, 5, 60]
    assert [e["event"] for e in events] == ["retention_prune_failed", "retention_pruned"]
    assert events[-1]["deleted_rows"]["live_spans"] == 25


@pytest.mark.asyncio
async def test_maintenance_waits_for_the_running_batch_when_cancelled(monkeypatch):
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    original_sleep = asyncio.sleep

    def prune(_):
        started.set()
        assert release.wait(2)
        finished.set()

    async def immediate(_):
        await original_sleep(0)

    monkeypatch.setattr(live.asyncio, "sleep", immediate)
    task = asyncio.create_task(live.maintenance_loop(SimpleNamespace(prune=prune), lambda *args, **kw: None))
    try:
        async with asyncio.timeout(2):
            while not started.is_set():
                await original_sleep(0.001)
        task.cancel()
        await original_sleep(0.01)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert finished.is_set()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_busy_window_keeps_staged_ids_before_backlog_catchup(tmp_path, monkeypatch):
    fixture, store, _, events, emit, analyzer = setup(tmp_path)
    fixture.slow = SERVICES[2]
    await analyzer.process(START, START + WIDTH)
    clock = [START + 2 * WIDTH + timedelta(seconds=15)]
    finished, ids = [], []
    finish = store.finish_window

    def locked_once(*args, **kwargs):
        finished.append(args[:2])
        ids.append((tmp_path / "ids.json").read_bytes())
        if len(finished) == 1:
            clock[0] += timedelta(minutes=5)
            raise sqlite3.OperationalError("database is locked")
        return finish(*args, **kwargs)

    async def skip(*args):
        assert analyzer.pending is None
        raise asyncio.CancelledError()

    async def sleep(_):
        pass

    monkeypatch.setattr(store, "finish_window", locked_once)
    monkeypatch.setattr(analyzer, "skip", skip)
    monkeypatch.setattr(live, "now_utc", lambda: clock[0])
    monkeypatch.setattr(live.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await live.collect_loop(analyzer, window_s=30, settle_s=15, poll_s=1, max_lag_s=60)
    assert finished == [(START + WIDTH, START + 2 * WIDTH)] * 2
    assert ids[0] == ids[1]
    assert any(e["event"] == "window_storage_retry" for e in events)
    assert store.window_done(START + WIDTH, START + 2 * WIDTH)
    assert len(store.pending_reports("rca", START + 5 * WIDTH)) == 1


@pytest.mark.asyncio
async def test_corrupt_collector_database_is_not_silently_retried(monkeypatch):
    async def process(*args):
        raise sqlite3.OperationalError("database disk image is malformed")

    monkeypatch.setattr(live, "now_utc", lambda: START)
    analyzer = SimpleNamespace(process=process, services=SERVICES, pending=None)
    with pytest.raises(sqlite3.OperationalError, match="malformed"):
        await live.collect_loop(analyzer, window_s=30, settle_s=15, poll_s=1)


@pytest.mark.asyncio
async def test_run_keeps_mcp_and_collection_alive_when_both_auxiliary_loops_fail_once(tmp_path, monkeypatch):
    events, reports, prunes, collections = [], [], [], []
    normal = tmp_path / "baseline.json"
    normal.write_text(settings().model_dump_json(), encoding="utf-8")
    original_sleep = asyncio.sleep

    async def short_sleep(seconds):
        await original_sleep(0.001)

    class ContendedStore(LiveStore):
        def pending_reports(self, *args, **kwargs):
            reports.append(1)
            if len(reports) == 1:
                raise sqlite3.OperationalError("database is locked")
            return []

        def prune(self, *args, **kwargs):
            prunes.append(1)
            if len(prunes) == 1:
                raise RuntimeError("maintenance failed")
            return super().prune(*args, **kwargs)

    async def collect(analyzer, **kwargs):
        while True:
            collections.append(1)
            await original_sleep(0.001)

    def server(query, **kwargs):
        async def serve():
            async with asyncio.timeout(3):
                while len(reports) < 2 or len(prunes) < 2 or len(collections) < 3:
                    await original_sleep(0.001)
                result = query.get_evidence(SERVICES[0], to_iso(START), to_iso(START + WIDTH))
                assert result["source"] == "trace"
        return SimpleNamespace(run_streamable_http_async=serve)

    monkeypatch.setattr(live.asyncio, "sleep", short_sleep)
    monkeypatch.setattr(live, "LiveStore", ContendedStore)
    monkeypatch.setattr(live, "collect_loop", collect)
    monkeypatch.setattr(live, "build_server", server)
    args = SimpleNamespace(baseline=normal, window_s=30, services=SERVICES,
        data_dir=tmp_path, tempo_url="http://tempo.invalid", metric_url="http://metric.invalid/mcp",
        rca_url="http://rca.invalid/mcp", id_state=tmp_path / "ids.json", limit=100,
        port=8103, settle_s=15, poll_s=0.01)
    await live.run_service(args, lambda event, **fields: events.append({"event": event, **fields}))
    assert any(e["event"] == "retention_prune_failed" for e in events)
    assert any(e["event"] == "rca_report_failed" for e in events)
    assert events[-1]["event"] == "live_stopped"
