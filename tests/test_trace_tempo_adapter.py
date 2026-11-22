import asyncio
import base64
from copy import deepcopy
from datetime import datetime, timezone

import httpx
import pytest

import trace_agent.tempo_adapter as adapter
from trace_agent.tempo import TempoQueryClient, TempoQueryError
from trace_agent.tempo_adapter import TempoDataError, decode_tempo_trace, fetch_tempo_window


TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
SPAN = "00f067aa0ba902b7"
START_NS = 1795305600123456789
START = "2026-11-22T00:00:00.000Z"
END = "2026-11-22T00:01:00.000Z"


def payload():
    return {"resourceSpans": [{
        "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "orders"}}]},
        "scopeSpans": [{"spans": [{
            "traceId": TRACE, "spanId": SPAN, "name": "GET /orders",
            "startTimeUnixNano": str(START_NS), "endTimeUnixNano": str(START_NS + 42125678),
            "status": {"code": 2},
            "attributes": [{"key": "http.status_code", "value": {"intValue": "500"}}],
        }]}],
    }]}


def row(body):
    return body["resourceSpans"][0]["scopeSpans"][0]["spans"][0]


def client(handler):
    return TempoQueryClient("http://tempo.invalid", transport=httpx.MockTransport(handler))


def test_otlp_integer_nanoseconds_duration_service_and_scoped_attributes():
    item, = decode_tempo_trace(payload(), expected_trace_id=TRACE)
    assert item.trace_id == TRACE and item.span_id == SPAN and item.parent_span_id is None
    assert item.service == "orders" and item.operation == "GET /orders" and item.status == "ERROR"
    assert item.duration_ms == pytest.approx(42.125678)
    assert item.start_ts == datetime(2026, 11, 22, 0, 0, 0, 123456, tzinfo=timezone.utc)
    assert item.attributes == {"resource": {"service.name": "orders"}, "span": {"http.status_code": 500}}


def test_legacy_batch_library_spans_and_base64_ids_are_normalized():
    body = payload()
    batch, = body.pop("resourceSpans")
    batch["instrumentationLibrarySpans"] = batch.pop("scopeSpans")
    item = batch["instrumentationLibrarySpans"][0]["spans"][0]
    item["traceId"] = base64.b64encode(bytes.fromhex(TRACE)).decode()
    item["spanId"] = base64.b64encode(bytes.fromhex(SPAN)).decode()
    item["parentSpanId"] = base64.b64encode(bytes(8)).decode()
    decoded, = decode_tempo_trace({"batches": [batch]}, expected_trace_id=TRACE)
    assert decoded.trace_id == TRACE and decoded.span_id == SPAN and decoded.parent_span_id is None


@pytest.mark.parametrize("status, expected", [(None, "UNSET"), ({}, "UNSET"),
    ({"code": 0}, "UNSET"), ({"code": 1}, "OK"), ({"code": 2}, "ERROR"),
    ({"code": "STATUS_CODE_ERROR"}, "ERROR"), ({"code": "STATUS_CODE_OK"}, "OK")])
def test_otlp_status_preserves_unset_ok_and_error(status, expected):
    body = payload()
    row(body)["status"] = status
    assert decode_tempo_trace(body)[0].status == expected


@pytest.mark.parametrize("changes", [
    {"traceId": "0" * 32}, {"spanId": "0" * 16}, {"spanId": "not-an-id"},
    {"parentSpanId": SPAN}, {"startTimeUnixNano": True},
    {"endTimeUnixNano": str(START_NS - 1)}, {"name": ""}, {"status": {"code": 99}},
])
def test_invalid_span_is_not_silently_skipped(changes):
    body = payload()
    row(body).update(changes)
    with pytest.raises(TempoDataError):
        decode_tempo_trace(body)


@pytest.mark.parametrize("body", [{}, {"resourceSpans": []}, {"resourceSpans": None},
    {"resourceSpans": [], "batches": []}, {"resourceSpans": [{}]}, {"partial": True}])
def test_empty_unknown_or_partial_trace_is_unavailable(body):
    with pytest.raises(TempoDataError):
        decode_tempo_trace(body)


def test_mismatched_trace_response_and_conflicting_duplicate_are_rejected():
    with pytest.raises(TempoDataError, match="unexpected trace_id"):
        decode_tempo_trace(payload(), expected_trace_id="a" * 32)
    body = payload()
    rows = body["resourceSpans"][0]["scopeSpans"][0]["spans"]
    rows.append(deepcopy(rows[0]))
    assert len(decode_tempo_trace(body)) == 1
    rows[1]["name"] = "different operation"
    with pytest.raises(TempoDataError, match="Conflicting duplicate"):
        decode_tempo_trace(body)


def test_64_bit_trace_ids_are_zero_padded_and_nested_attributes_are_preserved():
    body = payload()
    row(body)["traceId"] = "d6e9329d67b6146a"
    row(body)["attributes"] = [{"key": "values", "value": {"arrayValue": {"values": [
        {"boolValue": True}, {"doubleValue": 1.5}, {"kvlistValue": {"values": [
            {"key": "x", "value": {"stringValue": "y"}},
        ]}},
    ]}}}]
    decoded, = decode_tempo_trace(body, expected_trace_id="d6e9329d67b6146a")
    assert decoded.trace_id == "0" * 16 + "d6e9329d67b6146a"
    assert decoded.attributes["span"]["values"] == [True, 1.5, {"x": "y"}]


@pytest.mark.asyncio
async def test_fetch_empty_search_is_no_data_and_does_not_fetch_traces():
    seen = []
    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(200, json={"traces": []})
    snapshot = await fetch_tempo_window(client(handler), START, END)
    assert snapshot.status == "no_data" and snapshot.load_spans() == []
    assert seen == ["/api/search"]


@pytest.mark.asyncio
async def test_fetch_full_trace_without_parent_pruning_and_snapshot_mutations_are_isolated():
    seen = []
    def handler(request):
        seen.append(request)
        if request.url.path == "/api/search":
            return httpx.Response(200, json={"traces": [{"traceID": TRACE}]})
        return httpx.Response(200, json=payload())
    snapshot = await fetch_tempo_window(client(handler), START, END)
    assert snapshot.status == "spans_available" and snapshot.trace_ids == (TRACE,)
    assert not seen[1].url.query
    snapshot.load_spans()[0].service = "mutated"
    assert snapshot.load_spans()[0].service == "orders"


@pytest.mark.asyncio
async def test_search_cap_prevents_analysis_before_any_trace_fetch():
    seen = []
    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(200, json={"traces": [{"traceID": TRACE}]})
    with pytest.raises(TempoDataError, match="limit reached"):
        await fetch_tempo_window(client(handler), START, END, limit=1)
    assert seen == ["/api/search"]


@pytest.mark.asyncio
async def test_missing_trace_fails_the_entire_window_and_cancels_other_fetches():
    active = 0
    async def handler(request):
        nonlocal active
        if request.url.path == "/api/search":
            return httpx.Response(200, json={"traces": [{"traceID": TRACE}, {"traceID": "a" * 32}]})
        if request.url.path.endswith(TRACE):
            await asyncio.sleep(0.01)
            return httpx.Response(404)
        active += 1
        try:
            await asyncio.sleep(30)
        finally:
            active -= 1
    with pytest.raises(TempoDataError, match="incomplete"):
        await fetch_tempo_window(client(handler), START, END)
    assert active == 0


@pytest.mark.asyncio
async def test_window_total_deadline_cleans_up_inflight_requests(monkeypatch):
    monkeypatch.setattr(adapter, "MAX_WINDOW_S", 0.04)
    active = 0
    async def handler(request):
        nonlocal active
        if request.url.path == "/api/search":
            return httpx.Response(200, json={"traces": [{"traceID": TRACE}]})
        active += 1
        try:
            await asyncio.sleep(30)
        finally:
            active -= 1
    with pytest.raises(TempoQueryError, match="total deadline"):
        await fetch_tempo_window(client(handler), START, END)
    assert active == 0


@pytest.mark.asyncio
async def test_trace_fetch_concurrency_is_bounded():
    identifiers = [f"{n:032x}" for n in range(1, 7)]
    active = peak = 0
    async def handler(request):
        nonlocal active, peak
        if request.url.path == "/api/search":
            return httpx.Response(200, json={"traces": [{"traceID": value} for value in identifiers]})
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.005)
            body = payload()
            row(body)["traceId"] = request.url.path.rsplit("/", 1)[1]
            return httpx.Response(200, json=body)
        finally:
            active -= 1
    snapshot = await fetch_tempo_window(client(handler), START, END, concurrency=2)
    assert len(snapshot.trace_ids) == 6 and peak == 2 and active == 0


@pytest.mark.asyncio
async def test_parent_cycles_are_rejected_before_a_snapshot_can_reach_analysis():
    body = payload()
    first = row(body)
    first["parentSpanId"] = "0000000000000002"
    second = deepcopy(first)
    second["spanId"] = "0000000000000002"
    second["parentSpanId"] = SPAN
    body["resourceSpans"][0]["scopeSpans"][0]["spans"].append(second)
    def handler(request):
        if request.url.path == "/api/search":
            return httpx.Response(200, json={"traces": [{"traceID": TRACE}]})
        return httpx.Response(200, json=body)
    with pytest.raises(ValueError):
        await fetch_tempo_window(client(handler), START, END)
