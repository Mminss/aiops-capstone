"""순서대로 확정된 분석 구간을 받아 지연 상태 전환을 추적한다."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from .aggregation import EdgeStats
from .baseline import BaselineAssessment, BaselineSettings, compare_baseline


DetectionEvent = Literal["none", "latency_started", "latency_recovered"]


@dataclass(frozen=True)
class DetectionResult:
    assessment: BaselineAssessment
    event: DetectionEvent
    active: bool
    consecutive_windows: int
    duplicate_window: bool = False


@dataclass(frozen=True)
class _EdgeState:
    last_stats: EdgeStats
    active: bool
    consecutive_windows: int


class LatencyTracker:
    def __init__(self, settings: BaselineSettings):
        self._settings = settings.model_copy(deep=True)
        self._states: dict[tuple[str, str, str], _EdgeState] = {}

    def fork(self) -> "LatencyTracker":
        """현재 상태를 복제해 다음 구간을 원본 변경 없이 평가한다."""
        copied = LatencyTracker(self._settings)
        copied._states = self._states.copy()
        return copied
        
    def update(self, stats: EdgeStats) -> DetectionResult:
        start, end = stats.from_ts, stats.to_ts
        for value in (start, end):
            if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
                raise ValueError("분석 구간에는 시간대가 있는 datetime이 필요합니다")
        if start >= end:
            raise ValueError("분석 구간의 종료는 시작보다 뒤여야 합니다")

        assessment = compare_baseline(stats, self._settings)
        key = (stats.caller, stats.callee, stats.latency_source)
        previous = self._states.get(key)

        if previous is not None:
            last = previous.last_stats
            if start == last.from_ts and end == last.to_ts:
                if stats != last:
                    raise ValueError("이미 처리한 구간의 내용이 달라졌습니다")
                return DetectionResult(
                    assessment, "none", previous.active,
                    previous.consecutive_windows, duplicate_window=True,
                )
            if start < last.to_ts:
                raise ValueError("과거 또는 겹치는 분석 구간은 처리할 수 없습니다")
            if end - start != last.to_ts - last.from_ts:
                raise ValueError("동일 Edge의 분석 구간 길이는 일정해야 합니다")

        consecutive = 0
        active = False
        if previous is not None:
            active = previous.active
            if start == previous.last_stats.to_ts:
                consecutive = previous.consecutive_windows
        event: DetectionEvent = "none"

        if assessment.status == "latency_candidate":
            consecutive += 1
            if not active and consecutive >= self._settings.policy.persistence_windows:
                active = True
                event = "latency_started"
        elif assessment.status == "within_baseline":
            consecutive = 0
            if active:
                active = False
                event = "latency_recovered"
        else:
            # 표본/기준선 부족은 확인 횟수만 초기화하고 기존 이상 상태는 유지한다.
            consecutive = 0

        self._states[key] = _EdgeState(stats, active, consecutive)
        return DetectionResult(assessment, event, active, consecutive)