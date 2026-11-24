import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

import trace_agent.tempo as tempo
from trace_agent.tempo import TempoQueryClient, TempoQueryError, traceql_for_service

START = "2026-11-20T00:00:00.500Z"
END = "2026-11-20T00:01:00.500Z"
TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"


def client(handler, **kwargs):
    return TempoQueryClient(
        "http://tempo.invalid/proxy/", transport=httpx.MockTransport(handler), **kwargs,
    )


@pytest.mark.asyncio
async def test_search_encodes_query_preserves_proxy_path_and_broadens_millisecond_window():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"traces": [{"traceID": TRACE}], "metrics": {}})

    query = traceql_for_service('order"service&?')
    result = await client(handler, tenant_id="aiops").search(query, START, END, limit=5)
    assert result.trace_ids == (TRACE,) and result.limit_reached is False
    request, = seen
    assert request.method == "GET" and request.url.path == "/proxy/api/search"
    assert dict(request.url.params) == {"q": query, "start": "1795132800", "end": "1795132861", "limit": "5"}
    assert request.headers["accept"] == "application/json"
    assert request.headers["X-Scope-OrgID"] == "aiops"
    assert json.loads(query.split(" = ", 1)[1][:-2]) == 'order"service&?'


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{"traces": []}, {"metrics": {}}])
async def test_empty_search_has_no_trace_ids(payload):
    result = await client(lambda _: httpx.Response(200, json=payload)).search("{}", START, END)
    assert result.trace_ids == () and result.limit_reached is False


@pytest.mark.asyncio
async def test_search_marks_limit_before_deduplication_and_normalizes_ids():
    result = await client(lambda _: httpx.Response(200, json={
        "traces": [{"traceID": TRACE}, {"traceID": TRACE.upper()}],
    })).search("{}", START, END, limit=2)
    assert result.trace_ids == (TRACE,) and result.limit_reached is True


@pytest.mark.asyncio
async def test_server_error_retry_uses_identical_request():
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(503) if len(seen) == 1 else httpx.Response(200, json={"traces": []})

    assert (await client(handler).search("{}", START, END)).trace_ids == ()
    assert len(seen) == 2 and seen[0] == seen[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 403, 404, 302])
async def test_permanent_search_http_errors_are_not_empty_results_or_retried(status):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(status)

    with pytest.raises(TempoQueryError) as failure:
        await client(handler).search("{}", START, END)
    assert failure.value.status_code == status and len(seen) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{}, {"traces": None}, {"traces": [None]},
                                    {"traces": [{"traceID": "not-a-trace"}]}, {"metrics": []}, []])
async def test_bad_search_response_is_unavailable_instead_of_empty(payload):
    with pytest.raises(TempoQueryError):
        await client(lambda _: httpx.Response(200, json=payload)).search("{}", START, END)


@pytest.mark.asyncio
async def test_html_success_is_reported_as_invalid_json_without_retry():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, text="<html>gateway</html>")

    with pytest.raises(TempoQueryError, match="invalid JSON"):
        await client(handler).search("{}", START, END)
    assert len(seen) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("root", ["resourceSpans", "batches"])
async def test_trace_fetch_returns_full_payload_without_search_time_pruning(root):
    seen = []
    payload = {root: [{"resource": {}, "scopeSpans": []}]}

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=payload)

    assert await client(handler).get_trace(TRACE.upper()) == payload
    request, = seen
    assert request.url.path == f"/proxy/api/traces/{TRACE}" and not request.url.query


@pytest.mark.asyncio
async def test_trace_not_found_is_distinct_from_unavailable():
    assert await client(lambda _: httpx.Response(404)).get_trace(TRACE) is None
    with pytest.raises(TempoQueryError):
        await client(lambda _: httpx.Response(503)).get_trace(TRACE)


@pytest.mark.asyncio
async def test_total_budget_includes_retry_even_if_first_attempt_fails_early(monkeypatch):
    monkeypatch.setattr(tempo, "MAX_TOTAL_S", 0.08)
    seen = []

    async def handler(request):
        seen.append(request)
        if len(seen) == 1:
            await asyncio.sleep(0.02)
            raise httpx.ConnectError("temporary", request=request)
        await asyncio.sleep(30)

    async with asyncio.timeout(0.5):
        with pytest.raises(TempoQueryError, match="total retry deadline") as failure:
            await client(handler, timeout_s=30).search("{}", START, END)
    assert len(seen) == 2 and failure.value.attempts == 2


@pytest.mark.asyncio
async def test_caller_cancellation_propagates_without_retry():
    entered = asyncio.Event()
    calls = []

    async def handler(request):
        calls.append(request)
        entered.set()
        await asyncio.sleep(30)

    task = asyncio.create_task(client(handler).search("{}", START, END))
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(calls) == 1


@pytest.mark.parametrize("kwargs", [{"base_url": ""}, {"base_url": "file:///tmp/tempo"},
                                    {"base_url": "http://u:p@example.invalid"},
                                    {"base_url": "http://example.invalid?q=token"},
                                    {"timeout_s": True}, {"timeout_s": 0},
                                    {"timeout_s": float("inf")}, {"tenant_id": "bad\nheader"},
                                    {"tenant_id": "테넌트"}])
def test_invalid_client_settings_are_rejected(kwargs):
    options = {"base_url": "http://tempo.invalid", **kwargs}
    with pytest.raises(ValueError):
        TempoQueryClient(**options)


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [{"query": ""}, {"limit": True}, {"limit": 0},
                                     {"limit": 1001}, {"start": "2026-11-20T00:00:00"},
                                     {"end": START}])
async def test_invalid_search_settings_fail_before_network(changes):
    def forbidden(_):
        raise AssertionError("Invalid input must not make HTTP calls")

    args = {"query": "{}", "start": START, "end": END, **changes}
    with pytest.raises(ValueError):
        await client(forbidden).search(**args)


@pytest.mark.asyncio
async def test_timezone_offsets_map_to_same_query_seconds():
    seen = []
    handler = lambda request: seen.append(request.url.params) or httpx.Response(200, json={"traces": []})
    await client(handler).search("{}", START, END)
    offset = timezone(timedelta(hours=9))
    await client(handler).search("{}", datetime.fromisoformat(START).astimezone(offset),
                                 datetime.fromisoformat(END).astimezone(offset))
    assert seen[0] == seen[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["cc36f685e6dd75141e1ace9257fe69", "f", "1234567890abcdef"])
async def test_tempo_unpadded_search_ids_are_canonicalized_for_full_trace_fetch(raw):
    seen = []
    canonical = raw.zfill(32)
    def handler(request):
        seen.append(request.url.path)
        if request.url.path.endswith("/api/search"):
            return httpx.Response(200, json={"traces": [{"traceID": raw}, {"traceID": canonical}]})
        return httpx.Response(200, json={"resourceSpans": []})
    connection = client(handler)
    found = await connection.search("{}", START, END, limit=3)
    assert found.trace_ids == (canonical,)
    await connection.get_trace(raw)
    assert seen[-1] == "/proxy/api/traces/" + canonical


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["", "0", "0" * 32, "a" * 33, "../trace", "xyz"])
async def test_invalid_or_zero_trace_ids_never_make_http_calls(raw):
    def forbidden(_):
        raise AssertionError("Invalid ID must fail before any network request")
    with pytest.raises(ValueError):
        await client(forbidden).get_trace(raw)
