from pathlib import Path

import pytest

from trace_agent.adapter import MockTraceAdapter
from trace_agent.path import build_request_paths
from trace_agent.span import CommonSpan


def make_span(span_id, parent, service, trace_id="trace-1", **changes):
    data = {
        "trace_id": trace_id,
        "span_id": span_id,
        "parent_span_id": parent,
        "service": service,
        "operation": "test",
        "start_ts": "2026-11-12T00:00:00Z",
        "duration_ms": 1,
    }
    data.update(changes)
    return CommonSpan.model_validate(data)


def test_sample_path_is_reconstructed_from_reversed_input():
    fixture = Path(__file__).parent / "fixtures" / "trace_spans.json"
    spans = MockTraceAdapter(fixture).load_spans()
    paths = build_request_paths(list(reversed(spans)))
    assert len(paths) == 1
    assert paths[0].services == (
        "ts-order-service", "ts-payment-service", "ts-payment-mysql",
    )
    assert paths[0].span_ids == (
        "0000000000000001", "0000000000000002", "0000000000000003",
    )
    assert paths[0].missing_parent_span_id is None


def test_parallel_calls_produce_separate_paths():
    paths = build_request_paths([
        make_span("root", None, "order"),
        make_span("pay", "root", "payment"),
        make_span("inventory", "root", "inventory"),
    ])
    assert {path.services for path in paths} == {
        ("order", "payment"), ("order", "inventory"),
    }


def test_missing_parent_is_reported():
    path, = build_request_paths([make_span("pay", "missing", "payment")])
    assert path.services == ("payment",)
    assert path.missing_parent_span_id == "missing"


def test_same_span_ids_in_different_traces_are_independent():
    paths = build_request_paths([
        make_span("root", None, "order", "trace-1"),
        make_span("child", "root", "payment", "trace-1"),
        make_span("root", None, "frontend", "trace-2"),
        make_span("child", "root", "catalog", "trace-2"),
    ])
    assert {p.trace_id: p.services for p in paths} == {
        "trace-1": ("order", "payment"),
        "trace-2": ("frontend", "catalog"),
    }


def test_parent_in_another_trace_is_not_used():
    paths = build_request_paths([
        make_span("root", None, "order", "trace-1"),
        make_span("pay", "root", "payment", "trace-2"),
    ])
    partial = next(p for p in paths if p.trace_id == "trace-2")
    assert partial.services == ("payment",)
    assert partial.missing_parent_span_id == "root"


def test_parent_relationship_takes_priority_over_clock_order():
    paths = build_request_paths([
        make_span("root", None, "order", start_ts="2026-11-12T00:00:01Z"),
        make_span("pay", "root", "payment", start_ts="2026-11-12T00:00:00Z"),
    ])
    assert paths[0].services == ("order", "payment")


def test_consecutive_same_service_spans_are_collapsed_only_in_services():
    path, = build_request_paths([
        make_span("root", None, "A"),
        make_span("internal", "root", "A"),
        make_span("remote", "internal", "B"),
        make_span("callback", "remote", "A"),
    ])
    assert path.services == ("A", "B", "A")
    assert path.span_ids == ("root", "internal", "remote", "callback")


def test_identical_duplicate_span_is_counted_once():
    root = make_span("root", None, "order")
    child = make_span("pay", "root", "payment")
    path, = build_request_paths([root, child, child])
    assert path.span_ids == ("root", "pay")


def test_conflicting_duplicate_span_is_rejected():
    with pytest.raises(ValueError, match="중복"):
        build_request_paths([
            make_span("root", None, "order"),
            make_span("root", None, "payment"),
        ])


def test_cycle_is_rejected_even_without_a_root_or_leaf():
    with pytest.raises(ValueError, match="순환"):
        build_request_paths([
            make_span("a", "b", "A"),
            make_span("b", "a", "B"),
        ])


def test_empty_input_returns_no_paths():
    assert build_request_paths([]) == []