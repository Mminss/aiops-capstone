"""Tempo 실환경: 정상 구간 기준선 작성 및 수집·분석·전송·MCP 동시 실행."""

import argparse
import asyncio
from collections import defaultdict
import csv
from datetime import datetime, timedelta, timezone
import json
import logging
from logging.handlers import RotatingFileHandler
import math
import os
from pathlib import Path
import sqlite3
from statistics import median
import sys
from time import perf_counter
import traceback

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from aiops_common.envelope import IdGen, now_utc, to_iso

from .aggregation import _percentile, aggregate_edges
from .baseline import BaselineSettings
from .detector import LatencyTracker
from .evidence import TraceCardBuilder
from .live_query import LiveQueryService
from .live_state import LiveStore
from .live_config import BaselineGroup, load_groups, save_groups, service_windows
from .metric import MetricContextClient
from .reporter import RcaMcpTransport, RcaReporter
from .server import build_server
from .store import sqlite_busy
from .tempo import EPOCH, TempoQueryClient, TempoQueryError, _time, traceql_for_service
from .tempo_adapter import fetch_tempo_window
from .topology import build_topology


SERVICES = ("ts-order-service", "ts-auth-service", "ts-route-service")


def service_query(services):
    return "{ " + " || ".join(
        traceql_for_service(service)[2:-2] for service in services
    ) + " }"


def floor_window(value, seconds):
    value = _time(value)
    return EPOCH + timedelta(seconds=int((value - EPOCH).total_seconds()) // seconds * seconds)


def configure_logging(data_dir):
    logger = logging.getLogger("trace.live")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for handler in logger.handlers[:]:
        handler.close()
        logger.removeHandler(handler)
    formatter = logging.Formatter("%(message)s")
    for handler in (logging.StreamHandler(), RotatingFileHandler(
        data_dir / "events.jsonl", maxBytes=10_000_000, backupCount=3, encoding="utf-8",
    )):
        handler.setFormatter(formatter)
        logger.addHandler(handler)

    def emit(event, **fields):
        logger.info(json.dumps({"at": to_iso(now_utc()), "event": event, **fields},
                               ensure_ascii=False, allow_nan=False))
    return emit


def calibrated_settings(observations, services, *, window_s=30, min_samples=5,
                        persistence=2, ratio=2.5, floor_ms=10.0):
    grouped = defaultdict(list)
    for edge in observations:
        if edge.callee in services:
            grouped[(edge.caller, edge.callee)].append(edge.duration_ms)
    baselines = []
    for (caller, callee), values in sorted(grouped.items()):
        if len(values) < max(20, min_samples):
            continue
        values.sort()
        middle = median(values)
        p95 = max(_percentile(values, 0.95), floor_ms)
        baselines.append({
            "caller": caller, "callee": callee, "baseline_ready": True,
            "source": "static_config", "latency_source": "callee_span",
            "p95_ms": float(p95), "p99_ms": float(max(p95, _percentile(values, 0.99))),
            "median_ms": float(middle), "mad_ms": float(median(abs(v - middle) for v in values)),
        })
    missing = set(services) - {row["callee"] for row in baselines}
    if missing:
        raise ValueError("정상 구간 표본이 부족한 서비스: " + ", ".join(sorted(missing)))
    return BaselineSettings.model_validate({
        "version": "tempo-normal-" + now_utc().strftime("%Y%m%dT%H%M%S") + f"-w{window_s}",
        "policy": {"min_sample_count": min_samples, "p95_ratio_threshold": float(ratio),
                   "persistence_windows": persistence}, "baselines": baselines,
    })


class LoggedRcaTransport:
    def __init__(self, transport, emit):
        self.transport, self.emit = transport, emit

    async def call(self, tool, card):
        refs = {"msg_id": card["msg_id"], "service": card["service"],
                "evidence_ids": [e["id"] for e in card["evidence"]]}
        self.emit("card_sent", **refs)
        try:
            result = await self.transport.call(tool, card)
        except Exception as exc:
            self.emit("rca_call_failed", **refs, error=type(exc).__name__)
            raise
        self.emit("rca_response_received", **refs,
                  incident_id=result.get("incident_id"), accepted=result.get("accepted"))
        return result


class LiveAnalyzer:
    def __init__(self, client, store, settings, ids, emit, *, services=SERVICES,
                 limit=100, metric=None, fetch_concurrency=4):
        self.client, self.store, self.emit = client, store, emit
        self.services, self.limit, self.metric = services, limit, metric
        self.query = service_query(services)
        self.fetch_concurrency = fetch_concurrency
        self.tracker = LatencyTracker(settings)
        self.builder = TraceCardBuilder(ids)
        self.ids = ids
        self.pending = None

    def _stage(self, snapshot, start, end):
        """CPU work runs off the MCP loop; no IDs, DB or committed state change."""
        # Collector/storage only read these records. Public load_spans() still
        # provides isolated copies to callers that need to mutate them.
        spans = list(snapshot._spans)
        topology = snapshot.topology or build_topology(spans)
        stats = aggregate_edges((e for e in topology.edge_observations if e.callee in self.services), start, end)
        staged = self.tracker.fork()
        detections = [staged.update(row) for row in stats]
        return spans, topology, detections, staged

    def _persist(self, start, end, spans, cards, observations):
        if spans:
            self.store.save_spans(spans)
        for card in cards:
            if self.store.save_card(card):
                window = card["evidence"][0]["data"]["window"]
                self.emit("card_created", msg_id=card["msg_id"], service=card["service"],
                          evidence_ids=[e["id"] for e in card["evidence"]],
                          window_from=window["from"], window_to=window["to"])
        self.store.save_latency_observations(observations)
        self.store.finish_window(start, end, "processed" if spans else "no_data")
        if observations:
            self.emit("latency_observations_saved", window_from=to_iso(start), window_to=to_iso(end),
                      evidence_ids=[item["evidence"][0]["id"] for item in observations],
                      observation_count=len(observations), services=list(self.services))

    async def skip(self, start, end):
        if self.pending is not None:
            raise RuntimeError("저장에 실패한 구간을 먼저 재처리해야 합니다")
        await asyncio.to_thread(self.store.finish_window, start, end, "unavailable", "realtime_catchup")

    async def process(self, start, end):
        began = perf_counter()
        if self.pending is None and await asyncio.to_thread(self.store.window_done, start, end):
            self.emit("window_already_processed", window_from=to_iso(start), window_to=to_iso(end))
            return
        if self.pending is None:
            snapshot = await fetch_tempo_window(
                self.client, start, end, query=self.query, limit=self.limit,
                concurrency=self.fetch_concurrency,
            )
            fetched = perf_counter()
            self.emit("tempo_received", window_from=to_iso(start), window_to=to_iso(end),
                      trace_count=len(snapshot.trace_ids), span_count=len(snapshot._spans),
                      services=list(self.services))
            spans, topology, detections, staged = await asyncio.to_thread(
                self._stage, snapshot, start, end)
            analyzed = perf_counter()
            self.emit("topology_assessed", window_from=to_iso(start), window_to=to_iso(end),
                      path_count=len(topology.paths),
                      missing_parent_count=len({p.missing_parent_span_id for p in topology.paths if p.missing_parent_span_id}))
            targets = sorted({d.assessment.stats.callee for d in detections if d.event == "latency_started"})

            async def context(service, left, right):
                if self.metric is None:
                    return None
                try:
                    async with asyncio.timeout(10):
                        result = await self.metric.get_context(service, left, right)
                    if result is not None and (result.get("service") != service or result.get("window") != {
                        "from": to_iso(left), "to": to_iso(right),
                    }):
                        raise ValueError("Metric Context 서비스/구간 불일치")
                    return result
                except Exception as exc:
                    self.emit("metric_context_unavailable", service=service, error=type(exc).__name__)
                    return None

            bounds = {d.assessment.stats.callee: (d.assessment.stats.from_ts, d.assessment.stats.to_ts)
                      for d in detections if d.event == "latency_started"}
            context_start = perf_counter()
            contexts = dict(zip(targets, await asyncio.gather(*(context(s, *bounds[s]) for s in targets))))
            context_ms = (perf_counter() - context_start) * 1000
            cards, observations = [], []
            for detection in detections:
                row = detection.assessment.stats
                self.emit("edge_assessed", service=row.callee, caller=row.caller,
                          window_from=to_iso(row.from_ts), window_to=to_iso(row.to_ts),
                          p95_ms=row.p95_ms, sample_count=row.sample_count,
                          status=detection.assessment.status, transition=detection.event)
                card = self.builder.build_detection(detection, metric_context=contexts.get(row.callee))
                should_report = card is not None
                if card is None:
                    card = self.builder.build_ongoing(detection, metric_context=contexts.get(row.callee))
                if card is None:
                    continue
                # 측정 구간의 caller/callee는 보존하고 장애가 관측된 서비스로 전송한다.
                card["service"] = row.callee
                card["msg_id"] = self.ids.msg_id(row.callee)
                card["context"].update({"data_mode": "tempo_live", "service_scope": "callee",
                                        "metric_context_status": "available" if contexts.get(row.callee) else "unavailable"})
                observations.append(card)
                if should_report:
                    cards.append(card)
            self.pending = (start, end, spans, cards, observations, staged)
            self.emit("window_staged", window_from=to_iso(start), window_to=to_iso(end),
                      collection_ms=round((fetched - began) * 1000, 3),
                      analysis_ms=round((analyzed - fetched) * 1000, 3),
                      metric_context_ms=round(context_ms, 3))
        left, right, spans, cards, observations, staged = self.pending
        if (left, right) != (start, end):
            raise RuntimeError("저장에 실패한 구간을 먼저 재처리해야 합니다")
        storage_start = perf_counter()
        write = asyncio.create_task(asyncio.to_thread(self._persist, start, end, spans, cards, observations))
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:
            # A thread cannot be interrupted safely. Finish this transaction
            # before reporting live_stopped or permitting another process.
            await write
            raise
        self.tracker = staged
        self.pending = None
        self.emit("window_processed", window_from=to_iso(start), window_to=to_iso(end),
                  processing_ms=round((perf_counter() - began) * 1000, 3),
                  storage_ms=round((perf_counter() - storage_start) * 1000, 3),
                  lag_s=round(max(0, (now_utc() - end).total_seconds()), 3), services=list(self.services))


async def collect_loop(analyzer, *, window_s, settle_s, poll_s, max_lag_s=60):
    # 오래된 캠페인 대신 현재의 가장 최근 종료 구간부터 시작한다.
    cursor = floor_window(now_utc() - timedelta(seconds=settle_s), window_s) - timedelta(seconds=window_s)
    failures = 0
    while True:
        try:
            latest_end = floor_window(now_utc() - timedelta(seconds=settle_s), window_s)
            end = cursor + timedelta(seconds=window_s)
            backlog = (latest_end - end).total_seconds()
            # Finish the same staged IDs/measurement before any catch-up skip.
            if backlog > max_lag_s and getattr(analyzer, "pending", None) is None:
                latest_start = latest_end - timedelta(seconds=window_s)
                await analyzer.skip(cursor, latest_start)
                analyzer.emit("windows_skipped", window_from=to_iso(cursor), window_to=to_iso(latest_start),
                              skipped_windows=int((latest_start - cursor).total_seconds() // window_s),
                              backlog_s=backlog, reason="realtime_catchup", services=list(analyzer.services))
                cursor, end, failures = latest_start, latest_end, 0
            if now_utc() < end + timedelta(seconds=settle_s):
                await asyncio.sleep(poll_s)
                continue
            try:
                await analyzer.process(cursor, end)
            except TempoQueryError as exc:
                failures += 1
                analyzer.emit("window_unavailable", window_from=to_iso(cursor), window_to=to_iso(end),
                              error=str(exc), attempt=failures, services=list(analyzer.services))
                if failures < 3:
                    await asyncio.sleep(poll_s)
                    continue
                await asyncio.to_thread(analyzer.store.finish_window, cursor, end,
                                        "unavailable", type(exc).__name__)
            cursor, failures = end, 0
        except sqlite3.OperationalError as exc:
            if not sqlite_busy(exc):
                raise  # Corruption and invalid schema must remain visible as fatal errors.
            analyzer.emit("window_storage_retry", window_from=to_iso(cursor), window_to=to_iso(end),
                          error=str(exc), retry_after_s=poll_s, services=list(analyzer.services))
            await asyncio.sleep(poll_s)


async def maintenance_loop(store, emit, *, span_retention_hours=3):
    delay = 60
    while True:
        await asyncio.sleep(delay)
        started = perf_counter()
        cutoff = now_utc() - timedelta(hours=span_retention_hours)
        try:
            task = asyncio.create_task(asyncio.to_thread(store.prune, cutoff))
            try:
                result = await asyncio.shield(task)
            except asyncio.CancelledError:
                # Stop only after the current small transaction has committed/rolled back.
                await asyncio.gather(task, return_exceptions=True)
                raise
            stats = result if isinstance(result, dict) else {}
            emit("retention_pruned", duration_ms=round((perf_counter() - started) * 1000, 3),
                 span_retention_hours=span_retention_hours, before=to_iso(cutoff), **stats)
            # Catch up a backlog with small commits and a pause for collectors.
            delay = 1 if stats.get("more") else 60
        except Exception as exc:
            delay = 5
            emit("retention_prune_failed", error=str(exc), error_type=type(exc).__name__,
                 traceback=traceback.format_exc(), retry_after_s=delay,
                 before=to_iso(cutoff), duration_ms=round((perf_counter() - started) * 1000, 3))


async def report_loop(reporter, store, emit, *, poll_s):
    while True:
        try:
            pending = await asyncio.to_thread(store.pending_reports, reporter.url, now_utc())
        except Exception as exc:
            emit("rca_report_failed", stage="pending_reports", error=str(exc),
                 error_type=type(exc).__name__, traceback=traceback.format_exc(), retry_after_s=poll_s)
        else:
            for msg_id in pending:
                try:
                    result = await reporter.report(msg_id)
                    await asyncio.to_thread(store.delivery_result, msg_id, result["status"], now_utc())
                    response = result.get("response") or {}
                    emit("rca_report_result", msg_id=msg_id, status=result["status"],
                         attempts=result["attempts"], cached=result["cached"],
                         incident_id=response.get("incident_id"), attached=response.get("attached"))
                except Exception as exc:
                    emit("rca_report_failed", stage="report_card", msg_id=msg_id, error=str(exc),
                         error_type=type(exc).__name__, traceback=traceback.format_exc(), retry_after_s=poll_s)
        await asyncio.sleep(poll_s)


async def calibrate(args, emit):
    windows = service_windows(args.services, args.window_s, getattr(args, "service_window", ()))
    step = min(windows.values())
    end = floor_window(_time(args.end) if args.end else now_utc() - timedelta(seconds=args.settle_s), step)
    start = end - timedelta(minutes=args.minutes)
    observations, traces = [], set()
    ceiling = getattr(args, "calibration_max_traces", 5000)
    async with TempoQueryClient(args.tempo_url) as client:
        cursor = start
        while cursor < end:
            right = min(cursor + timedelta(seconds=step), end)
            snapshot = await fetch_tempo_window(client, cursor, right, query=service_query(args.services),
                                                limit=args.limit,
                                                concurrency=getattr(args, "fetch_concurrency", 4))
            traces.update(snapshot.trace_ids)
            if len(traces) > ceiling:
                raise ValueError(f"기준선 조회 상한 {ceiling} Trace 초과: minutes를 줄이거나 calibration-max-traces를 조정하세요")
            topology = snapshot.topology
            observations.extend(e for e in topology.edge_observations if cursor <= e.start_ts < right)
            emit("calibration_window", window_from=to_iso(cursor), window_to=to_iso(right),
                 span_count=len(snapshot._spans))
            cursor = right
            await asyncio.sleep(0.2)
    groups = []
    for width in sorted(set(windows.values())):
        services = tuple(s for s, value in windows.items() if value == width)
        settings = await asyncio.to_thread(calibrated_settings, observations, services, window_s=width)
        groups.append(BaselineGroup(width, services, settings))
    # A failure in any service group leaves the old baseline intact.
    await asyncio.to_thread(save_groups, args.baseline, groups)
    emit("baseline_saved", path=str(args.baseline), window_from=to_iso(start), window_to=to_iso(end),
         edge_count=sum(len(g.settings.baselines) for g in groups), trace_count=len(traces),
         version=groups[0].settings.version, service_windows=windows,
         baseline_versions={str(g.window_s): g.settings.version for g in groups})


async def run_service(args, emit):
    windows = service_windows(args.services, args.window_s, getattr(args, "service_window", ()))
    groups = await asyncio.to_thread(load_groups, args.baseline, windows)
    database = args.data_dir / "trace.sqlite3"
    emit("store_preparing", database=str(database))
    store = await asyncio.to_thread(LiveStore, database)
    # Queries own a separate pool so a slow collection cannot queue RCA behind
    # a batch of Tempo requests. The collector's total connection cap is 8.
    async with TempoQueryClient(args.tempo_url) as client, TempoQueryClient(args.tempo_url) as query_client:
        analyzers = []
        ids = IdGen("trace", args.id_state)
        for group in groups:
            scoped = await asyncio.to_thread(store.scoped, group.services)
            analyzer = LiveAnalyzer(client, scoped, group.settings, ids, emit,
                                    services=group.services, limit=args.limit,
                                    fetch_concurrency=getattr(args, "fetch_concurrency", 4),
                                    metric=MetricContextClient(args.metric_url))
            analyzers.append((group, analyzer))
        reporter = await asyncio.to_thread(
            RcaReporter, store, database, url=args.rca_url, timeout_s=5,
            transport=LoggedRcaTransport(RcaMcpTransport(args.rca_url), emit))
        mcp = build_server(LiveQueryService(store, query_client, emit), host="127.0.0.1", port=args.port)
        emit("live_starting", mcp_url=f"http://127.0.0.1:{args.port}/mcp", tempo_url=args.tempo_url,
             rca_url=args.rca_url, services=list(args.services), baseline_version=groups[0].settings.version,
             service_windows=windows, collection_window_s=min(windows.values()), limit=args.limit,
             fetch_concurrency=getattr(args, "fetch_concurrency", 4),
             max_lag_s=getattr(args, "max_lag_s", 60),
             span_retention_hours=getattr(args, "span_retention_hours", 3))
        tasks = [asyncio.create_task(mcp.run_streamable_http_async()),
                 asyncio.create_task(report_loop(reporter, store, emit, poll_s=args.poll_s)),
                 asyncio.create_task(maintenance_loop(store, emit,
                     span_retention_hours=getattr(args, "span_retention_hours", 3)))]
        tasks.extend(asyncio.create_task(collect_loop(
            analyzer, window_s=group.window_s, settle_s=args.settle_s, poll_s=args.poll_s,
            max_lag_s=getattr(args, "max_lag_s", 60))) for group, analyzer in analyzers)
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            emit("live_stopped")


async def check_mcp(url):
    """읽기 요청으로 MCP 등록 도구와 응답 봉투를 확인한다."""
    async with asyncio.timeout(10):
        async with httpx.AsyncClient(timeout=5, trust_env=False) as http:
            async with streamable_http_client(url, http_client=http, terminate_on_close=False) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = {tool.name for tool in (await session.list_tools()).tools}
                    required = {"get_evidence", "check_trace_ids", "get_incident_summary"}
                    if not required.issubset(tools):
                        raise ValueError("필수 Trace MCP 도구가 누락되었습니다")
                    end = floor_window(now_utc(), 30)
                    result = await session.call_tool("get_evidence", {
                        "service": SERVICES[0], "from": to_iso(end - timedelta(minutes=2)),
                        "to": to_iso(end), "msg_id": "trace-startup-check",
                    })
                    if result.isError:
                        raise ValueError("Trace get_evidence 호출 오류")
                    raw = result.structuredContent
                    if raw is None:
                        raw = json.loads("".join(p.text for p in result.content if p.type == "text"))
                    if raw.get("reply_to") != "trace-startup-check" or raw.get("source") != "trace":
                        raise ValueError("Trace 응답 봉투가 올바르지 않습니다")
                    print(json.dumps({"mcp_check": "PASS", "tools": sorted(tools),
                                      "analysis_status": raw["context"].get("status"),
                                      "coverage": raw["context"].get("coverage")}, ensure_ascii=False))


def export_timeline(data_dir):
    rows = []
    selected = {"tempo_received", "card_created", "card_sent", "rca_response_received",
                "rca_report_result", "mcp_request_received", "mcp_response_sent"}
    for path in data_dir.glob("events.jsonl*"):
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("event") in selected:
                rows.append(row)
    fields = ["at", "event", "service", "msg_id", "reply_to", "incident_id", "tool", "status", "window_from", "window_to"]
    writer = csv.DictWriter(sys.stdout, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(sorted(rows, key=lambda r: r["at"]))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("calibrate", "run", "check", "timeline"))
    parser.add_argument("--tempo-url", default=os.getenv("TEMPO_URL", "http://127.0.0.1:13200"))
    parser.add_argument("--metric-url", default=os.getenv("METRIC_MCP_URL", "http://127.0.0.1:8101/mcp"))
    parser.add_argument("--rca-url", default=os.getenv("RCA_MCP_URL", "http://127.0.0.1:8105/mcp"))
    parser.add_argument("--mcp-url", default="http://127.0.0.1:8103/mcp")
    parser.add_argument("--data-dir", type=Path, default=Path("data/trace-live"))
    parser.add_argument("--baseline", type=Path, default=Path("data/trace-live/baseline.json"))
    parser.add_argument("--id-state", type=Path, default=Path("data/trace-demo/trace_ids.json"),
                        help="기존 데모와 공유하는 누적 ID 파일. 실행 간 경로를 유지하세요")
    parser.add_argument("--services", nargs="+", choices=SERVICES, default=list(SERVICES))
    parser.add_argument("--port", type=int, default=8103)
    parser.add_argument("--window-s", type=int, default=30)
    parser.add_argument("--service-window", action="append", default=[], metavar="SERVICE=SECONDS",
                        help="서비스별 분석 구간. 예: ts-auth-service=60")
    parser.add_argument("--fetch-concurrency", type=int, default=4,
                        help="동시 Trace 조회 수 (1~8)")
    parser.add_argument("--max-lag-s", type=float, default=60,
                        help="수집 대기를 제외한 밀림 상한. 초과 시 최신 구간으로 이동")
    parser.add_argument("--calibration-max-traces", type=int, default=5000,
                        help="기준선 작성의 고유 Trace 상한")
    parser.add_argument("--span-retention-hours", type=float, default=3,
                        help="Span·처리 구간·조회 근거 보관 시간 (1~24시간, 기본 3)")
    parser.add_argument("--settle-s", type=int, default=15)
    parser.add_argument("--poll-s", type=float, default=5.0)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--minutes", type=int, default=10, help="calibrate: 정상 구간 길이")
    parser.add_argument("--end", help="calibrate: 정상 구간의 종료 UTC ISO 시각")
    args = parser.parse_args(argv)
    if args.mode == "timeline":
        export_timeline(args.data_dir)
        return
    if args.mode == "check":
        try:
            asyncio.run(check_mcp(args.mcp_url))
        except Exception as exc:
            parser.exit(1, f"Trace MCP 확인 실패: {exc}\n")
        return
    if not 1 <= args.port <= 65535 or not 5 <= args.window_s <= 60 or args.window_s % 5:
        parser.error("port는 1~65535, window-s는 5~60 범위의 5 배수여야 합니다")
    if not 0 <= args.settle_s <= 300 or not math.isfinite(args.poll_s) or not 0 < args.poll_s <= 60:
        parser.error("settle-s는 0~300, poll-s는 (0, 60] 범위여야 합니다")
    if not 1 <= args.minutes <= 30 or not 2 <= args.limit <= 200:
        parser.error("minutes는 1~30, limit은 2~200 범위여야 합니다")
    if not 1 <= args.fetch_concurrency <= 8:
        parser.error("fetch-concurrency는 1~8이어야 합니다")
    if not math.isfinite(args.max_lag_s) or not 0 <= args.max_lag_s <= 3600:
        parser.error("max-lag-s는 0~3600이어야 합니다")
    if not 1 <= args.calibration_max_traces <= 100000:
        parser.error("calibration-max-traces는 1~100000이어야 합니다")
    if not math.isfinite(args.span_retention_hours) or not 1 <= args.span_retention_hours <= 24:
        parser.error("span-retention-hours는 1~24시간 범위의 유한한 수여야 합니다")
    try:
        service_windows(args.services, args.window_s, args.service_window)
    except ValueError as exc:
        parser.error(str(exc))
    args.data_dir.mkdir(parents=True, exist_ok=True)
    emit = configure_logging(args.data_dir)
    try:
        asyncio.run(calibrate(args, emit) if args.mode == "calibrate" else run_service(args, emit))
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, TempoQueryError, sqlite3.Error) as exc:
        emit("live_failed", error=str(exc))
        parser.exit(1, f"Trace 실행 실패: {exc}\n")


if __name__ == "__main__":
    main()
