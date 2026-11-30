"""Regressions from the 11/29 review: retention and continued EV-12 lookup."""

import asyncio
from datetime import datetime, timedelta
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiops_common.envelope import to_iso
from trace_agent.live import SERVICES
from trace_agent.live_query import LiveQueryService
from trace_agent.aggregation import EdgeStats
from trace_agent.baseline import BaselineSettings
from trace_agent.detector import LatencyTracker
from trace_agent.evidence import TraceCardBuilder
from trace_agent.live_state import LiveStore
from trace_agent.store import SQLiteEvidenceStore
from aiops_common.envelope import IdGen

from test_trace_live import START, WIDTH, setup


OLD_INCIDENT = "INC-20261129-007"
NEW_INCIDENT = "INC-20261129-008"


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [True, False])
async def test_new_incident_gets_the_confirmed_continuing_window_without_rebinding(tmp_path, bound):
    fixture, store, client, _, emit, analyzer = setup(tmp_path)
    fixture.slow = SERVICES[2]
    for n in range(2):
        await analyzer.process(START + n * WIDTH, START + (n + 1) * WIDTH)
    original_id = store.pending_reports("rca", START + 5 * WIDTH)[0]
    if bound:
        store.bind_incident(original_id, OLD_INCIDENT)
    original = store.get_card(original_id)
    await analyzer.process(START + 2 * WIDTH, START + 3 * WIDTH)

    ids_before = (tmp_path / "ids.json").read_bytes()
    query = LiveQueryService(store, client, emit)
    result = query.get_evidence(SERVICES[2], to_iso(START + 2 * WIDTH),
                                to_iso(START + 3 * WIDTH), incident_id=NEW_INCIDENT)
    assert result["context"]["status"] == "evidence_available"
    assert len(result["evidence"]) == 1
    item = result["evidence"][0]
    assert item["ev_code"] == "EV-12"
    assert item["data"]["callee"] == SERVICES[2]
    assert item["data"]["window"] == {"from": to_iso(START + 2 * WIDTH),
                                      "to": to_iso(START + 3 * WIDTH)}
    assert item["data"]["p95_ms"] == 140.0
    assert store.get_card(original_id) == original
    with store._connect() as db:
        assert db.execute("SELECT bound_incident_id FROM trace_cards WHERE msg_id=?",
                          (original_id,)).fetchone()[0] == (OLD_INCIDENT if bound else None)
    assert store.pending_reports("rca", START + 5 * WIDTH) == [original_id]
    assert (tmp_path / "ids.json").read_bytes() == ids_before


@pytest.mark.asyncio
async def test_recovered_window_is_not_presented_as_continuing_latency(tmp_path):
    fixture, store, client, _, emit, analyzer = setup(tmp_path)
    fixture.slow = SERVICES[2]
    for n in range(3):
        await analyzer.process(START + n * WIDTH, START + (n + 1) * WIDTH)
    original_id = store.pending_reports("rca", START + 5 * WIDTH)[0]
    store.bind_incident(original_id, OLD_INCIDENT)
    fixture.slow = None
    await analyzer.process(START + 3 * WIDTH, START + 4 * WIDTH)
    query = LiveQueryService(store, client, emit)
    normal = query.get_evidence(SERVICES[2], to_iso(START + 3 * WIDTH),
                                to_iso(START + 4 * WIDTH), incident_id=NEW_INCIDENT)
    assert normal["context"]["status"] == "no_evidence"
    assert normal["evidence"] == []
    # The real earlier bad window remains available for retrospective reports.
    prior = query.get_evidence(SERVICES[2], to_iso(START + 2 * WIDTH),
                               to_iso(START + 3 * WIDTH), incident_id=NEW_INCIDENT)
    assert prior["evidence"]
    summary = query.get_incident_summary(NEW_INCIDENT, SERVICES[2],
        to_iso(START + 2 * WIDTH), to_iso(START + 4 * WIDTH))
    data = summary["context"]["data"]
    assert data["counts"]["confirmed_evidence_count"] == 0
    assert data["counts"]["unbound_evidence_count"] == 1


@pytest.mark.asyncio
async def test_onset_observation_deduplicates_for_the_original_incident(tmp_path):
    fixture, store, client, _, emit, analyzer = setup(tmp_path)
    fixture.slow = SERVICES[2]
    for n in range(2):
        await analyzer.process(START + n * WIDTH, START + (n + 1) * WIDTH)
    mid = store.pending_reports("rca", START + 3 * WIDTH)[0]
    store.bind_incident(mid, OLD_INCIDENT)
    query = LiveQueryService(store, client, emit)
    result = query.get_incident_summary(OLD_INCIDENT, SERVICES[2],
                                        to_iso(START), to_iso(START + 2 * WIDTH))
    data = result["context"]["data"]
    assert data["counts"]["confirmed_evidence_count"] == 1
    assert data["counts"]["unbound_evidence_count"] == 0
    # A different incident can read the actual observation without claiming ownership.
    result = query.get_evidence(SERVICES[2], to_iso(START + WIDTH),
                                to_iso(START + 2 * WIDTH), incident_id=NEW_INCIDENT)
    assert len(result["evidence"]) == 1


@pytest.mark.asyncio
async def test_old_observations_expire_but_sent_cards_and_bindings_survive(tmp_path):
    fixture, store, client, _, emit, analyzer = setup(tmp_path)
    fixture.slow = SERVICES[2]
    for n in range(3):
        await analyzer.process(START + n * WIDTH, START + (n + 1) * WIDTH)
    mid = store.pending_reports("rca", START + 5 * WIDTH)[0]
    store.bind_incident(mid, OLD_INCIDENT)
    store.prune(START + 4 * WIDTH)
    assert store.get_card(mid)
    query = LiveQueryService(store, client, emit)
    result = query.get_evidence(SERVICES[2], to_iso(START + 2 * WIDTH),
                                to_iso(START + 3 * WIDTH), incident_id=NEW_INCIDENT)
    assert result["evidence"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_edge", [False, True])
async def test_uncertain_or_missing_edge_does_not_make_a_new_latency_observation(tmp_path, monkeypatch, missing_edge):
    import test_trace_live as fixtures
    fixture, store, client, _, emit, analyzer = setup(tmp_path)
    fixture.slow = SERVICES[2]
    for n in range(2):
        await analyzer.process(START + n * WIDTH, START + (n + 1) * WIDTH)
    points = fixtures.points

    def sparse(at=START, slow=None):
        rows = points(at, slow)
        target = [r for r in rows if r.service == SERVICES[2]]
        keep = [] if missing_edge else target[:2]
        return [r for r in rows if r.service != SERVICES[2]] + keep

    monkeypatch.setattr(fixtures, "points", sparse)
    await analyzer.process(START + 2 * WIDTH, START + 3 * WIDTH)
    result = LiveQueryService(store, client, emit).get_evidence(SERVICES[2],
        to_iso(START + 2 * WIDTH), to_iso(START + 3 * WIDTH), incident_id=NEW_INCIDENT)
    assert result["evidence"] == []
    with store._connect() as db:
        assert db.execute("SELECT count(*) FROM live_latency_observations").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_skipped_window_has_no_fabricated_ongoing_evidence(tmp_path):
    fixture, store, client, _, emit, analyzer = setup(tmp_path)
    fixture.slow = SERVICES[2]
    for n in range(2):
        await analyzer.process(START + n * WIDTH, START + (n + 1) * WIDTH)
    await analyzer.skip(START + 2 * WIDTH, START + 3 * WIDTH)
    result = LiveQueryService(store, client, emit).get_evidence(SERVICES[2],
        to_iso(START + 2 * WIDTH), to_iso(START + 3 * WIDTH), incident_id=NEW_INCIDENT)
    assert result["evidence"] == []
    assert result["context"]["status"] == "unavailable"


@pytest.mark.asyncio
async def test_query_observation_storage_retry_keeps_ids_and_sent_card(tmp_path, monkeypatch):
    fixture, store, client, _, emit, analyzer = setup(tmp_path)
    fixture.slow = SERVICES[2]
    await analyzer.process(START, START + WIDTH)
    save = store.save_latency_observations
    monkeypatch.setattr(store, "save_latency_observations", lambda _: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(OSError):
        await analyzer.process(START + WIDTH, START + 2 * WIDTH)
    before = (tmp_path / "ids.json").read_bytes()
    monkeypatch.setattr(store, "save_latency_observations", save)
    await analyzer.process(START + WIDTH, START + 2 * WIDTH)
    assert (tmp_path / "ids.json").read_bytes() == before
    assert len(store.pending_reports("rca", START + 3 * WIDTH)) == 1
    assert LiveQueryService(store, client, emit).get_evidence(SERVICES[2],
        to_iso(START + WIDTH), to_iso(START + 2 * WIDTH))["evidence"]


@pytest.mark.asyncio
async def test_ongoing_lookup_is_read_only_and_logs_the_actual_query_window(tmp_path):
    fixture, store, client, events, emit, analyzer = setup(tmp_path)
    fixture.slow = SERVICES[2]
    for n in range(3):
        await analyzer.process(START + n * WIDTH, START + (n + 1) * WIDTH)

    def snapshot():
        with store._connect() as db:
            return {t: db.execute("SELECT * FROM " + t).fetchall()
                    for (t,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    before = snapshot(), (tmp_path / "ids.json").read_bytes()
    query = LiveQueryService(store, client, emit)
    for _ in range(2):
        query.get_evidence(SERVICES[2], to_iso(START + 2 * WIDTH),
                           to_iso(START + 3 * WIDTH), incident_id=NEW_INCIDENT)
        query.get_incident_summary(NEW_INCIDENT, SERVICES[2],
                                   to_iso(START + 2 * WIDTH), to_iso(START + 3 * WIDTH))
    assert (snapshot(), (tmp_path / "ids.json").read_bytes()) == before
    request = next(e for e in reversed(events) if e["event"] == "mcp_request_received")
    assert request["window_from"] == to_iso(START + 2 * WIDTH)
    assert request["window_to"] == to_iso(START + 3 * WIDTH)
    response = next(e for e in reversed(events) if e["event"] == "mcp_response_sent"
                    and e["tool"] == "get_evidence")
    assert response["evidence_count"] == 1 and response["evidence_ids"]


@pytest.mark.asyncio
@pytest.mark.parametrize("hours", [2, 2.5, 3])
async def test_retention_option_changes_the_actual_pruning_cutoff(monkeypatch, hours):
    import trace_agent.live as live
    calls, events = [], []
    slept = 0

    async def sleep(seconds):
        nonlocal slept
        assert seconds == 60
        slept += 1
        if slept > 1:
            raise asyncio.CancelledError()

    monkeypatch.setattr(live.asyncio, "sleep", sleep)
    monkeypatch.setattr(live, "now_utc", lambda: START)
    with pytest.raises(asyncio.CancelledError):
        await live.maintenance_loop(SimpleNamespace(prune=calls.append),
            lambda event, **fields: events.append({"event": event, **fields}),
            span_retention_hours=hours)
    assert calls == [START - timedelta(hours=hours)]
    assert events[0]["span_retention_hours"] == hours
    assert events[0]["before"] == to_iso(calls[0])


@pytest.mark.parametrize("value", ["0", "-1", "0.5", "24.1", "nan", "inf", "-inf"])
def test_invalid_retention_is_rejected_before_any_runtime_files(tmp_path, value):
    import trace_agent.live as live
    data = tmp_path / "must-not-be-created"
    with pytest.raises(SystemExit) as error:
        live.main(["run", "--data-dir", str(data), "--span-retention-hours=" + value])
    assert error.value.code == 2
    assert not data.exists()


@pytest.mark.parametrize("value,expected", [(None, 3), ("2", 2), ("2.5", 2.5), ("24", 24)])
def test_cli_passes_retention_and_explicit_paths_to_runtime(tmp_path, monkeypatch, value, expected):
    import trace_agent.live as live
    seen = []

    async def run(args, emit):
        seen.append(args)

    monkeypatch.setattr(live, "run_service", run)
    monkeypatch.setattr(live, "configure_logging", lambda _: lambda *args, **kwargs: None)
    data = tmp_path / "custom-data"
    baseline = data / "baseline.json"
    argv = ["run", "--data-dir", str(data), "--baseline", str(baseline)]
    if value is not None:
        argv += ["--span-retention-hours", value]
    live.main(argv)
    assert seen[0].span_retention_hours == expected
    assert seen[0].data_dir == data and seen[0].baseline == baseline


def test_recorded_1129_p95_windows_remain_queryable_during_inc008(tmp_path):
    """Replay recorded rule inputs, not raw Spans or unknown RCA request bounds."""
    fixture = json.loads((Path(__file__).parent / "fixtures/trace-1129-route.json").read_text())
    tracker = LatencyTracker(BaselineSettings.model_validate(fixture["baseline"]))
    store = LiveStore(tmp_path / "recorded.sqlite3")
    clock = [START]
    ids = IdGen("trace", tmp_path / "ids.json")
    builder = TraceCardBuilder(ids, clock=lambda: clock[0])
    query = LiveQueryService(store, None, lambda *args, **kwargs: None)
    observations = [dict(zip(fixture["columns"], r)) for r in fixture["observations"]]
    sequence = [(r["at"], "observation", r) for r in observations]
    sequence += [(r["at"], "request", r) for r in fixture["requests"]]
    latest, answered, empty = {}, 0, 0
    for _, kind, row in sorted(sequence, key=lambda item: item[0]):
        clock[0] = datetime.fromisoformat(row["at"])
        if kind == "observation":
            left, right = map(datetime.fromisoformat, (row["window_from"], row["window_to"]))
            # Only p95 and sample_count were logged. These other fields are
            # synthetic placeholders and do not participate in the p95 rule.
            stats = EdgeStats(row["caller"], SERVICES[2], left, right, "callee_span",
                row["sample_count"], row["p95_ms"], row["p95_ms"], 0,
                row["sample_count"], f"{int(left.timestamp()):032x}")
            result = tracker.update(stats)
            assert result.assessment.status == row["status"]
            assert result.event == row["transition"]
            start = builder.build_detection(result)
            card = start or builder.build_ongoing(result)
            if card:
                card["service"] = SERVICES[2]
                card["msg_id"] = ids.msg_id(SERVICES[2], clock[0])
                if start:
                    store.save_card(card)
                store.save_latency_observations([card])
            latest[row["caller"]] = stats
        else:
            assert row["status"] == "unavailable"
            left = min(r.from_ts for r in latest.values())
            right = max(r.to_ts for r in latest.values())
            # The old one-shot store has no evidence for these later windows,
            # even when the original onset card was never incident-bound.
            assert SQLiteEvidenceStore.get_evidence(store, SERVICES[2], left, right,
                                                    incident_id=NEW_INCIDENT) == []
            result = query.get_evidence(SERVICES[2], to_iso(left), to_iso(right),
                                        incident_id=NEW_INCIDENT)
            if row["at"] < "2026-11-29T11:32:49.132Z":
                assert result["evidence"]
                assert all(item["data"]["callee"] == SERVICES[2] for item in result["evidence"])
                answered += 1
            else:
                assert not result["evidence"]
                empty += 1
    assert (answered, empty) == (3, 4)
