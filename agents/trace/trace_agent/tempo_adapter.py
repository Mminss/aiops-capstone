"""Normalize Tempo v1 OTLP JSON and fetch one bounded analysis snapshot."""

import asyncio
import base64
import binascii
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .span import CommonSpan
from .tempo import EPOCH, MAX_LIMIT, TempoQueryClient, TempoQueryError, _time
from .topology import TraceTopology, build_topology

MAX_WINDOW_S = 10.0


class TempoDataError(TempoQueryError):
    pass


def _object(value, where):
    if not isinstance(value, dict):
        raise TempoDataError(f"{where}: expected an object")
    return value


def _array(value, where):
    if not isinstance(value, list):
        raise TempoDataError(f"{where}: expected an array")
    return value


def _integer(value, where):
    if type(value) is int:
        return value
    if isinstance(value, str) and re.fullmatch(r"-?\d+", value):
        return int(value)
    raise TempoDataError(f"{where}: expected an integer")


def _identifier(value, size, where, *, parent=False):
    if parent and (value is None or value == ""):
        return None
    if not isinstance(value, str):
        raise TempoDataError(f"{where}: expected a hex or base64 identifier")
    if re.fullmatch(r"[0-9a-fA-F]{%d}" % (size * 2), value):
        raw = bytes.fromhex(value)
    elif size == 16 and re.fullmatch(r"[0-9a-fA-F]{16}", value):
        raw = bytes.fromhex(value).rjust(16, b"\0")
    else:
        try:
            raw = base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise TempoDataError(f"{where}: invalid identifier") from exc
    if len(raw) != size:
        raise TempoDataError(f"{where}: invalid identifier length")
    if not any(raw):
        if parent:
            return None
        raise TempoDataError(f"{where}: zero identifier is invalid")
    return raw.hex()


def _value(value, where):
    value = _object(value, where)
    if not value:
        return None
    if len(value) != 1:
        raise TempoDataError(f"{where}: expected one OTLP value type")
    key, data = next(iter(value.items()))
    if key in {"stringValue", "bytesValue"} and isinstance(data, str):
        return data
    if key == "boolValue" and type(data) is bool:
        return data
    if key == "intValue":
        return _integer(data, where)
    if key == "doubleValue" and type(data) in {int, float} and math.isfinite(data):
        return float(data)
    if key == "arrayValue":
        return [_value(item, where) for item in _array(_object(data, where).get("values", []), where)]
    if key == "kvlistValue":
        return _attributes(_object(data, where).get("values", []), where)
    raise TempoDataError(f"{where}: invalid OTLP value")


def _attributes(rows, where):
    result = {}
    for row in _array(rows, where):
        row = _object(row, where)
        key = row.get("key")
        if not isinstance(key, str) or not key:
            raise TempoDataError(f"{where}: attribute key is required")
        value = _value(row.get("value", {}), where + "." + key)
        if key in result and result[key] != value:
            raise TempoDataError(f"{where}: conflicting attribute {key}")
        result[key] = value
    return result


def _status(value):
    value = _object(value if value is not None else {}, "span.status")
    code = value.get("code", 0)
    if type(code) is int and code in (0, 1, 2):
        return ("UNSET", "OK", "ERROR")[code]
    if isinstance(code, str):
        name = code.removeprefix("STATUS_CODE_")
        if name in {"UNSET", "OK", "ERROR"}:
            return name
    raise TempoDataError("span.status.code: unknown status")


def decode_tempo_trace(payload, *, expected_trace_id=None) -> list[CommonSpan]:
    """Decode resourceSpans/batches and preserve full parent references.

    Timestamps are floored to Python microseconds; durations use the original
    integer nanoseconds. Resource and Span attributes retain separate scopes.
    """
    payload = _object(payload, "trace")
    if payload.get("partial") is True or payload.get("status") == "PARTIAL":
        raise TempoDataError("A partial Trace cannot be used for analysis")
    present = [key for key in ("resourceSpans", "batches") if key in payload]
    if len(present) != 1:
        raise TempoDataError("Expected one resourceSpans or batches array")
    expected = None if expected_trace_id is None else _identifier(expected_trace_id, 16, "expected_trace_id")
    spans = {}
    for batch in _array(payload[present[0]], present[0]):
        batch = _object(batch, "resourceSpans[]")
        resource = _attributes(_object(batch.get("resource", {}), "resource").get("attributes", []), "resource.attributes")
        service = resource.get("service.name")
        if not isinstance(service, str) or not service.strip():
            raise TempoDataError("resource.service.name is required")
        scope_keys = [key for key in ("scopeSpans", "instrumentationLibrarySpans") if key in batch]
        if len(scope_keys) != 1:
            raise TempoDataError("Expected one scopeSpans or instrumentationLibrarySpans array")
        for scope in _array(batch[scope_keys[0]], "scopeSpans"):
            scope = _object(scope, "scopeSpans[]")
            for row in _array(scope.get("spans", []), "spans"):
                row = _object(row, "span")
                trace_id = _identifier(row.get("traceId"), 16, "span.traceId")
                if expected is not None and trace_id != expected:
                    raise TempoDataError("Trace response contains an unexpected trace_id")
                start = _integer(row.get("startTimeUnixNano"), "span.startTimeUnixNano")
                end = _integer(row.get("endTimeUnixNano"), "span.endTimeUnixNano")
                if start < 0 or end < start:
                    raise TempoDataError("Span timestamps must be nonnegative and ordered")
                try:
                    span = CommonSpan(
                        trace_id=trace_id, span_id=_identifier(row.get("spanId"), 8, "span.spanId"),
                        parent_span_id=_identifier(row.get("parentSpanId"), 8, "span.parentSpanId", parent=True),
                        service=service, operation=row.get("name"),
                        start_ts=EPOCH + timedelta(microseconds=start // 1000),
                        duration_ms=(end - start) / 1000000.0, status=_status(row.get("status")),
                        attributes={"resource": resource,
                                    "span": _attributes(row.get("attributes", []), "span.attributes")},
                    )
                except (ValueError, TypeError, OverflowError) as exc:
                    raise TempoDataError(f"Invalid CommonSpan: {exc}") from exc
                key = (span.trace_id, span.span_id)
                if key in spans and spans[key] != span:
                    raise TempoDataError("Conflicting duplicate Span ID")
                spans[key] = span
    if not spans:
        raise TempoDataError("Trace response contains no spans")
    if len({trace_id for trace_id, _ in spans}) != 1:
        raise TempoDataError("Trace response contains multiple Trace IDs")
    return sorted(spans.values(), key=lambda span: (span.start_ts, span.span_id))


def analysis_window(start, end):
    start, end = _time(start), _time(end)
    if start >= end or start.microsecond % 1000 or end.microsecond % 1000:
        raise ValueError("Analysis window must be increasing and use millisecond boundaries")
    return start, end


@dataclass(frozen=True)
class TempoSpanSnapshot:
    from_ts: datetime
    to_ts: datetime
    query: str
    trace_ids: tuple[str, ...]
    _spans: tuple[CommonSpan, ...] = field(repr=False)
    topology: TraceTopology | None = field(default=None, repr=False)

    @property
    def status(self):
        return "spans_available" if self._spans else "no_data"

    def load_spans(self):
        return [span.model_copy(deep=True) for span in self._spans]


async def fetch_tempo_window(
    client: TempoQueryClient, start, end, *, query="{}", limit=200, concurrency=4,
) -> TempoSpanSnapshot:
    start, end = analysis_window(start, end)
    if type(concurrency) is not int or not 1 <= concurrency <= 8:
        raise ValueError("concurrency must be an integer from 1 to 8")
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise ValueError("Invalid search limit")
    tasks = []
    try:
        async with asyncio.timeout(MAX_WINDOW_S):
            search = await client.search(query, start, end, limit=limit)
            if search.limit_reached:
                raise TempoDataError("Search limit reached; narrow the window before analysis")
            identifiers = {}
            for trace_id in search.trace_ids:
                identifiers.setdefault(_identifier(trace_id, 16, "search.trace_id"), trace_id)
            semaphore = asyncio.Semaphore(concurrency)

            async def fetch(trace_id):
                async with semaphore:
                    raw = await client.get_trace(trace_id)
                    if raw is None:
                        raise TempoDataError("A searched Trace is unavailable; window is incomplete")
                    return await asyncio.to_thread(decode_tempo_trace, raw, expected_trace_id=trace_id)

            tasks = [asyncio.create_task(fetch(trace_id)) for trace_id in identifiers.values()]
            values = await asyncio.gather(*tasks)
            spans = [span for trace in values for span in trace]
            topology = await asyncio.to_thread(build_topology, spans)
            return TempoSpanSnapshot(start, end, query, tuple(identifiers), tuple(spans), topology)
    except TimeoutError as exc:
        raise TempoQueryError("Tempo window collection exceeded its total deadline") from exc
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
