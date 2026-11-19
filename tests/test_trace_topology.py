from pathlib import Path

import pytest

from trace_agent.adapter import MockTraceAdapter
from trace_agent.span import CommonSpan
from trace_agent.topology import build_topology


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


def test_sample_edges_use_callee_span_duration():
    fixture = Path(__file__).parent / "fixtures" / "trace_spans.json"
    topology = build_topology(MockTraceAdapter(fixture).load_spans())
    assert len(topology.paths) == 1
    assert [(e.caller, e.callee, e.duration_ms) for e in topology.edge_observations] == [
        ("ts-order-service", "ts-payment-service", 620),
        ("ts-payment-service", "ts-payment-mysql", 510),
    ]
    assert all(e.latency_source == "callee_span" for e in topology.edge_observations)


def test_same_service_internal_span_does_not_create_edge():
    topology = build_topology([
        make_span("root", None, "A"),
        make_span("internal", "root", "A"),
        make_span("remote", "internal", "B", duration_ms=10),
    ])
    edge, = topology.edge_observations
    assert (edge.caller, edge.callee, edge.duration_ms) == ("A", "B", 10)
    assert (edge.parent_span_id, edge.span_id) == ("internal", "remote")


def test_shared_prefix_is_not_counted_twice():
    topology = build_topology([
        make_span("root", None, "order"),
        make_span("pay", "root", "payment"),
        make_span("db", "pay", "database"),
        make_span("queue", "pay", "queue"),
    ])
    assert len(topology.paths) == 2
    pairs = [(e.caller, e.callee) for e in topology.edge_observations]
    assert len(pairs) == 3
    assert pairs.count(("order", "payment")) == 1


def test_separate_calls_between_same_services_are_preserved():
    topology = build_topology([
        make_span("root", None, "order"),
        make_span("pay-1", "root", "payment", duration_ms=10),
        make_span("pay-2", "root", "payment", duration_ms=20),
    ])
    assert {e.span_id for e in topology.edge_observations} == {"pay-1", "pay-2"}
    assert sorted(e.duration_ms for e in topology.edge_observations) == [10, 20]


def test_reused_span_ids_across_traces_are_independent():
    topology = build_topology([
        make_span("root", None, "A", "trace-1"),
        make_span("child", "root", "B", "trace-1"),
        make_span("root", None, "X", "trace-2"),
        make_span("child", "root", "Y", "trace-2"),
    ])
    assert {e.trace_id: (e.caller, e.callee) for e in topology.edge_observations} == {
        "trace-1": ("A", "B"), "trace-2": ("X", "Y"),
    }


def test_unknown_parent_does_not_create_an_invented_edge():
    topology = build_topology([make_span("pay", "missing", "payment")])
    assert topology.edge_observations == ()
    assert topology.paths[0].missing_parent_span_id == "missing"


def test_observed_edge_in_partial_trace_is_preserved():
    topology = build_topology([
        make_span("pay", "missing", "payment"),
        make_span("db", "pay", "database"),
    ])
    edge, = topology.edge_observations
    assert (edge.caller, edge.callee) == ("payment", "database")
    assert topology.paths[0].missing_parent_span_id == "missing"


@pytest.mark.parametrize("caller_status, callee_status", [
    ("ERROR", "OK"), ("OK", "ERROR"), ("OK", "UNSET"),
])
def test_edge_preserves_callee_status(caller_status, callee_status):
    topology = build_topology([
        make_span("root", None, "A", status=caller_status),
        make_span("child", "root", "B", status=callee_status),
    ])
    assert topology.edge_observations[0].status == callee_status


def test_input_order_does_not_change_topology():
    spans = [make_span("root", None, "A"), make_span("child", "root", "B")]
    assert build_topology(spans) == build_topology(list(reversed(spans)))


def test_empty_input_has_no_paths_or_edges():
    topology = build_topology([])
    assert topology.paths == ()
    assert topology.edge_observations == ()