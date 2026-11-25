"""Tempo HTTP mock -> CommonSpan -> existing EV-12 analysis, without network I/O."""

import argparse
import asyncio
import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import httpx

from aiops_common.envelope import IdGen, to_iso

from .baseline import load_baseline_settings
from .demo import WINDOW, make_demo_spans
from .evidence import TraceCardBuilder
from .store import SQLiteEvidenceStore
from .tempo import EPOCH, TempoQueryClient
from .tempo_pipeline import TempoWindowAnalyzer


def _nanoseconds(value):
    delta = datetime.fromisoformat(value).astimezone(timezone.utc) - EPOCH
    return (delta.days * 86400 + delta.seconds) * 1000000000 + delta.microseconds * 1000


def otlp_payload(rows):
    """Convert synthetic demo rows into OTLP JSON test inputs, not real telemetry."""
    grouped = defaultdict(list)
    for row in rows:
        start = _nanoseconds(row["start_time"])
        span = {
            "traceId": row["trace_id"], "spanId": row["span_id"],
            "name": row["operation"], "startTimeUnixNano": str(start),
            "endTimeUnixNano": str(start + int(Decimal(str(row["duration_ms"])) * 1000000)),
            "status": {"code": {"UNSET": 0, "OK": 1, "ERROR": 2}[row["status"]]},
            "attributes": [{"key": "demo.synthetic", "value": {"boolValue": True}}],
        }
        if row["parent_span_id"] is not None:
            span["parentSpanId"] = row["parent_span_id"]
        grouped[row["service_name"]].append(span)
    return {"resourceSpans": [{
        "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
        "scopeSpans": [{"scope": {"name": "trace-offline-demo"}, "spans": spans}],
    } for service, spans in grouped.items()]}


class OfflineTempoFixture:
    """MockTransport handler. Every request is intercepted; no socket is opened."""

    def __init__(self, rows):
        grouped = defaultdict(list)
        for row in rows:
            grouped[row["trace_id"]].append(row)
        self.rows = dict(grouped)
        self.payloads = {trace_id: otlp_payload(items) for trace_id, items in grouped.items()}
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        if request.method != "GET" or request.url.host != "tempo.invalid":
            raise AssertionError("Offline fixture received an unexpected request")
        if request.url.path == "/api/search":
            if request.url.params["q"] != "{}":
                raise AssertionError("Offline demo only supports its explicit all-traces query")
            start, end = int(request.url.params["start"]), int(request.url.params["end"])
            limit = int(request.url.params["limit"])
            traces = [{"traceID": trace_id} for trace_id, rows in self.rows.items() if any(
                start * 1000000000 <= _nanoseconds(row["start_time"]) < end * 1000000000 for row in rows
            )]
            return httpx.Response(200, json={"traces": traces[:limit], "metrics": {"inspectedTraces": len(traces)}})
        if request.url.path.startswith("/api/traces/"):
            payload = self.payloads.get(request.url.path.rsplit("/", 1)[1])
            return httpx.Response(404) if payload is None else httpx.Response(200, json=payload)
        return httpx.Response(404)


async def run_offline_demo(data_dir, baseline_path, now=None):
    now = datetime.now(timezone.utc) if now is None else now
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Demo time must include a timezone")
    now = now.astimezone(timezone.utc)
    settings = load_baseline_settings(baseline_path)
    count = settings.policy.persistence_windows + 1
    end = now.replace(second=0, microsecond=0)
    start = end - WINDOW * count
    rows = make_demo_spans(start, count, settings.policy.min_sample_count)
    fixture = OfflineTempoFixture(rows)
    client = TempoQueryClient("http://tempo.invalid", transport=httpx.MockTransport(fixture))
    base = Path(data_dir).resolve()
    run_id = uuid4().hex
    folder = base / "runs" / run_id
    folder.mkdir(parents=True, exist_ok=False)
    database = folder / "evidence.sqlite3"
    ids = IdGen("trace", base / "trace_ids.json")
    store = SQLiteEvidenceStore(database)
    analyzer = TempoWindowAnalyzer(client, settings, TraceCardBuilder(ids, clock=lambda: now), store)
    windows, msg_ids, normalized = [], [], {}
    for index in range(count):
        result = await analyzer.process_window(start + WINDOW * index, start + WINDOW * (index + 1))
        for span in result.snapshot.load_spans():
            normalized[(span.trace_id, span.span_id)] = span
        msg_ids.extend(card["msg_id"] for card in result.analysis.cards)
        windows.append({
            "from": to_iso(result.snapshot.from_ts), "to": to_iso(result.snapshot.to_ts),
            "status": result.snapshot.status, "trace_count": len(result.snapshot.trace_ids),
            "span_count": len(result.snapshot.load_spans()),
            "sample_counts": [stats.sample_count for stats in result.analysis.stats],
            "new_cards": len(result.analysis.cards),
            "events": sorted({item.event for item in result.analysis.detections if item.event != "none"}),
        })
    source_path = folder / "normalized_spans.json"
    serialized = []
    for span in normalized.values():
        item = span.model_dump(mode="json")
        item["service_name"] = item.pop("service")
        item["start_time"] = item.pop("start_ts")
        serialized.append(item)
    source_path.write_text(json.dumps(serialized, ensure_ascii=False, indent=2), encoding="utf-8")
    baseline_snapshot = folder / "baseline.json"
    baseline_snapshot.write_text(settings.model_dump_json(indent=2), encoding="utf-8")
    manifest = {
        "mode": "synthetic_replay", "input_backend": "offline_tempo_http_mock",
        "run_id": run_id, "run_dir": str(folder), "source_path": str(source_path),
        "database_path": str(database), "baseline_path": str(baseline_snapshot),
        "ids_path": str(base / "trace_ids.json"), "config_version": settings.version,
        "query_from": to_iso(start), "query_to": to_iso(end),
        "msg_ids": msg_ids, "windows": windows,
    }
    manifest_path = folder / "mcp_manifest.json"
    manifest_text = json.dumps(manifest, ensure_ascii=False, indent=2)
    manifest_path.write_text(manifest_text, encoding="utf-8")
    (base / "latest-mcp.json").write_text(manifest_text, encoding="utf-8")
    report = {
        "mode": "offline_tempo_http_mock", "run_id": run_id,
        "network_used": False, "database_path": str(database),
        "baseline_version": settings.version, "baseline_is_demo_only": True,
        "mcp_manifest_path": str(manifest_path),
        "query_from": to_iso(start), "query_to": to_iso(end),
        "windows": windows, "msg_ids": msg_ids, "http_mock_requests": len(fixture.requests),
        "cards": [store.get_card(msg_id) for msg_id in msg_ids],
    }
    (folder / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (base / "latest.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description="Offline Tempo mock analysis; no server connection")
    parser.add_argument("--data-dir", type=Path, default=Path("data/trace-tempo-offline"))
    parser.add_argument("--baseline", type=Path, default=Path("agents/trace/config/baseline.yaml"))
    args = parser.parse_args(argv)
    report = asyncio.run(run_offline_demo(args.data_dir, args.baseline))
    print("Tempo 오프라인 데모: HTTP mock → Span 변환 → 기존 분석 → EV-12 저장")
    print("외부 네트워크·공용 서버 접속 없음. 개발용 가상 기준선 사용.")
    for index, window in enumerate(report["windows"], 1):
        print(f"구간 {index}: Trace {window['trace_count']}개 / Span {window['span_count']}개 / "
              f"표본 {window['sample_counts']} / 카드 {window['new_cards']}개")
    for card in report["cards"]:
        item = card["evidence"][0]
        print(f"{item['id']}: {item['data']['caller']} → {item['data']['callee']} "
              f"p95={item['data']['p95_ms']:g}ms")
    print("결과:", args.data_dir.resolve() / "latest.json")
    print("기존 MCP 서버용 가상 실행 정보:", args.data_dir.resolve() / "latest-mcp.json")


if __name__ == "__main__":
    main()
