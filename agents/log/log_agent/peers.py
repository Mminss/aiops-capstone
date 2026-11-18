"""Log 가 부르는 다른 에이전트 도구: metric.get_series (에러가 지표에 보이는지) · trace.check_trace_ids.

둘 다 없거나 응답이 없으면 None — Log 는 "확인 불가"로 보고 원래 하던 대로 진행한다.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Protocol

from aiops_common.envelope import to_iso
from aiops_common.mcp_client import call_tool

# 로그 한 줄에서 trace_id 꺼내기: trace_id=…, traceId: "…", W3C traceparent 00-<32hex>-…
_TRACE_ID = re.compile(r"""(?:trace[_-]?id|traceId)["']?\s*[=:]\s*["']?([\w-]{6,64})""", re.IGNORECASE)
_TRACEPARENT = re.compile(r"\b00-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}\b")
MAX_TRACE_IDS = 20  # trace.check_trace_ids 한 번에 최대


def trace_id_of(line: str) -> str | None:
    m = _TRACE_ID.search(line) or _TRACEPARENT.search(line)
    return m.group(1) if m else None


class MetricProbe(Protocol):
    async def error_rate(self, service: str, start: datetime, end: datetime) -> float | None:
        """[start, end) 평균 에러율 (0~1). 모르면 None."""


class TraceChecker(Protocol):
    async def check(self, service: str, trace_ids: list[str], incident_id: str | None = None) -> list[dict] | None:
        """trace.check_trace_ids 의 context.results. 모르면 None."""


class McpMetricProbe:
    def __init__(self, url: str, timeout_s: float = 5):
        self.url, self.timeout_s = url, timeout_s

    async def error_rate(self, service, start, end):
        res = await call_tool(self.url, "get_series", {
            "service": service, "metrics": ["error_rate"], "from": to_iso(start), "to": to_iso(end), "step_s": 60,
        }, self.timeout_s)
        values = [v for v in ((res or {}).get("context") or {}).get("error_rate") or [] if isinstance(v, (int, float))]
        return sum(values) / len(values) if values else None


class McpTraceChecker:
    def __init__(self, url: str, timeout_s: float = 5):
        self.url, self.timeout_s = url, timeout_s

    async def check(self, service, trace_ids, incident_id=None):
        args: dict[str, Any] = {"service": service, "trace_ids": trace_ids[:MAX_TRACE_IDS]}
        if incident_id:
            args["incident_id"] = incident_id
        res = await call_tool(self.url, "check_trace_ids", args, self.timeout_s)
        if res is None:
            return None
        return ((res.get("context") or {}).get("results")) or []


def summarize_traces(results: list[dict]) -> dict[str, Any]:
    """check_trace_ids 결과를 증거 data 에 붙일 요약으로.

    log_only = Trace 에는 있는데 그 서비스 span 이 ERROR 가 아닌 것 = 로그에만 에러가 남은 요청.
    """
    found = [r for r in results if r.get("found")]
    edges = {e["evidence_id"]: e for r in found for e in r.get("anomalous_edges") or [] if e.get("evidence_id")}
    log_only = [r["trace_id"] for r in found if r.get("span_status") != "ERROR"]
    return {
        "checked": len(results),
        "found": len(found),
        "span_error": sum(1 for r in found if r.get("span_status") == "ERROR"),
        "log_only_trace_ids": log_only,
        "anomalous_edge_evidence_ids": sorted(edges),
        "representative_trace_id": (log_only or [r["trace_id"] for r in found] or [None])[0],
    }
