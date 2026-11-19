import json
from pathlib import Path

import pytest

from common.envelope import parse_card
from trace_agent import demo
from trace_agent.lookup import TraceIdLookup
from trace_agent.server import TraceQueryService

from test_trace_path import make_span
from test_trace_server import connect, live_server, response, snapshot  # noqa: F401


def evidence(caller="A", callee="B", **changes):
    data = {
        "caller": caller, "callee": callee, "p95_ms": 510,
        "baseline": {"p95_ms": 95}, "latency_source": "callee_span",
        "window": {"from": "2026-11-12T00:00:00.000Z", "to": "2026-11-12T00:01:00.000Z"},
        "representative_trace_id": "a-different-trace",
    }
    data.update(changes)
    return {"id": "tr-ev-1", "ev_code": "EV-12", "detail": "saved window", "data": data}


def chain(**child_changes):
    return [make_span("a", None, "A", status="OK"),
            make_span("b", "a", "B", status="OK", **child_changes)]


def test_found_and_missing_are_scoped_to_requested_service():
    lookup = TraceIdLookup(chain(), [evidence()])
    found, missing = lookup.check_trace_ids(["trace-1", "missing"], "A")
    assert missing == {"trace_id": "missing", "found": False}
    assert lookup.check_trace_ids(["trace-1"], "other") == [{"trace_id": "trace-1", "found": False}]
    assert found["span_status"] == "OK" and found["request_path"] == ["A", "B"]
    edge, = found["anomalous_edges"]
    assert edge["p95_ms"] == 510 and edge["baseline_p95_ms"] == 95
    assert edge["statistic_scope"] == "edge_window" and edge["evidence_id"] == "tr-ev-1"


def test_downstream_error_does_not_change_requested_service_span_status():
    spans = chain() + [make_span("c", "b", "C", status="ERROR")]
    lookup = TraceIdLookup(spans, [evidence("B", "C")])
    result, = lookup.check_trace_ids(["trace-1"], "A")
    assert result["span_status"] == "OK"
    assert result["request_path"] == ["A", "B", "C"]
    assert result["anomalous_edges"][0]["callee"] == "C"
    assert lookup.check_trace_ids(["trace-1"], "C")[0]["span_status"] == "ERROR"


@pytest.mark.parametrize("statuses,expected", [
    (["OK", "OK"], "OK"), (["OK", "UNSET"], "UNSET"),
    (["UNSET", "ERROR"], "ERROR"),
])
def test_multiple_service_spans_preserve_error_and_unset(statuses, expected):
    spans = [make_span(str(i), None if i == 0 else str(i - 1), "A", status=status)
             for i, status in enumerate(statuses)]
    assert TraceIdLookup(spans, []).check_trace_ids(["trace-1"], "A")[0]["span_status"] == expected


def test_branch_paths_are_separate_and_unrelated_sibling_evidence_is_excluded():
    spans = chain() + [make_span("c", "a", "C")]
    other = evidence("A", "C")
    other["id"] = "tr-ev-2"
    lookup = TraceIdLookup(spans, [evidence(), other])
    root, = lookup.check_trace_ids(["trace-1"], "A")
    assert root["request_paths"] == [["A", "B"], ["A", "C"]]
    assert root["request_path"] == ["A", "B"] and root["request_path_is_representative"]
    branch, = lookup.check_trace_ids(["trace-1"], "B")
    assert [edge["callee"] for edge in branch["anomalous_edges"]] == ["B"]


def test_orphan_path_keeps_missing_parent_reference():
    lookup = TraceIdLookup([make_span("b", "not-collected", "B")], [])
    result, = lookup.check_trace_ids(["trace-1"], "B")
    assert result["request_path"] == ["B"]
    assert result["missing_parent_span_ids"] == ["not-collected"]
    assert result["anomalous_edges"] == []


@pytest.mark.parametrize("start,expected", [
    ("2026-11-12T00:00:00Z", 1),
    ("2026-11-12T00:01:00Z", 0),
    ("2026-11-12T09:00:30+09:00", 1),
])
def test_saved_edge_requires_same_request_edge_and_half_open_window(start, expected):
    lookup = TraceIdLookup(chain(start_ts=start), [evidence()])
    result, = lookup.check_trace_ids(["trace-1"], "A")
    assert len(result["anomalous_edges"]) == expected


def test_lookup_does_not_invent_evidence_for_slow_spans():
    result, = TraceIdLookup(chain(duration_ms=5000), []).check_trace_ids(["trace-1"], "A")
    assert result["found"] and result["anomalous_edges"] == []


def test_input_order_duplicates_and_output_mutations_are_independent():
    lookup = TraceIdLookup(chain(), [evidence()])
    results = lookup.check_trace_ids(["missing", "trace-1", "trace-1"], "A")
    assert [item["trace_id"] for item in results] == ["missing", "trace-1", "trace-1"]
    results[1]["anomalous_edges"][0]["p95_ms"] = 0
    assert results[2]["anomalous_edges"][0]["p95_ms"] == 510
    assert lookup.check_trace_ids(["trace-1"], "A")[0] == results[2]


@pytest.mark.parametrize("ids,service", [
    ([], "A"), (["x"] * 21, "A"), ("trace-1", "A"),
    ([True], "A"), ([1], "A"), ([""], "A"), ([" x"], "A"),
    (["trace-1"], " "), (["trace-1"], None),
])
def test_invalid_lookup_arguments_are_rejected(ids, service):
    with pytest.raises(ValueError):
        TraceIdLookup([], []).check_trace_ids(ids, service)


def test_exactly_twenty_ids_are_allowed():
    assert len(TraceIdLookup([], []).check_trace_ids([f"id-{i}" for i in range(20)], "A")) == 20


def test_snapshot_is_independent_of_source_object_changes():
    spans, item = chain(), evidence()
    lookup = TraceIdLookup(spans, [item])
    spans[0].service = "changed"
    item["data"]["p95_ms"] = 0
    result, = lookup.check_trace_ids(["trace-1"], "A")
    assert result["found"] and result["anomalous_edges"][0]["p95_ms"] == 510


def test_corrupt_requested_topology_is_error_and_does_not_poison_other_trace():
    spans = chain() + [make_span("x", "y", "A", "bad"), make_span("y", "x", "B", "bad")]
    lookup = TraceIdLookup(spans, [])
    assert lookup.check_trace_ids(["trace-1"], "A")[0]["found"]
    with pytest.raises(ValueError):
        lookup.check_trace_ids(["bad"], "A")


@pytest.mark.parametrize("changes", [
    {"baseline": {"p95_ms": 0}}, {"p95_ms": float("nan")},
    {"window": {"from": "2026-11-12T00:00:00", "to": "2026-11-12T00:01:00Z"}},
])
def test_invalid_stored_evidence_cannot_be_presented_as_empty_anomalies(changes):
    with pytest.raises(ValueError):
        TraceIdLookup(chain(), [evidence(**changes)])


def span_rows(manifest):
    return json.loads(Path(manifest["source_path"]).read_text(encoding="utf-8"))


async def test_mcp_lookup_schema_and_envelope_keep_correlation_without_new_ids(live_server):
    async with connect(live_server) as (session, manifest):
        tool = next(tool for tool in (await session.list_tools()).tools if tool.name == "check_trace_ids")
        assert tool.inputSchema["properties"]["trace_ids"]["maxItems"] == 20
        spans = span_rows(manifest)
        target = next(span["trace_id"] for span in spans if span["start_time"] == manifest["windows"][0]["from"])
        ids = Path(manifest["ids_path"])
        before = ids.read_bytes()
        arguments = {"trace_ids": [target, "missing"], "service": demo.ORDER,
                     "msg_id": "log-request-1", "incident_id": "INC-20261112-001"}
        raw = response(await session.call_tool("check_trace_ids", arguments))
        parsed, rejected = parse_card(raw)
        assert rejected is None and parsed.source == "trace" and parsed.type == "none"
        assert parsed.reply_to == "log-request-1" and parsed.incident_id == "INC-20261112-001"
        assert parsed.basis is None and parsed.evidence == []
        assert parsed.context["scope"] == "selected_run_snapshot"
        found, missing = parsed.context["results"]
        assert found["span_status"] == "OK" and len(found["anomalous_edges"]) == 2
        assert missing == {"trace_id": "missing", "found": False}
        again = response(await session.call_tool("check_trace_ids", arguments))
        assert again["context"] == raw["context"] and again["msg_id"] != raw["msg_id"]
        twenty = response(await session.call_tool("check_trace_ids", {
            "trace_ids": [target] + [f"missing-{i}" for i in range(19)], "service": demo.ORDER,
        }))
        assert len(twenty["context"]["results"]) == 20
        assert ids.read_bytes() == before


@pytest.mark.parametrize("changes", [
    {"trace_ids": []}, {"trace_ids": ["x"] * 21}, {"trace_ids": [3]},
    {"trace_ids": [" "]}, {"service": ""}, {"incident_id": "bad"}, {"msg_id": ""},
])
async def test_mcp_rejects_invalid_lookup_and_stays_usable(live_server, changes):
    async with connect(live_server) as (session, manifest):
        arguments = {"trace_ids": ["missing"], "service": demo.ORDER, **changes}
        assert (await session.call_tool("check_trace_ids", arguments)).isError
        valid = response(await session.call_tool("check_trace_ids", {
            "trace_ids": ["missing"], "service": demo.ORDER,
        }))
        assert valid["context"]["results"] == [{"trace_id": "missing", "found": False}]


@pytest.mark.parametrize("corrupt", [False, True])
async def test_unavailable_span_snapshot_is_tool_error_not_found_false(live_server, corrupt):
    async with connect(live_server) as (session, manifest):
        source = Path(manifest["source_path"])
        if corrupt:
            source.write_text("not json", encoding="utf-8")
        else:
            source.unlink()
        result = await session.call_tool("check_trace_ids", {"trace_ids": ["missing"], "service": demo.ORDER})
        assert result.isError
        evidence_card = response(await session.call_tool("get_evidence", {
            "service": demo.ORDER, "from": manifest["query_from"], "to": manifest["query_to"],
        }))
        assert len(evidence_card["evidence"]) == 1


def test_selected_run_and_cached_results_are_stable_after_other_demo(snapshot):
    path, manifest = snapshot
    query = TraceQueryService(path)
    trace_id = span_rows(manifest)[0]["trace_id"]
    first = query.check_trace_ids([trace_id], demo.ORDER)
    demo.run_demo(path.parent, manifest["baseline_path"])
    Path(manifest["source_path"]).unlink()
    again = query.check_trace_ids([trace_id], demo.ORDER)
    assert again["context"] == first["context"]
    assert again["context"]["run_id"] == manifest["run_id"]


@pytest.mark.parametrize("span_status", ["OK", "ERROR"])
async def test_log_client_reads_trace_mcp_and_preserves_saved_state(live_server, span_status):
    from log_agent.peers import McpTraceChecker, summarize_traces
    from trace_agent.store import SQLiteEvidenceStore

    url, manifest = live_server
    rows = span_rows(manifest)
    target = rows[0]["trace_id"]
    for row in rows:
        if row["trace_id"] == target and row["service_name"] == demo.ORDER:
            row["status"] = span_status
    Path(manifest["source_path"]).write_text(json.dumps(rows), encoding="utf-8")
    ids_path = Path(manifest["ids_path"])
    before_ids = ids_path.read_bytes()
    store = SQLiteEvidenceStore(manifest["database_path"])
    before_cards = [store.get_card(mid) for mid in manifest["msg_ids"]]

    checker = McpTraceChecker(url)
    results = await checker.check(demo.ORDER, [target, "missing"], "INC-20261112-001")
    assert results is not None and len(results) == 2
    assert results[0]["trace_id"] == target and results[0]["found"] is True
    assert results[0]["span_status"] == span_status
    assert results[1] == {"trace_id": "missing", "found": False}
    summary = summarize_traces(results)
    assert summary["checked"] == 2 and summary["found"] == 1
    assert summary["span_error"] == int(span_status == "ERROR")
    assert summary["log_only_trace_ids"] == ([target] if span_status == "OK" else [])
    assert summary["representative_trace_id"] == target
    assert summary["anomalous_edge_evidence_ids"] == sorted(
        card["evidence"][0]["id"] for card in before_cards
    )

    limited = await checker.check(demo.ORDER, [target] + [f"missing-{i}" for i in range(20)])
    assert limited is not None and len(limited) == 20
    assert limited[-1] == {"trace_id": "missing-18", "found": False}
    assert ids_path.read_bytes() == before_ids
    assert before_cards == [store.get_card(mid) for mid in manifest["msg_ids"]]
    records = store.get_summary_records(
        demo.ORDER, manifest["query_from"], manifest["query_to"], "INC-20261112-001",
    )
    assert records and all(record["bound_incident_id"] is None for record in records)
