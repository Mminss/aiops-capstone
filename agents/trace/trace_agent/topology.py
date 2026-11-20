"""요청 경로와 서비스 간 호출 관측값을 함께 만든다."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from .path import RequestPath, build_request_paths
from .span import CommonSpan


@dataclass(frozen=True)
class EdgeObservation:
    trace_id: str
    caller: str
    callee: str
    parent_span_id: str
    span_id: str
    start_ts: datetime
    duration_ms: float
    status: Literal["OK", "ERROR", "UNSET"]
    latency_source: Literal["callee_span"] = "callee_span"


@dataclass(frozen=True)
class TraceTopology:
    paths: tuple[RequestPath, ...]
    edge_observations: tuple[EdgeObservation, ...]


def build_topology(spans: list[CommonSpan]) -> TraceTopology:
    paths = tuple(build_request_paths(spans))
    by_id = {(span.trace_id, span.span_id): span for span in spans}
    observations: dict[tuple[str, str], EdgeObservation] = {}

    for path in paths:
        for parent_id, child_id in zip(path.span_ids, path.span_ids[1:]):
            parent = by_id[(path.trace_id, parent_id)]
            child = by_id[(path.trace_id, child_id)]
            if parent.service == child.service:
                continue

            # 분기 경로가 공유하는 동일 호출은 한 번만 기록한다.
            key = (path.trace_id, child_id)
            if key in observations:
                continue

            observations[key] = EdgeObservation(
                trace_id=path.trace_id,
                caller=parent.service,
                callee=child.service,
                parent_span_id=parent_id,
                span_id=child_id,
                start_ts=child.start_ts,
                duration_ms=child.duration_ms,
                status=child.status,
            )

    return TraceTopology(
        paths=paths,
        edge_observations=tuple(observations[key] for key in sorted(observations)),
    )