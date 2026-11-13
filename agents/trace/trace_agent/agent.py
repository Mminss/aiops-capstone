"""Span 입력부터 EV-12 저장까지 한 분석 구간을 처리한다."""

import asyncio
import json
import logging
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Protocol

from aiops_common.envelope import to_iso

from .aggregation import EdgeStats, aggregate_edges
from .baseline import BaselineSettings
from .detector import DetectionResult, LatencyTracker
from .evidence import TraceCardBuilder
from .span import CommonSpan
from .store import SQLiteEvidenceStore
from .topology import build_topology


log = logging.getLogger(__name__)
METRIC_TIMEOUT_S = 10.0


class SpanSource(Protocol):
    def load_spans(self) -> list[CommonSpan]: ...


class MetricContextSource(Protocol):
    async def get_context(self, service: str, from_ts: datetime, to_ts: datetime) -> dict | None: ...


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
        self._busy = False

    def process_window(self, from_ts: datetime, to_ts: datetime) -> WindowResult:
        self._enter()
        try:
            prepared = self._prepare_window(from_ts, to_ts)
            return prepared if isinstance(prepared, WindowResult) else self._build_and_save(prepared, {})
        finally:
            self._busy = False

    async def process_window_with_metrics(
        self, from_ts: datetime, to_ts: datetime, metric: MetricContextSource,
    ) -> WindowResult:
        self._enter()
        try:
            prepared = self._prepare_window(from_ts, to_ts)
            if isinstance(prepared, WindowResult):
                return prepared
            result = prepared.result
            services = sorted({
                item.assessment.stats.caller for item in result.detections
                if item.event == "latency_started" and not item.duplicate_window
            })
            tasks = [asyncio.create_task(self._read_metric(metric, service, result.from_ts, result.to_ts))
                     for service in services]
            try:
                contexts = await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    if not task.done() and not task.cancelling():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            return self._build_and_save(prepared, dict(zip(services, contexts)))
        finally:
            self._busy = False

    def _enter(self):
        if self._busy:
            raise RuntimeError("다른 분석 구간을 처리 중입니다")
        self._busy = True

    async def _read_metric(self, metric, service, start, end):
        try:
            async with asyncio.timeout(METRIC_TIMEOUT_S):
                context = await metric.get_context(service, start, end)
            if context is None:
                return None
            if not isinstance(context, dict) or context.get("service") != service:
                raise ValueError("Metric Context 서비스가 분석 서비스와 다릅니다")
            window = context.get("window")
            if not isinstance(window, dict):
                raise ValueError("Metric Context 분석 구간이 필요합니다")
            left = _window_time(datetime.fromisoformat(window["from"]))
            right = _window_time(datetime.fromisoformat(window["to"]))
            if (left, right) != (start, end):
                raise ValueError("Metric Context 구간이 Trace 분석 구간과 다릅니다")
            snapshot = json.loads(json.dumps(context, ensure_ascii=False, allow_nan=False))
            snapshot["window"] = {"from": to_iso(start), "to": to_iso(end)}
            return snapshot
        except Exception as exc:
            log.warning("Metric Context 확인 불가 service=%s: %s", service, exc)
            return None

    def _prepare_window(self, from_ts, to_ts):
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
        return _PendingWindow(staged, WindowResult(start, end, stats, detections, ()))

    def _build_and_save(self, prepared, contexts):
        cards = []
        for detection in prepared.result.detections:
            context = contexts.get(detection.assessment.stats.caller)
            if context is None:
                card = self._builder.build_detection(detection)
            else:
                card = self._builder.build_detection(detection, metric_context=context)
            if card is not None:
                cards.append(card)
        result = replace(prepared.result, cards=tuple(cards))
        self._pending = _PendingWindow(prepared.tracker, result)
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
