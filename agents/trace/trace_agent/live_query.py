"""갱신되는 SQLite와 실제 Tempo를 사용하는 세 MCP 조회 도구의 구현."""

import asyncio
from datetime import timedelta
from uuid import uuid4

from aiops_common.envelope import make_card, now_utc, to_iso

from .lookup import TraceIdLookup, validate_lookup_args
from .store import _check_incident_id
from .summary import summarize_incident, validate_summary_args
from .tempo import TempoQueryError, _id
from .tempo_adapter import analysis_window, decode_tempo_trace


class LiveQueryService:
    def __init__(self, store, client, emit):
        self.store, self.client, self.emit = store, client, emit

    def _response(self, tool, service, msg_id, incident_id, context, evidence=()):
        result = make_card(
            msg_id="tr-res-" + uuid4().hex, reply_to=msg_id,
            type="none", source="trace", service=service,
            incident_id=incident_id, observed_at=now_utc(),
            context={"data_mode": "tempo_live", **context}, evidence=list(evidence),
        )
        self.emit("mcp_response_sent", tool=tool, service=service,
                  msg_id=result["msg_id"], reply_to=msg_id, incident_id=incident_id,
                  status=context.get("status"), evidence_count=len(result["evidence"]),
                  evidence_ids=[item["id"] for item in result["evidence"]])
        return result

    def get_evidence(self, service, from_ts, to_ts, *, incident_id=None, top_n=5, msg_id=None):
        start, end = analysis_window(from_ts, to_ts)
        self.emit("mcp_request_received", tool="get_evidence", service=service,
                  msg_id=msg_id, incident_id=incident_id,
                  window_from=to_iso(start), window_to=to_iso(end))
        items = self.store.get_evidence(service, start, end, incident_id=incident_id, top_n=top_n)
        coverage = self.store.coverage(start, end, service=service)
        status = "evidence_available" if items else "no_evidence" if coverage["complete"] else "unavailable"
        return self._response("get_evidence", service, msg_id, incident_id,
                              {"status": status, "window_filter": "overlap", "coverage": coverage}, items)

    def get_incident_summary(self, incident_id, service, from_ts, to_ts, *, msg_id=None):
        start, end = validate_summary_args(incident_id, service, from_ts, to_ts)
        self.emit("mcp_request_received", tool="get_incident_summary", service=service,
                  msg_id=msg_id, incident_id=incident_id,
                  window_from=to_iso(start), window_to=to_iso(end))
        records = self.store.get_summary_records(service, start, end, incident_id)
        spans = self.store.spans_for_window(service, start, end)
        coverage = self.store.coverage(start, end, service=service)
        status, data = summarize_incident(spans, records, incident_id, service, from_ts, to_ts)
        if not coverage["complete"]:
            status = "partial" if spans or records else "unavailable"
        return self._response("get_incident_summary", service, msg_id, incident_id, {
            "status": status, "scope": "retained_live_service_window", "coverage": coverage,
            "span_filter": "requested_service_start", "path_scope": "full_observed_trace", "data": data,
        })

    async def check_trace_ids(self, trace_ids, service, *, msg_id=None, incident_id=None):
        validate_lookup_args(trace_ids, service)
        if incident_id is not None:
            _check_incident_id(incident_id)
        self.emit("mcp_request_received", tool="check_trace_ids", service=service,
                  msg_id=msg_id, incident_id=incident_id)
        canonical = [_id(value) for value in trace_ids]
        cached = await asyncio.to_thread(self.store.spans_for_ids, canonical)
        present = {span.trace_id for span in cached}
        missing = sorted(set(canonical) - present)
        semaphore = asyncio.Semaphore(2)
        outcomes = {}

        async def fetch(trace_id):
            try:
                async with semaphore:
                    raw = await self.client.get_trace(trace_id)
                if raw is None:
                    outcomes[trace_id] = ("not_found", [])
                else:
                    spans = await asyncio.to_thread(decode_tempo_trace, raw, expected_trace_id=trace_id)
                    outcomes[trace_id] = ("available", spans)
            except (TempoQueryError, ValueError):
                outcomes[trace_id] = ("unavailable", [])

        # Log의 기본 5초 호출 제한 안에 부분 결과도 반환한다.
        try:
            async with asyncio.timeout(4.0):
                await asyncio.gather(*(fetch(value) for value in missing))
        except TimeoutError:
            pass
        spans = cached + [span for _, points in outcomes.values() for span in points]
        evidence = []
        if spans:
            start = min(s.start_ts for s in spans).replace(microsecond=0)
            end = max(s.start_ts for s in spans).replace(microsecond=0) + timedelta(seconds=1)
            evidence = await asyncio.to_thread(self.store.get_evidence, service, start, end,
                                               incident_id=incident_id, top_n=100)
        lookup = await asyncio.to_thread(TraceIdLookup, spans, evidence)
        rows = await asyncio.to_thread(lookup.check_trace_ids, canonical, service)
        unavailable = False
        for original, value, row in zip(trace_ids, canonical, rows):
            row["trace_id"] = original
            row["lookup_status"] = "available" if value in present else outcomes.get(value, ("unavailable", []))[0]
            unavailable |= row["lookup_status"] == "unavailable"
        return self._response("check_trace_ids", service, msg_id, incident_id, {
            "status": "partial" if unavailable else "trace_lookup", "results": rows,
            "span_status_scope": "requested_service", "anomaly_scope": "stored_ev12_windows",
        })
