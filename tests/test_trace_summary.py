from copy import deepcopy
from pathlib import Path

import pytest

from common.envelope import parse_card
from trace_agent import demo
from trace_agent.server import TraceQueryService
from trace_agent.store import SQLiteEvidenceStore
from trace_agent.summary import summarize_incident

from test_trace_path import make_span
from test_trace_server import connect, live_server, response, snapshot  # noqa: F401
from test_trace_store import detection, INC1, INC2


START = "2026-11-12T00:00:00.000Z"
END = "2026-11-12T00:01:00.000Z"


def record(number=1, bound=None, **changes):
    card = detection(number)
    card["evidence"][0]["data"].update(changes)
    return {"msg_id": card["msg_id"], "bound_incident_id": bound, "evidence": card["evidence"][0]}


def spans(at=START):
    return [make_span("a", None, "A", status="OK", start_ts=at),
            make_span("b", "a", "B", status="OK", start_ts=at)]


def summarize(rows, points=None, **changes):
    arguments = {"incident_id": INC1, "service": "A", "from_ts": START, "to_ts": END}
    arguments.update(changes)
    return summarize_incident(points, rows, **arguments)


def test_confirmed_unbound_and_other_incident_evidence_are_distinct():
    status, data = summarize([record(1, INC1), record(2), record(3, INC2)], spans())
    assert status == "summary_available" and data["association_status"] == "mixed"
    assert [item["evidence_id"] for item in data["evidence_summary"]] == ["tr-ev-1"]
    assert [item["evidence_id"] for item in data["unbound_evidence_summary"]] == ["tr-ev-2"]
    assert data["unbound_evidence_summary"][0]["bound_incident_id"] is None
    assert data["dependency"] == [{"caller": "A", "callee": "B", "call_count": 1,
                                    "trace_count": 1, "error_span_count": 0}]
    assert data["request_path"][0]["services"] == ["A", "B"]
    assert "trace-3" not in data["representative_trace_ids"]
    assert not {"action", "actions", "outcome", "raw_spans"}.intersection(data)


def test_store_filters_service_window_and_binding_without_changing_card(tmp_path):
    store = SQLiteEvidenceStore(tmp_path / "db.sqlite3")
    hinted = detection(1)
    hinted["incident_id"] = INC1
    for card in (hinted, detection(2), detection(3), detection(4, service="X")):
        store.save_card(card)
    store.bind_incident("tr-msg-2", INC1)
    store.bind_incident("tr-msg-3", INC2)
    rows = store.get_summary_records("A", START, END, INC1)
    assert {row["msg_id"]: row["bound_incident_id"] for row in rows} == {"tr-msg-1": None, "tr-msg-2": INC1}
    assert store.get_card("tr-msg-1") == hinted
    store.bind_incident("tr-msg-1", INC1)
    assert all(row["bound_incident_id"] == INC1 for row in store.get_summary_records("A", START, END, INC1))
    assert store.get_card("tr-msg-1") == hinted
    assert store.get_summary_records("A", END, "2026-11-12T00:02:00Z", INC1) == []
    with pytest.raises(ValueError):
        store.get_summary_records("A", "2026-11-12T09:00:00+09:00:00.000001", END, INC1)


def test_store_summary_is_not_limited_to_get_evidence_default_top_five(tmp_path):
    store = SQLiteEvidenceStore(tmp_path / "db.sqlite3")
    for number in range(1, 8):
        store.save_card(detection(number))
    rows = store.get_summary_records("A", START, END, INC1)
    assert len(rows) == 7
    rows[0]["evidence"]["data"]["p95_ms"] = 0
    assert store.get_card("tr-msg-1")["evidence"][0]["data"]["p95_ms"] == 200


def test_branch_paths_do_not_invent_links_or_double_count_shared_calls():
    points = spans() + [make_span("c", "a", "C"), make_span("d", "b", "D")]
    _, data = summarize([], points + [points[1]])
    assert data["counts"]["path_count"] == 2
    assert {(edge["caller"], edge["callee"], edge["call_count"]) for edge in data["dependency"]} == {
        ("A", "B", 1), ("A", "C", 1), ("B", "D", 1),
    }
    _, branch = summarize([], points, service="B")
    assert [path["services"] for path in branch["request_path"]] == [["A", "B", "D"]]
    orphan = [make_span("b", "not-collected", "B")]
    _, partial = summarize([], orphan, service="B")
    assert partial["request_path"][0]["missing_parent_span_ids"] == ["not-collected"]


@pytest.mark.parametrize("at,count", [(START, 1), (END, 0), ("2026-11-12T09:00:30+09:00", 1)])
def test_span_selection_uses_half_open_service_start_window(at, count):
    _, data = summarize([], spans(at))
    assert data["counts"]["trace_count"] == count


def test_full_observed_paths_keep_parent_outside_window_but_edge_counts_are_scoped():
    points = [make_span("a", None, "A", start_ts="2026-11-11T23:59:59Z"),
              make_span("b", "a", "B", start_ts=START),
              make_span("c", "b", "C", start_ts=END)]
    _, data = summarize([], points, service="B")
    assert data["request_path"][0]["services"] == ["A", "B", "C"]
    assert [(edge["caller"], edge["callee"]) for edge in data["dependency"]] == [("A", "B")]


def test_missing_span_snapshot_keeps_evidence_as_partial_and_no_data_is_not_normal():
    status, data = summarize([record(1, INC1)])
    assert status == "partial" and data["span_status"] == "unavailable"
    assert data["evidence_summary"][0]["evidence_id"] == "tr-ev-1"
    assert data["representative_trace_ids"] == ["trace-1"]
    assert summarize([])[0] == "unavailable"
    assert summarize([], [])[0] == "no_data"


def test_invalid_requested_topology_is_partial_without_hiding_saved_evidence():
    cycle = [make_span("a", "b", "A"), make_span("b", "a", "B")]
    status, data = summarize([record()], cycle)
    assert status == "partial" and data["span_status"] == "invalid"
    assert data["dependency"] == data["request_path"] == []
    unrelated = cycle + [make_span("a", None, "X", "other")]
    assert summarize([], unrelated, service="X")[0] == "summary_available"


def test_original_evidence_window_is_not_clipped_and_inputs_are_not_mutated():
    rows, points = [record()], spans()
    saved = deepcopy(rows)
    _, data = summarize(rows, points, from_ts="2026-11-12T00:00:30Z")
    assert data["unbound_evidence_summary"][0]["window"] == {"from": START, "to": END}
    data["unbound_evidence_summary"][0]["window"]["from"] = "changed"
    assert rows == saved and points[0].start_ts.isoformat().startswith("2026-11-12T00:00:00")


def test_summary_limits_preserve_total_counts_and_report_truncation():
    rows, points = [], []
    for number in range(1, 57):
        rows.append(record(number, callee=f"B-{number}"))
        points += [make_span("a", None, "A", f"trace-{number}"),
                   make_span("b", "a", f"B-{number}", f"trace-{number}")]
    _, data = summarize(rows, points)
    assert data["counts"]["trace_count"] == data["counts"]["unbound_evidence_count"] == 56
    assert len(data["dependency"]) == len(data["request_path"]) == len(data["unbound_evidence_summary"]) == 50
    assert len(data["representative_trace_ids"]) == 20
    assert data["truncated"] == {"dependency": True, "request_path": True, "evidence_summary": False,
                                  "unbound_evidence_summary": True, "representative_trace_ids": True}


@pytest.mark.parametrize("changes", [
    {"p95_ms": float("nan")}, {"baseline": {"p95_ms": 0}},
    {"sample_count": True}, {"representative_trace_id": ""},
])
def test_corrupt_evidence_cannot_look_like_successful_empty_summary(changes):
    with pytest.raises(ValueError):
        summarize([record(**changes)], spans())


@pytest.mark.parametrize("changes", [
    {"incident_id": "INC-1"}, {"incident_id": None}, {"service": " "},
    {"from_ts": END, "to_ts": START}, {"from_ts": "2026-11-12T00:00:00"},
    {"from_ts": "2026-11-12T00:00:00.000001Z"}, {"to_ts": START}, {"from_ts": False},
    {"from_ts": "2026-11-12T09:00:00+09:00:00.000001"},
])
def test_invalid_summary_queries_are_rejected(changes):
    with pytest.raises(ValueError):
        summarize([], [], **changes)


def arguments(manifest, **changes):
    return {"incident_id": INC1, "service": demo.ORDER, "from": manifest["query_from"],
            "to": manifest["query_to"], "msg_id": "knowledge-request-1", **changes}


async def test_mcp_summary_correlation_live_binding_and_read_only_evidence(live_server):
    async with connect(live_server) as (session, manifest):
        tool = next(tool for tool in (await session.list_tools()).tools if tool.name == "get_incident_summary")
        assert {"incident_id", "service", "from", "to"}.issubset(tool.inputSchema["required"])
        assert "from_" not in tool.inputSchema["properties"]
        store = SQLiteEvidenceStore(manifest["database_path"])
        original = store.get_card(manifest["msg_ids"][0])
        ids = Path(manifest["ids_path"])
        before = ids.read_bytes()
        raw = response(await session.call_tool("get_incident_summary", arguments(manifest)))
        card, rejected = parse_card(raw)
        assert rejected is None and card.type == "none" and card.source == "trace"
        assert card.incident_id == INC1 and card.reply_to == "knowledge-request-1"
        assert card.basis is None and card.evidence == [] and card.context["run_id"] == manifest["run_id"]
        data = card.context["data"]
        assert data["association_status"] == "unconfirmed"
        assert data["counts"]["confirmed_evidence_count"] == 0 and data["counts"]["unbound_evidence_count"] == 1
        assert len(data["dependency"]) == 2 and data["request_path"][0]["services"] == [demo.ORDER, demo.PAYMENT, demo.DATABASE]
        store.bind_incident(original["msg_id"], INC1)
        changed = response(await session.call_tool("get_incident_summary", arguments(manifest)))
        assert changed["context"]["data"]["association_status"] == "confirmed"
        other = response(await session.call_tool("get_incident_summary", arguments(manifest, incident_id=INC2)))
        assert other["context"]["data"]["evidence_summary"] == other["context"]["data"]["unbound_evidence_summary"] == []
        assert store.get_card(original["msg_id"]) == original and ids.read_bytes() == before


@pytest.mark.parametrize("changes", [
    {"incident_id": "bad"}, {"incident_id": None}, {"service": " "},
    {"from": "2026-11-12T00:00:00"}, {"from": "2026-11-12T00:00:00.000001Z"},
    {"to": "2020-01-01T00:00:00Z"}, {"msg_id": ""},
    {"from": "2026-11-12T09:00:00+09:00:00.000001"},
])
async def test_mcp_invalid_input_is_tool_error_and_service_remains_usable(live_server, changes):
    async with connect(live_server) as (session, manifest):
        assert (await session.call_tool("get_incident_summary", arguments(manifest, **changes))).isError
        valid = response(await session.call_tool("get_incident_summary", arguments(manifest)))
        assert valid["context"]["status"] == "summary_available"


@pytest.mark.parametrize("corrupt", [False, True])
async def test_mcp_missing_span_data_yields_partial_then_can_recover(live_server, corrupt):
    async with connect(live_server) as (session, manifest):
        path = Path(manifest["source_path"])
        before = path.read_bytes()
        if corrupt:
            path.write_text("not json", encoding="utf-8")
        else:
            path.unlink()
        raw = response(await session.call_tool("get_incident_summary", arguments(manifest)))
        assert raw["context"]["status"] == "partial"
        assert raw["context"]["data"]["span_status"] == "unavailable"
        assert len(raw["context"]["data"]["unbound_evidence_summary"]) == 1
        assert raw["context"]["data"]["dependency"] == []
        path.write_bytes(before)
        again = response(await session.call_tool("get_incident_summary", arguments(manifest)))
        assert again["context"]["data"]["span_status"] == "available"


def test_cached_snapshot_and_returned_metadata_do_not_leak_mutable_state(snapshot):
    path, manifest = snapshot
    query = TraceQueryService(path)
    first = query.get_incident_summary(INC1, demo.ORDER, manifest["query_from"], manifest["query_to"])
    first["context"]["available_span_window"]["from"] = "changed"
    first["context"]["data"]["request_path"][0]["services"].clear()
    Path(manifest["source_path"]).unlink()
    again = query.get_incident_summary(INC1, demo.ORDER, manifest["query_from"], manifest["query_to"])
    assert again["context"]["available_span_window"]["from"] == manifest["query_from"]
    assert again["context"]["data"]["request_path"][0]["services"][0] == demo.ORDER
