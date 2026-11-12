from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from trace_agent.aggregation import EdgeStats
from trace_agent.baseline import BaselineSettings
from trace_agent.detector import LatencyTracker


START = datetime(2026, 11, 12, tzinfo=timezone.utc)


def make_settings(persistence_windows=2):
    return BaselineSettings.model_validate({
        "version": "state-test-v1",
        "policy": {
            "min_sample_count": 5,
            "p95_ratio_threshold": 2.0,
            "persistence_windows": persistence_windows,
        },
        "baselines": [{
            "caller": "A", "callee": callee, "baseline_ready": True,
            "p95_ms": 85, "p99_ms": 130, "median_ms": 52, "mad_ms": 11,
        } for callee in ("B", "C")],
    })


def make_stats(window, p95_ms=170, sample_count=5, **changes):
    start = START + timedelta(minutes=window)
    data = {
        "caller": "A", "callee": "B",
        "from_ts": start, "to_ts": start + timedelta(minutes=1),
        "latency_source": "callee_span", "sample_count": sample_count,
        "p95_ms": p95_ms, "p99_ms": max(p95_ms, 200),
        "error_span_count": 0, "unset_span_count": 0,
        "representative_trace_id": f"trace-{window}",
    }
    data.update(changes)
    return EdgeStats(**data)


def test_two_candidates_start_latency_once():
    tracker = LatencyTracker(make_settings())
    results = [tracker.update(make_stats(i)) for i in range(3)]
    assert [r.event for r in results] == ["none", "latency_started", "none"]
    assert [r.consecutive_windows for r in results] == [1, 2, 3]
    assert results[-1].active is True


def test_one_window_confirmation_is_configurable():
    tracker = LatencyTracker(make_settings(persistence_windows=1))
    assert tracker.update(make_stats(0)).event == "latency_started"


def test_recovery_allows_a_new_confirmed_episode():
    tracker = LatencyTracker(make_settings())
    results = [tracker.update(make_stats(i, p95)) for i, p95 in [
        (0, 170), (1, 170), (2, 100), (3, 170), (4, 170),
    ]]
    assert [r.event for r in results] == [
        "none", "latency_started", "latency_recovered", "none", "latency_started",
    ]
    assert results[2].active is False


def test_insufficient_samples_break_confirmation_streak():
    tracker = LatencyTracker(make_settings())
    tracker.update(make_stats(0))
    unknown = tracker.update(make_stats(1, sample_count=4))
    assert unknown.consecutive_windows == 0
    assert tracker.update(make_stats(2)).event == "none"
    assert tracker.update(make_stats(3)).event == "latency_started"


def test_insufficient_samples_do_not_recover_active_latency():
    tracker = LatencyTracker(make_settings())
    tracker.update(make_stats(0))
    tracker.update(make_stats(1))
    unknown = tracker.update(make_stats(2, sample_count=4))
    assert unknown.event == "none"
    assert unknown.active is True
    recovered = tracker.update(make_stats(3, 100, error_span_count=1))
    assert recovered.event == "latency_recovered"
    assert recovered.assessment.stats.error_span_count == 1


def test_gap_breaks_confirmation_streak():
    tracker = LatencyTracker(make_settings())
    tracker.update(make_stats(0))
    assert tracker.update(make_stats(2)).consecutive_windows == 1
    assert tracker.update(make_stats(3)).event == "latency_started"


def test_gap_does_not_implicitly_recover_active_latency():
    tracker = LatencyTracker(make_settings())
    tracker.update(make_stats(0))
    tracker.update(make_stats(1))
    result = tracker.update(make_stats(3))
    assert result.event == "none"
    assert result.active is True


def test_replaying_latest_window_does_not_count_or_emit_again():
    tracker = LatencyTracker(make_settings())
    first = make_stats(0)
    tracker.update(first)
    replay = tracker.update(first)
    assert replay.duplicate_window is True
    assert replay.consecutive_windows == 1
    second = make_stats(1)
    assert tracker.update(second).event == "latency_started"
    assert tracker.update(second).event == "none"


def test_conflicting_replay_is_rejected_without_changing_state():
    tracker = LatencyTracker(make_settings())
    tracker.update(make_stats(0))
    with pytest.raises(ValueError, match="내용"):
        tracker.update(make_stats(0, 340))
    assert tracker.update(make_stats(1)).event == "latency_started"


@pytest.mark.parametrize("case", ["past", "overlap", "width", "empty", "naive"])
def test_invalid_window_does_not_change_state(case):
    tracker = LatencyTracker(make_settings())
    tracker.update(make_stats(0))
    invalid = {
        "past": make_stats(-1),
        "overlap": replace(make_stats(1), from_ts=START + timedelta(seconds=30),
                           to_ts=START + timedelta(seconds=90)),
        "width": replace(make_stats(1), to_ts=START + timedelta(seconds=90)),
        "empty": replace(make_stats(1), to_ts=START + timedelta(minutes=1)),
        "naive": replace(make_stats(1), from_ts=START.replace(tzinfo=None)),
    }[case]
    with pytest.raises(ValueError):
        tracker.update(invalid)
    assert tracker.update(make_stats(1)).event == "latency_started"


def test_service_edges_have_independent_confirmation_state():
    tracker = LatencyTracker(make_settings())
    tracker.update(make_stats(0, callee="B"))
    tracker.update(make_stats(0, callee="C"))
    assert tracker.update(make_stats(1, callee="B")).event == "latency_started"
    assert tracker.update(make_stats(1, callee="C")).event == "latency_started"


def test_measurement_sources_do_not_share_state():
    tracker = LatencyTracker(make_settings())
    tracker.update(make_stats(0))
    unknown = tracker.update(make_stats(0, latency_source="client_span"))
    assert unknown.assessment.status == "baseline_missing"
    assert tracker.update(make_stats(1)).event == "latency_started"


@pytest.mark.parametrize("case", ["missing", "not_ready"])
def test_unavailable_baseline_does_not_create_anomaly(case):
    data = make_settings().model_dump()
    if case == "missing":
        data["baselines"] = []
    else:
        data["baselines"][0]["baseline_ready"] = False
    tracker = LatencyTracker(BaselineSettings.model_validate(data))
    result = tracker.update(make_stats(0))
    assert result.event == "none"
    assert result.consecutive_windows == 0


def test_tracker_uses_its_own_configuration_snapshot():
    settings = make_settings()
    tracker = LatencyTracker(settings)
    settings.baselines.clear()
    tracker.update(make_stats(0))
    assert tracker.update(make_stats(1)).event == "latency_started"


def test_equivalent_timezone_window_is_a_replay():
    tracker = LatencyTracker(make_settings())
    stats = make_stats(0)
    tracker.update(stats)
    korea = timezone(timedelta(hours=9))
    replay = tracker.update(replace(
        stats, from_ts=stats.from_ts.astimezone(korea), to_ts=stats.to_ts.astimezone(korea),
    ))
    assert replay.duplicate_window is True
    assert replay.consecutive_windows == 1