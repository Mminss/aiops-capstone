from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from trace_agent.adapter import MockTraceAdapter
from trace_agent.aggregation import aggregate_edges
from trace_agent.topology import EdgeObservation, build_topology


START = datetime(2026, 11, 12, tzinfo=timezone.utc)
END = START + timedelta(minutes=1)


def make_edge(span_id, duration_ms, **changes):
    data = {
        "trace_id": f"trace-{span_id}",
        "caller": "A",
        "callee": "B",
        "parent_span_id": f"parent-{span_id}",
        "span_id": span_id,
        "start_ts": START,
        "duration_ms": duration_ms,
        "status": "OK",
    }
    data.update(changes)
    return EdgeObservation(**data)


def test_percentiles_counts_and_representative_trace():
    edges = [
        make_edge(str(i), i * 10, status="ERROR" if i == 2 else "UNSET" if i == 3 else "OK")
        for i in range(1, 6)
    ]
    stats, = aggregate_edges(edges, START, END)
    assert stats.sample_count == 5
    assert stats.p95_ms == pytest.approx(48)
    assert stats.p99_ms == pytest.approx(49.6)
    assert stats.error_span_count == 1
    assert stats.unset_span_count == 1
    assert stats.representative_trace_id == "trace-5"


def test_window_includes_from_and_excludes_to():
    edges = [
        make_edge("before", 1000, start_ts=START - timedelta(microseconds=1)),
        make_edge("first", 10, start_ts=START),
        make_edge("last", 30, start_ts=END - timedelta(microseconds=1)),
        make_edge("after", 2000, start_ts=END),
    ]
    stats, = aggregate_edges(edges, START, END)
    assert stats.sample_count == 2
    assert stats.p95_ms == pytest.approx(29)
    assert stats.p99_ms == pytest.approx(29.8)
    assert stats.representative_trace_id == "trace-last"


def test_equivalent_timezone_windows_produce_same_result():
    korea = timezone(timedelta(hours=9))
    edges = [make_edge("one", 10)]
    utc_result = aggregate_edges(edges, START, END)
    local_result = aggregate_edges(edges, START.astimezone(korea), END.astimezone(korea))
    assert local_result == utc_result
    assert local_result[0].from_ts.tzinfo is timezone.utc


@pytest.mark.parametrize("edges", [
    [], [make_edge("outside", 10, start_ts=END)],
])
def test_no_observations_in_window_returns_no_stats(edges):
    assert aggregate_edges(edges, START, END) == []


@pytest.mark.parametrize("duration", [0, 15.5])
def test_single_observation_has_defined_percentiles(duration):
    stats, = aggregate_edges([make_edge("one", duration)], START, END)
    assert stats.sample_count == 1
    assert stats.p95_ms == stats.p99_ms == duration


def test_service_pairs_are_aggregated_separately():
    stats = aggregate_edges([
        make_edge("one", 10),
        make_edge("two", 20),
        make_edge("three", 100, caller="B", callee="C"),
    ], START, END)
    assert [(s.caller, s.callee, s.sample_count) for s in stats] == [
        ("A", "B", 2), ("B", "C", 1),
    ]
    assert stats[0].p95_ms == pytest.approx(19.5)
    assert stats[1].p95_ms == 100


def test_two_calls_in_same_trace_are_two_samples():
    stats, = aggregate_edges([
        make_edge("one", 10, trace_id="shared-trace"),
        make_edge("two", 20, trace_id="shared-trace"),
    ], START, END)
    assert stats.sample_count == 2


def test_representative_tie_break_is_independent_of_input_order():
    edges = [make_edge("b", 100), make_edge("a", 100)]
    stats = aggregate_edges(edges, START, END)
    assert stats == aggregate_edges(list(reversed(edges)), START, END)
    assert stats[0].representative_trace_id == "trace-a"


@pytest.mark.parametrize("start, end", [
    (START, START), (END, START),
    (START.replace(tzinfo=None), END), (START, END.replace(tzinfo=None)),
])
def test_invalid_window_is_rejected(start, end):
    with pytest.raises(ValueError):
        aggregate_edges([], start, end)


def test_observation_without_timezone_is_rejected():
    edge = make_edge("one", 10, start_ts=START.replace(tzinfo=None))
    with pytest.raises(ValueError, match="Edge.start_ts"):
        aggregate_edges([edge], START, END)


def test_parent_can_start_before_analysis_window():
    fixture = Path(__file__).parent / "fixtures" / "trace_spans.json"
    topology = build_topology(MockTraceAdapter(fixture).load_spans())
    stats, = aggregate_edges(
        topology.edge_observations,
        START + timedelta(milliseconds=10),
        START + timedelta(milliseconds=30),
    )
    assert (stats.caller, stats.callee) == ("ts-order-service", "ts-payment-service")
    assert stats.sample_count == 1
    assert stats.p95_ms == stats.p99_ms == 620