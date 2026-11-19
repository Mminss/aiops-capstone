"""Read-only Trace ID lookup over one selected Span/Evidence snapshot."""

from copy import deepcopy
from datetime import datetime, timezone
from math import isfinite

from aiops_common.envelope import to_iso

from .span import CommonSpan
from .topology import build_topology


def validate_lookup_args(trace_ids, service):
    if not isinstance(trace_ids, list) or not 1 <= len(trace_ids) <= 20:
        raise ValueError("trace_ids must be a list containing 1 to 20 IDs")
    for value in [service, *trace_ids]:
        if not isinstance(value, str) or not value or any(c.isspace() for c in value):
            raise ValueError("service and trace IDs must be nonempty strings without whitespace")


def _time(value):
    if not isinstance(value, str):
        raise ValueError("Evidence window must contain ISO timestamps")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None or parsed.microsecond % 1000:
        raise ValueError("Evidence window requires timezone-aware millisecond boundaries")
    return parsed.astimezone(timezone.utc)


def _number(value, *, positive=False):
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not isfinite(value) or value < 0 or (positive and value == 0)):
        raise ValueError("Evidence p95 values must be finite and baseline must be positive")
    return value


class TraceIdLookup:
    def __init__(self, spans, evidence):
        self._traces = {}
        for span in spans:
            if not isinstance(span, CommonSpan):
                raise ValueError("CommonSpan instances are required")
            self._traces.setdefault(span.trace_id, []).append(span.model_copy(deep=True))
        self._edges = {}
        for item in deepcopy(evidence):
            if not isinstance(item, dict) or item.get("ev_code") != "EV-12":
                raise ValueError("Only stored EV-12 Evidence is supported")
            try:
                data = item["data"]
                caller, callee = data["caller"], data["callee"]
                validate_lookup_args([item["id"]], caller)
                validate_lookup_args([item["id"]], callee)
                if data.get("latency_source", "callee_span") != "callee_span":
                    raise ValueError("Unsupported latency source")
                start, end = _time(data["window"]["from"]), _time(data["window"]["to"])
                if start >= end:
                    raise ValueError("Evidence window must be increasing")
                summary = {
                    "caller": caller, "callee": callee,
                    "p95_ms": _number(data["p95_ms"]),
                    "baseline_p95_ms": _number(data["baseline"]["p95_ms"], positive=True),
                    "window": {"from": to_iso(start), "to": to_iso(end)},
                    "evidence_id": item["id"], "statistic_scope": "edge_window",
                }
            except (KeyError, TypeError) as exc:
                raise ValueError("Incomplete EV-12 lookup data") from exc
            self._edges.setdefault((caller, callee), []).append((start, end, summary))

    def check_trace_ids(self, trace_ids, service):
        validate_lookup_args(trace_ids, service)
        results = []
        for trace_id in trace_ids:
            spans = self._traces.get(trace_id, [])
            local_spans = [span for span in spans if span.service == service]
            if not local_spans:
                results.append({"trace_id": trace_id, "found": False})
                continue

            topology = build_topology(spans)
            paths = sorted(
                (path for path in topology.paths if service in path.services),
                key=lambda path: (-len(path.services), path.services, path.span_ids),
            )
            transitions = {
                (parent, child) for path in paths
                for parent, child in zip(path.span_ids, path.span_ids[1:])
            }
            matched = {}
            for observation in topology.edge_observations:
                if (observation.parent_span_id, observation.span_id) not in transitions:
                    continue
                for start, end, summary in self._edges.get((observation.caller, observation.callee), []):
                    if start <= observation.start_ts < end:
                        matched[summary["evidence_id"]] = summary

            statuses = {span.status for span in local_spans}
            results.append({
                "trace_id": trace_id, "found": True,
                "span_status": "ERROR" if "ERROR" in statuses else "UNSET" if "UNSET" in statuses else "OK",
                "request_path": list(paths[0].services),
                "request_paths": [list(path.services) for path in paths],
                "request_path_is_representative": len(paths) > 1,
                "missing_parent_span_ids": sorted({
                    path.missing_parent_span_id for path in paths
                    if path.missing_parent_span_id is not None
                }),
                "anomalous_edges": deepcopy(sorted(matched.values(), key=lambda item: (
                    item["caller"], item["callee"], item["window"]["from"], item["evidence_id"],
                ))),
            })
        return results
