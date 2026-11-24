"""Read-only service/window summaries with explicit incident association."""

from datetime import datetime, timezone
from math import isfinite
import re

from aiops_common.envelope import to_iso

from .topology import build_topology


MAX_ITEMS = 50
MAX_TRACE_IDS = 20


def _time(value):
    if not isinstance(value, str):
        raise ValueError("Summary times must be ISO strings")
    result = datetime.fromisoformat(value)
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError("Summary times require timezone-aware millisecond boundaries")
    result = result.astimezone(timezone.utc)
    if result.microsecond % 1000:
        raise ValueError("Summary times require timezone-aware millisecond boundaries")
    return result


def validate_summary_args(incident_id, service, from_ts, to_ts):
    if not isinstance(incident_id, str) or re.fullmatch(r"INC-\d{8}-\d{3}", incident_id) is None:
        raise ValueError("incident_id must match INC-YYYYMMDD-NNN")
    if not isinstance(service, str) or not service or any(c.isspace() for c in service):
        raise ValueError("A nonempty service without whitespace is required")
    start, end = _time(from_ts), _time(to_ts)
    if start >= end:
        raise ValueError("Summary window must be increasing")
    return start, end


def _number(value):
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not isfinite(value) or value < 0):
        raise ValueError("Evidence numbers must be finite and nonnegative")
    return value


def _evidence_summary(record, service):
    item = record["evidence"]
    data = item["data"]
    if item["ev_code"] != "EV-12" or service not in {data["caller"], data["callee"]}:
        raise ValueError("Expected service-scoped EV-12 records")
    baseline = _number(data["baseline"]["p95_ms"])
    if baseline == 0:
        raise ValueError("Evidence baseline must be positive")
    start, end = _time(data["window"]["from"]), _time(data["window"]["to"])
    if start >= end:
        raise ValueError("Evidence window must be increasing")
    for value in (record["msg_id"], item["id"], data["callee"], data["representative_trace_id"]):
        if not isinstance(value, str) or not value or any(c.isspace() for c in value):
            raise ValueError("Evidence references must be nonempty strings")
    sample, errors = data["sample_count"], data["error_span_count"]
    if type(sample) is not int or type(errors) is not int or not 0 <= errors <= sample:
        raise ValueError("Evidence counts are invalid")
    return {
        "evidence_id": item["id"], "ev_code": "EV-12", "msg_id": record["msg_id"],
        "bound_incident_id": record["bound_incident_id"],
        "caller": data["caller"], "callee": data["callee"],
        "p95_ms": _number(data["p95_ms"]), "baseline_p95_ms": baseline,
        "sample_count": sample, "error_span_count": errors,
        "window": {"from": to_iso(start), "to": to_iso(end)},
        "representative_trace_id": data["representative_trace_id"],
        "metric_context_available": isinstance(data.get("metric_context"), dict),
    }


def summarize_incident(spans, records, incident_id, service, from_ts, to_ts):
    start, end = validate_summary_args(incident_id, service, from_ts, to_ts)
    confirmed, unbound = [], []
    for record in records:
        bound = record["bound_incident_id"]
        if bound is not None and bound != incident_id:
            continue
        item = _evidence_summary(record, service)
        if _time(item["window"]["from"]) < end and _time(item["window"]["to"]) > start:
            (unbound if bound is None else confirmed).append(item)
    for items in (confirmed, unbound):
        items.sort(key=lambda item: (item["window"]["from"], item["evidence_id"]))

    dependencies, path_groups = {}, {}
    selected_ids = set()
    span_status = "unavailable" if spans is None else "available"
    if spans is not None:
        selected_ids = {span.trace_id for span in spans
                        if span.service == service and start <= span.start_ts < end}
        try:
            topology = build_topology([span for span in spans if span.trace_id in selected_ids])
        except ValueError:
            span_status = "invalid"
        else:
            paths = [path for path in topology.paths if service in path.services]
            transitions = {(path.trace_id, parent, child) for path in paths
                           for parent, child in zip(path.span_ids, path.span_ids[1:])}
            for path in paths:
                group = path_groups.setdefault(path.services, {"count": 0, "traces": set(), "missing": set()})
                group["count"] += 1
                group["traces"].add(path.trace_id)
                if path.missing_parent_span_id is not None:
                    group["missing"].add(path.missing_parent_span_id)
            for edge in topology.edge_observations:
                if ((edge.trace_id, edge.parent_span_id, edge.span_id) not in transitions
                        or not start <= edge.start_ts < end):
                    continue
                key = (edge.caller, edge.callee)
                group = dependencies.setdefault(key, {"count": 0, "traces": set(), "errors": 0})
                group["count"] += 1
                group["traces"].add(edge.trace_id)
                group["errors"] += edge.status == "ERROR"

    edges = [{"caller": key[0], "callee": key[1], "call_count": group["count"],
              "trace_count": len(group["traces"]), "error_span_count": group["errors"]}
             for key, group in sorted(dependencies.items())]
    paths = [{"services": list(key), "path_count": group["count"],
              "trace_count": len(group["traces"]),
              "representative_trace_ids": sorted(group["traces"])[:3],
              "missing_parent_span_ids": sorted(group["missing"])[:MAX_TRACE_IDS],
              "missing_parent_count": len(group["missing"])}
             for key, group in sorted(path_groups.items())]
    references = list(dict.fromkeys(
        [item["representative_trace_id"] for item in confirmed + unbound] + sorted(selected_ids)
    ))
    association = ("mixed" if confirmed and unbound else "confirmed" if confirmed
                   else "unconfirmed" if unbound else "no_evidence")
    has_evidence = bool(confirmed or unbound)
    status = ("partial" if has_evidence else "unavailable") if span_status != "available" else (
        "summary_available" if selected_ids or has_evidence else "no_data"
    )
    data = {
        "window": {"from": to_iso(start), "to": to_iso(end)},
        "dependency": edges[:MAX_ITEMS], "request_path": paths[:MAX_ITEMS],
        "evidence_summary": confirmed[:MAX_ITEMS],
        "unbound_evidence_summary": unbound[:MAX_ITEMS],
        "representative_trace_ids": references[:MAX_TRACE_IDS],
        "association_status": association, "span_status": span_status,
        "counts": {"trace_count": len(selected_ids), "dependency_count": len(edges),
                   "path_count": sum(group["count"] for group in path_groups.values()),
                   "confirmed_evidence_count": len(confirmed), "unbound_evidence_count": len(unbound)},
        "truncated": {"dependency": len(edges) > MAX_ITEMS, "request_path": len(paths) > MAX_ITEMS,
                      "evidence_summary": len(confirmed) > MAX_ITEMS,
                      "unbound_evidence_summary": len(unbound) > MAX_ITEMS,
                      "representative_trace_ids": len(references) > MAX_TRACE_IDS},
    }
    return status, data
