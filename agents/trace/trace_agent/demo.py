"""가상 요청을 생성해 Trace 분석과 Evidence 조회를 실행한다."""

import argparse
import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from aiops_common.envelope import IdGen, now_utc, to_iso

from .adapter import MockTraceAdapter
from .agent import TraceAgent
from .baseline import load_baseline_settings
from .evidence import TraceCardBuilder
from .metric import MetricContextClient
from .store import SQLiteEvidenceStore


ORDER = "ts-order-service"
PAYMENT = "ts-payment-service"
DATABASE = "ts-payment-mysql"
WINDOW = timedelta(minutes=1)


def make_demo_spans(start, window_count, requests_per_window):
    rows = []
    for window in range(window_count):
        recovering = window == window_count - 1
        for request in range(requests_per_window):
            at = start + WINDOW * window + timedelta(
                milliseconds=request * 30_000 // requests_per_window,
            )
            trace_id = uuid4().hex
            variation = request % 5 * 5
            durations = (100, 60 + variation, 35 + variation) if recovering else (
                900, 620 + variation, 510 + variation,
            )
            for number, service, duration, offset in zip(
                (1, 2, 3), (ORDER, PAYMENT, DATABASE), durations, (0, 20, 40),
            ):
                rows.append({
                    "trace_id": trace_id, "span_id": f"{number:016x}",
                    "parent_span_id": None if number == 1 else f"{number - 1:016x}",
                    "service_name": service, "operation": "synthetic-demo",
                    "start_time": to_iso(at + timedelta(milliseconds=offset)),
                    "duration_ms": duration, "status": "OK", "attributes": {},
                })
    return rows


def run_demo(data_dir, baseline_path, now=None, *, metric_client=None):
    now = now_utc() if now is None else now
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("데모 시각에는 시간대가 필요합니다")
    now = now.astimezone(timezone.utc)
    settings = load_baseline_settings(baseline_path)
    count = settings.policy.persistence_windows + 1
    end = now.replace(second=0, microsecond=0)
    start = end - WINDOW * count

    base = Path(data_dir).resolve()
    run_id = uuid4().hex
    folder = base / "runs" / run_id
    folder.mkdir(parents=True, exist_ok=False)
    source_path = folder / "spans.json"
    database_path = folder / "evidence.sqlite3"
    snapshot_path = folder / "baseline.json"
    ids_path = base / "trace_ids.json"
    rows = make_demo_spans(start, count, settings.policy.min_sample_count)
    source_path.write_text(json.dumps(rows, indent=2), encoding="utf-8")
    snapshot_path.write_text(settings.model_dump_json(indent=2), encoding="utf-8")

    store = SQLiteEvidenceStore(database_path)
    builder = TraceCardBuilder(IdGen("trace", ids_path), clock=lambda: now)
    agent = TraceAgent(MockTraceAdapter(source_path), settings, builder, store)
    if metric_client is None:
        results = [agent.process_window(start + WINDOW * i, start + WINDOW * (i + 1)) for i in range(count)]
    else:
        async def analyze():
            return [await agent.process_window_with_metrics(
                start + WINDOW * i, start + WINDOW * (i + 1), metric_client,
            ) for i in range(count)]

        results = asyncio.run(analyze())
    windows = []
    msg_ids = []
    metric_cards = 0
    for result in results:
        windows.append({
            "from": to_iso(result.from_ts), "to": to_iso(result.to_ts),
            "sample_counts": [stats.sample_count for stats in result.stats],
            "new_cards": len(result.cards),
            "events": sorted({r.event for r in result.detections if r.event != "none"}),
        })
        msg_ids.extend(card["msg_id"] for card in result.cards)
        metric_cards += sum(card["evidence"][0]["data"]["metric_context"] is not None for card in result.cards)

    manifest = {
        "mode": "synthetic_replay", "run_id": run_id,
        "run_dir": str(folder), "source_path": str(source_path),
        "database_path": str(database_path), "baseline_path": str(snapshot_path),
        "ids_path": str(ids_path), "config_version": settings.version,
        "query_from": to_iso(start), "query_to": to_iso(end),
        "windows": windows, "msg_ids": msg_ids,
        "metric_context_requested": metric_client is not None, "metric_context_cards": metric_cards,
    }
    text = json.dumps(manifest, ensure_ascii=False, indent=2, allow_nan=False)
    (folder / "manifest.json").write_text(text, encoding="utf-8")
    temporary = base / f"latest-{run_id}.tmp"
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(base / "latest.json")
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description="Trace 가상 데이터 데모")
    parser.add_argument("--data-dir", type=Path, default=Path("data/trace-demo"))
    parser.add_argument("--baseline", type=Path,
                        default=Path("agents/trace/config/baseline.yaml"))
    parser.add_argument("--show-cards", action="store_true")
    parser.add_argument("--metric-url", help="Metric MCP 주소. 지정하면 EV-12에 자원 Context를 첨부")
    args = parser.parse_args(argv)
    try:
        metric = MetricContextClient(args.metric_url) if args.metric_url else None
        manifest = run_demo(args.data_dir, args.baseline, metric_client=metric)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Trace 데모 실패: {exc}\n")

    print("Trace 데모 (가상 데이터 재생)")
    for number, window in enumerate(manifest["windows"], start=1):
        events = ", ".join(window["events"]) or "-"
        print(f"구간 {number}: 표본 {window['sample_counts']}, "
              f"생성 카드 {window['new_cards']}개, 이벤트 {events}")
    print(f"총 생성 카드: {len(manifest['msg_ids'])}개")
    if args.metric_url:
        print(f"Metric Context: {manifest['metric_context_cards']}/{len(manifest['msg_ids'])}개 카드")
    store = SQLiteEvidenceStore(manifest["database_path"])
    for service in (ORDER, PAYMENT):
        items = store.get_evidence(service, manifest["query_from"], manifest["query_to"])
        print(f"조회 {service}: {len(items)}건")
        for item in items:
            data = item["data"]
            print(f"  {item['id']}: p95={data['p95_ms']:g}ms, "
                  f"baseline={data['baseline']['p95_ms']:g}ms")
            if args.metric_url:
                context = data["metric_context"]
                if context is None:
                    print("    Metric Context: 확인 불가")
                else:
                    print(f"    Metric[{context['service']}]: CPU={context.get('cpu_cores')} cores, "
                          f"Memory={context.get('mem_mib')} MiB, Job Type={context.get('job_type')}")
    print(f"실행 정보: {args.data_dir.resolve() / 'latest.json'}")
    if args.show_cards:
        for msg_id in manifest["msg_ids"]:
            print(json.dumps(store.get_card(msg_id), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nTrace 데모를 중단했습니다.")
