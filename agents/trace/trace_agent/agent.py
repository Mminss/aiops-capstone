"""Span 입력부터 EV-12 저장까지 한 분석 구간을 처리한다."""

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Protocol

from .aggregation import EdgeStats, aggregate_edges
from .baseline import BaselineSettings
from .detector import DetectionResult, LatencyTracker
from .evidence import TraceCardBuilder
from .span import CommonSpan
from .store import SQLiteEvidenceStore
from .topology import build_topology


class SpanSource(Protocol):
    def load_spans(self) -> list[CommonSpan]: ...


@dataclass(frozen=True)
class WindowResult:
    from_ts: datetime
    to_ts: datetime
    stats: tuple[EdgeStats, ...]
    detections: tuple[DetectionResult, ...]
    cards: tuple[dict[str, Any], ...]
    duplicate_window: bool = False


@dataclass(frozen=True)
class _PendingWindow:
    tracker: LatencyTracker
    result: WindowResult


def _window_time(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("분석 시각에는 시간대가 있는 datetime이 필요합니다")
    if value.microsecond % 1000:
        raise ValueError("분석 구간 경계는 밀리초 단위여야 합니다")
    return value.astimezone(timezone.utc)


class TraceAgent:
    """단일 분석 루프에서 재사용한다. 조회 요청은 이 메서드를 호출하지 않는다."""

    def __init__(
        self, source: SpanSource, settings: BaselineSettings,
        builder: TraceCardBuilder, store: SQLiteEvidenceStore,
    ):
        self._source = source
        self._tracker = LatencyTracker(settings)
        self._builder = builder
        self._store = store
        self._last: WindowResult | None = None
        self._pending: _PendingWindow | None = None

    def process_window(self, from_ts: datetime, to_ts: datetime) -> WindowResult:
        start, end = _window_time(from_ts), _window_time(to_ts)
        if start >= end:
            raise ValueError("분석 구간의 종료는 시작보다 뒤여야 합니다")

        pending = self._pending
        if pending is not None:
            if (start, end) != (pending.result.from_ts, pending.result.to_ts):
                raise RuntimeError("저장에 실패한 구간을 먼저 같은 시각으로 재처리해야 합니다")
            return self._flush_pending()

        last = self._last
        if last is not None:
            if (start, end) == (last.from_ts, last.to_ts):
                return WindowResult(start, end, last.stats, (), (), duplicate_window=True)
            if start < last.to_ts:
                raise ValueError("과거 또는 겹치는 분석 구간은 처리할 수 없습니다")
            if end - start != last.to_ts - last.from_ts:
                raise ValueError("분석 구간 길이는 일정해야 합니다")

        spans = self._source.load_spans()
        topology = build_topology(spans)
        stats = tuple(aggregate_edges(topology.edge_observations, start, end))
        staged = self._tracker.fork()
        detections = tuple(staged.update(item) for item in stats)
        cards = []
        for detection in detections:
            card = self._builder.build_detection(detection)
            if card is not None:
                cards.append(card)

        result = WindowResult(start, end, stats, detections, tuple(cards))
        self._pending = _PendingWindow(staged, result)
        return self._flush_pending()

    def _flush_pending(self) -> WindowResult:
        pending = self._pending
        if pending is None:
            raise RuntimeError("처리 중인 구간이 없습니다")
        for card in pending.result.cards:
            self._store.save_card(card)
        self._tracker = pending.tracker
        self._last = pending.result
        self._pending = None
        return deepcopy(pending.result)