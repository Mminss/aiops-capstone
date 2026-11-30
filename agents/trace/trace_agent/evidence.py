"""확정된 지연 시작 카드와 구간별 EV-12 조회 근거를 만든다."""

import json
from collections.abc import Callable
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any

from aiops_common.envelope import IdGen, evidence, make_card, now_utc, to_iso

from .detector import DetectionResult


class TraceCardBuilder:
    def __init__(self, ids: IdGen, clock: Callable[[], datetime] = now_utc):
        if ids.source != "trace":
            raise ValueError("Trace 카드에는 IdGen('trace', ...)가 필요합니다")
        self._ids = ids
        self._clock = clock

    def build_detection(
        self,
        result: DetectionResult,
        *,
        incident_id: str | None = None,
        metric_context: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if result.event != "latency_started" or result.duplicate_window:
            return None

        return self._build_confirmed(result, incident_id=incident_id, metric_context=metric_context)

    def build_ongoing(
        self, result: DetectionResult, *, metric_context: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """이미 확인된 지연의 실제 후속 구간. 자동 전송 여부는 호출자가 결정한다."""
        if (result.duplicate_window or not result.active
                or result.assessment.status != "latency_candidate"):
            return None
        return self._build_confirmed(result, incident_id=None, metric_context=metric_context)

    def _build_confirmed(self, result, *, incident_id, metric_context):

        assessment = result.assessment
        stats, baseline = assessment.stats, assessment.baseline
        if (
            not result.active or assessment.status != "latency_candidate"
            or baseline is None or not baseline.baseline_ready
            or assessment.p95_ratio is None
        ):
            raise ValueError("확인된 지연 이상 시작 이벤트만 카드로 만들 수 있습니다")

        observed_at = self._clock()
        for value in (observed_at, stats.from_ts, stats.to_ts):
            if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
                raise ValueError("카드 시각에는 시간대가 있는 datetime이 필요합니다")
        if stats.from_ts >= stats.to_ts:
            raise ValueError("분석 구간의 종료는 시작보다 뒤여야 합니다")
        if stats.from_ts.microsecond % 1000 or stats.to_ts.microsecond % 1000:
            raise ValueError("분석 구간 경계는 밀리초 단위에 맞춰야 합니다")
        observed_at = observed_at.astimezone(timezone.utc)

        data = {
            "caller": stats.caller,
            "callee": stats.callee,
            "p95_ms": stats.p95_ms,
            "p99_ms": stats.p99_ms,
            "error_span_count": stats.error_span_count,
            "unset_span_count": stats.unset_span_count,
            "sample_count": stats.sample_count,
            "baseline": baseline.model_dump(include={
                "p95_ms", "p99_ms", "median_ms", "mad_ms", "source",
            }),
            "window": {"from": to_iso(stats.from_ts), "to": to_iso(stats.to_ts)},
            "representative_trace_id": stats.representative_trace_id,
            "latency_source": stats.latency_source,
            "metric_context": deepcopy(metric_context),
        }
        context = {
            "analyzer_ver": "edge-baseline-v1",
            "baseline_version": assessment.config_version,
            "p95_ratio": assessment.p95_ratio,
            "consecutive_windows": result.consecutive_windows,
        }
        try:
            json.dumps({"data": data, "context": context}, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError("EV-12 데이터는 NaN/Infinity 없는 JSON 값이어야 합니다") from exc

        item = evidence(
            self._ids.evidence_id(),
            f"{stats.caller} -> {stats.callee} p95 {stats.p95_ms:g}ms "
            f"(baseline {baseline.p95_ms:g}ms, {assessment.p95_ratio:.2f}배)",
            data,
            ev_code="EV-12",
        )
        return make_card(
            msg_id=self._ids.msg_id(stats.caller, observed_at),
            type="detection",
            source="trace",
            service=stats.caller,
            observed_at=observed_at,
            incident_id=incident_id,
            basis="trend",
            context=context,
            evidence=[item],
        )
