"""[from, to) 구간의 Edge 관측값을 서비스 쌍별로 집계한다."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone

from .topology import EdgeObservation


@dataclass(frozen=True)
class EdgeStats:
    caller: str
    callee: str
    from_ts: datetime
    to_ts: datetime
    latency_source: str
    sample_count: int
    p95_ms: float
    p99_ms: float
    error_span_count: int
    unset_span_count: int
    representative_trace_id: str


def _as_utc(value: datetime, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name}에는 시간대가 있는 datetime이 필요합니다")
    return value.astimezone(timezone.utc)


def _percentile(sorted_values: list[float], q: float) -> float:
    position = (len(sorted_values) - 1) * q
    lower = int(position)
    upper = min(lower + 1, len(sorted_values) - 1)
    return sorted_values[lower] + (
        sorted_values[upper] - sorted_values[lower]
    ) * (position - lower)


def aggregate_edges(
    observations: Iterable[EdgeObservation],
    from_ts: datetime,
    to_ts: datetime,
) -> list[EdgeStats]:
    start = _as_utc(from_ts, "from_ts")
    end = _as_utc(to_ts, "to_ts")
    if start >= end:
        raise ValueError("to_ts는 from_ts보다 뒤여야 합니다")

    grouped: dict[tuple[str, str, str], list[EdgeObservation]] = {}
    for observation in observations:
        observed_at = _as_utc(observation.start_ts, "Edge.start_ts")
        if start <= observed_at < end:
            key = (observation.caller, observation.callee, observation.latency_source)
            grouped.setdefault(key, []).append(observation)

    result = []
    for (caller, callee, source), group in sorted(grouped.items()):
        durations = sorted(observation.duration_ms for observation in group)
        representative = min(
            group,
            key=lambda observation: (
                -observation.duration_ms, observation.trace_id, observation.span_id,
            ),
        )
        result.append(EdgeStats(
            caller=caller,
            callee=callee,
            from_ts=start,
            to_ts=end,
            latency_source=source,
            sample_count=len(group),
            p95_ms=_percentile(durations, 0.95),
            p99_ms=_percentile(durations, 0.99),
            error_span_count=sum(observation.status == "ERROR" for observation in group),
            unset_span_count=sum(observation.status == "UNSET" for observation in group),
            representative_trace_id=representative.trace_id,
        ))

    return result