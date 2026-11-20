import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from aiops_common.envelope import IdGen
from common.envelope import parse_card
from trace_agent.aggregation import EdgeStats
from trace_agent.baseline import BaselineSettings
from trace_agent.detector import LatencyTracker
from trace_agent.evidence import TraceCardBuilder


START = datetime(2026, 11, 12, tzinfo=timezone.utc)
NOW = START + timedelta(hours=1, microseconds=123456)


def make_tracker(persistence_windows=1):
    settings = BaselineSettings.model_validate({
        "version": "evidence-test-v1",
        "policy": {
            "min_sample_count": 5, "p95_ratio_threshold": 2.0,
            "persistence_windows": persistence_windows,
        },
        "baselines": [{
            "caller": "A", "callee": "B", "baseline_ready": True,
            "p95_ms": 85, "p99_ms": 130, "median_ms": 52, "mad_ms": 11,
        }],
    })
    return LatencyTracker(settings)


def make_stats(window=0, p95_ms=170, sample_count=5):
    start = START + timedelta(minutes=window)
    return EdgeStats(
        caller="A", callee="B", from_ts=start, to_ts=start + timedelta(minutes=1),
        latency_source="callee_span", sample_count=sample_count,
        p95_ms=p95_ms, p99_ms=max(200, p95_ms), error_span_count=2,
        unset_span_count=1, representative_trace_id=f"trace-{window}",
    )


@pytest.fixture
def started():
    return make_tracker().update(make_stats())


@pytest.fixture
def builder(tmp_path):
    ids = IdGen("trace", tmp_path / "trace_ids.json")
    return TraceCardBuilder(ids, clock=lambda: NOW)


def test_detection_round_trips_through_shared_envelope(builder, started):
    card = builder.build_detection(started)
    wire = json.loads(json.dumps(card, ensure_ascii=False, allow_nan=False))
    parsed, rejected = parse_card(wire)
    assert rejected is None
    assert parsed.source == "trace"
    assert parsed.type == "detection"
    assert parsed.service == "A"
    assert parsed.incident_id is None
    assert parsed.hypothesis is None
    assert parsed.recommendation is None
    assert parsed.evidence[0].ev_code == "EV-12"
    assert parsed.evidence[0].id == "tr-ev-1"


def test_ev12_data_contains_required_observations(builder, started):
    card = builder.build_detection(started)
    data = card["evidence"][0]["data"]
    assert {"caller", "callee", "p95_ms", "p99_ms", "error_span_count",
            "sample_count", "baseline", "window", "representative_trace_id",
            "metric_context"} <= data.keys()
    assert (data["caller"], data["callee"], data["p95_ms"]) == ("A", "B", 170)
    assert data["baseline"] == {
        "p95_ms": 85, "p99_ms": 130, "median_ms": 52, "mad_ms": 11,
        "source": "static_config",
    }
    assert data["error_span_count"] == 2
    assert data["unset_span_count"] == 1
    assert data["sample_count"] == 5
    assert data["metric_context"] is None
    assert data["window"] == {
        "from": "2026-11-12T00:00:00.000Z", "to": "2026-11-12T00:01:00.000Z",
    }
    assert card["observed_at"] == "2026-11-12T01:00:00.123Z"


@pytest.mark.parametrize("case", ["candidate", "recovered", "replay", "insufficient"])
def test_other_results_do_not_create_cards(builder, case):
    tracker = make_tracker()
    if case == "candidate":
        result = make_tracker(persistence_windows=2).update(make_stats())
    elif case == "recovered":
        tracker.update(make_stats())
        result = tracker.update(make_stats(1, p95_ms=100))
    elif case == "replay":
        stats = make_stats()
        tracker.update(stats)
        result = tracker.update(stats)
    else:
        result = tracker.update(make_stats(sample_count=4))
    assert builder.build_detection(result) is None
    card = builder.build_detection(make_tracker().update(make_stats(2)))
    assert card["evidence"][0]["id"] == "tr-ev-1"


def test_metric_context_is_copied(builder, started):
    metric = {"cpu_cores": 1.72, "mem_mib": 810, "job_type": "service"}
    card = builder.build_detection(started, metric_context=metric)
    metric["mem_mib"] = 999
    assert card["evidence"][0]["data"]["metric_context"]["mem_mib"] == 810


def test_known_incident_id_is_preserved(builder, started):
    card = builder.build_detection(started, incident_id="INC-20261112-001")
    assert card["incident_id"] == "INC-20261112-001"


def test_invalid_incident_id_is_rejected(builder, started):
    with pytest.raises(ValueError):
        builder.build_detection(started, incident_id="wrong-id")


def test_id_counters_continue_after_recreating_builder(tmp_path):
    state_path = tmp_path / "trace_ids.json"
    tracker = make_tracker()
    first = tracker.update(make_stats(0))
    tracker.update(make_stats(1, p95_ms=100))
    second = tracker.update(make_stats(2))
    builder1 = TraceCardBuilder(IdGen("trace", state_path), clock=lambda: NOW)
    card1 = builder1.build_detection(first)
    builder2 = TraceCardBuilder(IdGen("trace", state_path), clock=lambda: NOW)
    card2 = builder2.build_detection(second)
    assert card1["evidence"][0]["id"] == "tr-ev-1"
    assert card2["evidence"][0]["id"] == "tr-ev-2"
    assert card1["msg_id"] != card2["msg_id"]


def test_clock_is_normalized_to_utc(tmp_path, started):
    korea = timezone(timedelta(hours=9))
    builder = TraceCardBuilder(IdGen("trace", tmp_path / "ids.json"),
                               clock=lambda: NOW.astimezone(korea))
    assert builder.build_detection(started)["observed_at"] == "2026-11-12T01:00:00.123Z"


def test_naive_clock_is_rejected(tmp_path, started):
    builder = TraceCardBuilder(IdGen("trace", tmp_path / "ids.json"),
                               clock=lambda: NOW.replace(tzinfo=None))
    with pytest.raises(ValueError, match="시간대"):
        builder.build_detection(started)


def test_wrong_id_source_is_rejected():
    with pytest.raises(ValueError, match="trace"):
        TraceCardBuilder(IdGen("metric"))


@pytest.mark.parametrize("value", [float("nan"), float("inf"), {1, 2}])
def test_non_json_metric_values_are_rejected(builder, started, value):
    with pytest.raises(ValueError, match="JSON"):
        builder.build_detection(started, metric_context={"cpu_cores": value})


def test_inconsistent_started_result_is_rejected(builder, started):
    with pytest.raises(ValueError, match="확인된"):
        builder.build_detection(replace(started, active=False))


def test_submillisecond_window_is_not_silently_truncated(builder):
    stats = make_stats()
    shifted = replace(stats, from_ts=stats.from_ts + timedelta(microseconds=1),
                      to_ts=stats.to_ts + timedelta(microseconds=1))
    result = make_tracker().update(shifted)
    with pytest.raises(ValueError, match="밀리초"):
        builder.build_detection(result)