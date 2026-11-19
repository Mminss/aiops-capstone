from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from trace_agent.span import CommonSpan


def make_span(**changes):
    data = {
        "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
        "span_id": "00f067aa0ba902b7",
        "parent_span_id": None,
        "service": "ts-order-service",
        "operation": "GET /orders",
        "start_ts": "2026-11-12T09:00:00+09:00",
        "duration_ms": 25.5,
        "status": "OK",
    }
    data.update(changes)
    return CommonSpan.model_validate(data)


@pytest.mark.parametrize("timestamp", [
    "2026-11-12T09:00:00+09:00",
    "2026-11-12T00:00:00Z",
    datetime(2026, 11, 12, tzinfo=timezone.utc),
])
def test_timestamps_represent_the_same_utc_instant(timestamp):
    span = make_span(start_ts=timestamp)
    assert span.start_ts == datetime(2026, 11, 12, tzinfo=timezone.utc)
    assert span.start_ts.tzinfo is timezone.utc


@pytest.mark.parametrize("changes", [
    {"start_ts": "2026-11-12T09:00:00"},
    {"start_ts": datetime(2026, 11, 12, 9)},
    {"start_ts": 1794441600},
    {"start_ts": True},
    {"duration_ms": -1},
    {"duration_ms": float("nan")},
    {"duration_ms": float("inf")},
    {"duration_ms": -float("inf")},
    {"duration_ms": True},
    {"duration_ms": "25.5"},
    {"service": "   "},
    {"parent_span_id": "00f067aa0ba902b7"},
    {"status": "FAILED"},
    {"duraton_ms": 10},
])
def test_invalid_observations_are_rejected(changes):
    with pytest.raises(ValidationError):
        make_span(**changes)


def test_zero_duration_is_allowed():
    assert make_span(duration_ms=0).duration_ms == 0


def test_attributes_are_not_shared_between_spans():
    first = make_span()
    second = make_span(span_id="b9c7c989f97918e1")
    first.attributes["http.response.status_code"] = 500
    assert second.attributes == {}


def test_span_can_be_saved_and_loaded_as_json():
    span = make_span(attributes={"http.response.status_code": 200})
    restored = CommonSpan.model_validate_json(span.model_dump_json())
    assert restored == span