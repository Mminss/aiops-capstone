"""Run fetched Tempo snapshots through the existing stateful Trace analyzer."""

from dataclasses import dataclass

from .agent import TraceAgent, WindowResult
from .tempo_adapter import TempoSpanSnapshot, analysis_window, fetch_tempo_window


@dataclass(frozen=True)
class TempoAnalysisResult:
    snapshot: TempoSpanSnapshot
    analysis: WindowResult


class _SnapshotSource:
    def __init__(self):
        self.snapshot = None

    def load_spans(self):
        if self.snapshot is None:
            raise RuntimeError("No validated Tempo snapshot is available")
        return self.snapshot.load_spans()


class TempoWindowAnalyzer:
    def __init__(self, client, settings, builder, store, *, query="{}", limit=200, concurrency=4):
        self.client = client
        self.query, self.limit, self.concurrency = query, limit, concurrency
        self._source = _SnapshotSource()
        self._agent = TraceAgent(self._source, settings, builder, store)
        self._last = None
        self._staged = None
        self._busy = False

    async def process_window(self, start, end, *, metric=None):
        if self._busy:
            raise RuntimeError("Another Tempo window is being processed")
        start, end = analysis_window(start, end)
        last = self._last
        if self._staged is not None:
            if (start, end) != (self._staged.from_ts, self._staged.to_ts):
                raise RuntimeError("Retry the failed analysis window before advancing")
        elif last is not None and (start, end) != (last.snapshot.from_ts, last.snapshot.to_ts):
            if start < last.snapshot.to_ts or end - start != last.snapshot.to_ts - last.snapshot.from_ts:
                raise ValueError("Analysis windows must be ordered, nonoverlapping and equally sized")
        self._busy = True
        try:
            duplicate = last is not None and (start, end) == (last.snapshot.from_ts, last.snapshot.to_ts)
            if self._staged is None and not duplicate:
                self._source.snapshot = None
                self._staged = await fetch_tempo_window(
                    self.client, start, end, query=self.query, limit=self.limit, concurrency=self.concurrency,
                )
            snapshot = self._staged if self._staged is not None else last.snapshot
            if snapshot.status == "no_data":
                # An empty search may precede late-arriving telemetry. Keep the
                # analysis cursor unchanged so this window can be fetched again.
                self._source.snapshot = None
                self._staged = None
                return TempoAnalysisResult(snapshot, WindowResult(start, end, (), (), ()))
            self._source.snapshot = snapshot
            if metric is None:
                analysis = self._agent.process_window(start, end)
            else:
                analysis = await self._agent.process_window_with_metrics(start, end, metric)
            result = TempoAnalysisResult(snapshot, analysis)
            if not duplicate:
                self._last = result
            self._staged = None
            return result
        finally:
            self._busy = False
