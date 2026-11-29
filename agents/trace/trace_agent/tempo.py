"""Read-only Tempo TraceQL search and complete-Trace lookup client.

HTTP API: https://grafana.com/docs/tempo/latest/api_docs/
Search spans are representatives, not the complete Trace. Fetch each Trace
separately before reconstructing paths or computing latency statistics.
"""

import asyncio
import json
import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import httpx

MAX_TOTAL_S = 10.0
MAX_LIMIT = 1000
TRACE_ID = re.compile(r"[0-9a-fA-F]{1,32}\Z")
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class TempoQueryError(RuntimeError):
    def __init__(self, message, *, attempts=0, status_code=None):
        self.attempts = attempts
        self.status_code = status_code
        super().__init__(message)


@dataclass(frozen=True)
class TempoSearchResult:
    trace_ids: tuple[str, ...]
    limit_reached: bool
    metadata: dict[str, Any]


def traceql_for_service(service: str) -> str:
    if not isinstance(service, str) or not service.strip() or len(service) > 255:
        raise ValueError("service must be a nonempty name up to 255 characters")
    return "{ resource.service.name = " + json.dumps(service, ensure_ascii=False) + " }"


def _time(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Timezone-aware query timestamps are required")
    value = value.astimezone(timezone.utc)
    if value < EPOCH:
        raise ValueError("Query timestamps must not precede the Unix epoch")
    return value


def _window(start, end):
    start, end = _time(start), _time(end)
    if start >= end:
        raise ValueError("Query end must follow start")

    def micros(value):
        delta = value - EPOCH
        return ((delta.days * 86400 + delta.seconds) * 1000000 + delta.microseconds)

    # Broaden the search to seconds; analysis must use the original [start,end).
    return {"start": micros(start) // 1000000, "end": (micros(end) + 999999) // 1000000}


def _id(value):
    if (not isinstance(value, str) or TRACE_ID.fullmatch(value) is None
            or not int(value, 16)):
        raise ValueError("Trace ID must be a nonzero hexadecimal value up to 128 bits")
    # Tempo search can omit leading zeroes; OTLP Span IDs retain all16 bytes.
    return value.lower().zfill(32)


class TempoQueryClient:
    def __init__(self, base_url, *, timeout_s=5.0, tenant_id=None, transport=None):
        if not isinstance(base_url, str) or not base_url:
            raise ValueError("The confirmed Tempo HTTP base URL is required")
        try:
            url = httpx.URL(base_url)
        except (httpx.InvalidURL, ValueError) as exc:
            raise ValueError("Invalid Tempo HTTP base URL") from exc
        if (url.scheme not in {"http", "https"} or not url.host
                or url.username or url.password or url.query or url.fragment):
            raise ValueError("Use an HTTP base URL without credentials, query or fragment")
        if (isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float))
                or not math.isfinite(timeout_s) or timeout_s <= 0):
            raise ValueError("timeout_s must be positive and finite")
        if tenant_id is not None and (
            not isinstance(tenant_id, str) or not tenant_id.strip() or not tenant_id.isascii()
            or any(ord(char) < 32 or ord(char) == 127 for char in tenant_id)
        ):
            raise ValueError("Invalid Tempo tenant ID")
        self.base_url = str(url).rstrip("/") + "/"
        self.timeout_s = min(float(timeout_s), MAX_TOTAL_S)
        self.headers = {"Accept": "application/json"}
        if tenant_id is not None:
            self.headers["X-Scope-OrgID"] = tenant_id
        self.transport = transport
        self._http = None

    async def __aenter__(self):
        # A live collector owns one connection pool, instead of rebuilding TLS
        # configuration and TCP connections for every Trace.
        if self._http is None:
            self._http = self._new_http()
        return self

    async def __aexit__(self, *exc):
        await self.aclose()

    def _new_http(self):
        return httpx.AsyncClient(
            base_url=self.base_url, headers=self.headers, timeout=self.timeout_s,
            transport=self.transport, follow_redirects=False, trust_env=False,
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=8),
        )

    async def aclose(self):
        if self._http is not None:
            http, self._http = self._http, None
            await http.aclose()

    async def _get(self, endpoint, params=None, *, missing_ok=False):
        if self._http is None:
            # Preserve standalone/offline calls without leaking a client.
            async with self._new_http() as http:
                return await self._request(http, endpoint, params, missing_ok=missing_ok)
        return await self._request(self._http, endpoint, params, missing_ok=missing_ok)

    async def _request(self, http, endpoint, params=None, *, missing_ok=False):
        attempts = 0
        try:
            async with asyncio.timeout(MAX_TOTAL_S):
                for attempts in (1, 2):
                    try:
                        async with asyncio.timeout(self.timeout_s):
                            response = await http.get(endpoint, params=params)
                    except (httpx.TransportError, TimeoutError) as exc:
                        if attempts == 2:
                            raise TempoQueryError(
                                "Tempo query unavailable after retry", attempts=attempts,
                            ) from exc
                        continue
                    status = response.status_code
                    if status == 404 and missing_ok:
                        return None
                    if (status == 429 or 500 <= status <= 599) and attempts == 1:
                        continue
                    if status != 200:
                        raise TempoQueryError(
                            f"Tempo query failed: HTTP {status}",
                            attempts=attempts, status_code=status,
                        )
                    try:
                        payload = response.json()
                    except (ValueError, UnicodeError) as exc:
                        raise TempoQueryError("Tempo returned invalid JSON", attempts=attempts) from exc
                    if not isinstance(payload, dict):
                        raise TempoQueryError("Tempo returned a non-object JSON response", attempts=attempts)
                    return payload
        except TimeoutError as exc:
            raise TempoQueryError(
                "Tempo query exceeded total retry deadline", attempts=attempts,
            ) from exc

    async def search(self, query, start, end, *, limit=20):
        if not isinstance(query, str) or not query.strip() or len(query) > 4096:
            raise ValueError("A nonempty TraceQL query up to 4096 characters is required")
        if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
            raise ValueError(f"limit must be an integer from 1 to {MAX_LIMIT}")
        params = {"q": query, **_window(start, end), "limit": limit}
        raw = await self._get("api/search", params)
        # Protobuf JSON can omit the repeated traces field when there are no hits.
        if "traces" not in raw and "metrics" not in raw:
            raise TempoQueryError("Tempo search response has no recognized search fields")
        rows = raw.get("traces", [])
        if not isinstance(rows, list) or not isinstance(raw.get("metrics", {}), dict):
            raise TempoQueryError("Invalid Tempo search response shape")
        if raw.get("partial") is True or raw.get("status") == "PARTIAL":
            raise TempoQueryError("Tempo search returned partial results")
        ids = []
        for row in rows:
            try:
                value = _id(row["traceID"])
            except (KeyError, TypeError, ValueError) as exc:
                raise TempoQueryError("Invalid Trace ID in Tempo search response") from exc
            if value not in ids:
                ids.append(value)
        return TempoSearchResult(tuple(ids), len(rows) >= limit, raw)

    async def get_trace(self, trace_id):
        trace_id = _id(trace_id)
        # Avoid time pruning so path reconstruction can see all stored parents.
        raw = await self._get(f"api/traces/{trace_id}", missing_ok=True)
        if raw is None:
            return None
        if not any(isinstance(raw.get(key), list) for key in ("batches", "resourceSpans")):
            raise TempoQueryError("Tempo response does not contain a Trace payload")
        return raw
