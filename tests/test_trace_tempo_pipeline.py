from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from aiops_common.envelope import IdGen, to_iso
from trace_agent.baseline import load_baseline_settings
from trace_agent.demo import make_demo_spans
from trace_agent.evidence import TraceCardBuilder
from trace_agent.store import SQLiteEvidenceStore
from trace_agent.server import TraceQueryService
from trace_agent.tempo import TempoQueryClient
from trace_agent.tempo_adapter import TempoDataError
from trace_agent.tempo_offline_demo import OfflineTempoFixture, main, run_offline_demo
from trace_agent.tempo_pipeline import TempoWindowAnalyzer


BASELINE = Path(__file__).resolve().parents[1] / "agents/trace/config/baseline.yaml"
START = datetime(2026, 11, 22, 0, 0, tzinfo=timezone.utc)
MINUTE = timedelta(minutes=1)


def setup(tmp_path, handler=None):
    fixture = OfflineTempoFixture(make_demo_spans(START, 3, 5))
    client = TempoQueryClient("http://tempo.invalid", transport=httpx.MockTransport(handler or fixture))
    store = SQLiteEvidenceStore(tmp_path / "evidence.sqlite3")
    ids_path = tmp_path / "ids.json"
    builder = TraceCardBuilder(IdGen("trace", ids_path), clock=lambda: START + 3 * MINUTE)
    analyzer = TempoWindowAnalyzer(client, load_baseline_settings(BASELINE), builder, store)
    return analyzer, store, fixture, ids_path


@pytest.mark.asyncio
async def test_tempo_span_conversion_feeds_existing_detector_and_sqlite_without_real_network(tmp_path, monkeypatch):
    async def forbidden(*args, **kwargs):
        raise AssertionError("Offline test must never use a real HTTP transport")
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    report = await run_offline_demo(tmp_path, BASELINE, now=START + 3 * MINUTE)
    assert report["mode"] == "offline_tempo_http_mock" and report["network_used"] is False
    assert [item["new_cards"] for item in report["windows"]] == [0, 2, 0]
    assert [item["span_count"] for item in report["windows"]] == [15, 15, 15]
    assert [item["sample_counts"] for item in report["windows"]] == [[5, 5]] * 3
    assert report["windows"][2]["events"] == ["latency_recovered"]
    assert [item["evidence"][0]["data"]["p95_ms"] for item in report["cards"]] == [639, 529]
    store = SQLiteEvidenceStore(report["database_path"])
    assert len(store.get_evidence("ts-order-service", report["query_from"], report["query_to"])) == 1


@pytest.mark.asyncio
async def test_duplicate_window_and_store_retry_use_saved_ids_without_refetch(tmp_path, monkeypatch):
    analyzer, store, fixture, ids_path = setup(tmp_path)
    assert (await analyzer.process_window(START, START + MINUTE)).analysis.cards == ()
    save = store.save_card
    def failed(card):
        raise OSError("storage temporarily unavailable")
    monkeypatch.setattr(store, "save_card", failed)
    with pytest.raises(OSError):
        await analyzer.process_window(START + MINUTE, START + 2 * MINUTE)
    requests_before = len(fixture.requests)
    ids_before = ids_path.read_bytes()
    with pytest.raises(RuntimeError, match="Retry the failed"):
        await analyzer.process_window(START + 2 * MINUTE, START + 3 * MINUTE)
    monkeypatch.setattr(store, "save_card", save)
    recovered = await analyzer.process_window(START + MINUTE, START + 2 * MINUTE)
    assert len(recovered.analysis.cards) == 2
    assert len(fixture.requests) == requests_before and ids_path.read_bytes() == ids_before
    repeated = await analyzer.process_window(START + MINUTE, START + 2 * MINUTE)
    assert repeated.analysis.duplicate_window and repeated.analysis.cards == ()
    assert len(fixture.requests) == requests_before and ids_path.read_bytes() == ids_before


@pytest.mark.asyncio
async def test_failed_fetch_does_not_advance_detector_or_allocate_ids(tmp_path):
    analyzer, store, fixture, ids_path = setup(tmp_path)
    await analyzer.process_window(START, START + MINUTE)
    original = fixture.payloads
    fixture.payloads = {}
    with pytest.raises(TempoDataError, match="incomplete"):
        await analyzer.process_window(START + MINUTE, START + 2 * MINUTE)
    assert not ids_path.exists()
    fixture.payloads = original
    result = await analyzer.process_window(START + MINUTE, START + 2 * MINUTE)
    assert len(result.analysis.cards) == 2


@pytest.mark.asyncio
async def test_order_and_window_duration_checks_happen_before_backend_calls(tmp_path):
    analyzer, _, fixture, _ = setup(tmp_path)
    await analyzer.process_window(START, START + MINUTE)
    before = len(fixture.requests)
    for left, right in [(START, START + MINUTE / 2), (START + MINUTE, START + 3 * MINUTE)]:
        with pytest.raises(ValueError):
            await analyzer.process_window(left, right)
    assert len(fixture.requests) == before


@pytest.mark.asyncio
async def test_existing_metric_context_hook_is_preserved(tmp_path):
    analyzer, _, fixture, _ = setup(tmp_path)
    calls = []
    class Metric:
        async def get_context(self, service, start, end):
            calls.append(service)
            return {"service": service, "window": {"from": to_iso(start), "to": to_iso(end)},
                    "cpu_cores": 0.4, "mem_mib": 640.0, "job_type": "service"}
    metric = Metric()
    await analyzer.process_window(START, START + MINUTE, metric=metric)
    assert calls == []
    result = await analyzer.process_window(START + MINUTE, START + 2 * MINUTE, metric=metric)
    assert calls == ["ts-order-service", "ts-payment-service"]
    assert all(card["evidence"][0]["data"]["metric_context"]["cpu_cores"] == 0.4 for card in result.analysis.cards)


@pytest.mark.asyncio
async def test_empty_search_does_not_commit_window_and_late_data_can_be_retried(tmp_path):
    analyzer, _, fixture, ids_path = setup(tmp_path)
    await analyzer.process_window(START, START + MINUTE)
    rows = fixture.rows
    fixture.rows = {}
    absent = await analyzer.process_window(START + MINUTE, START + 2 * MINUTE)
    assert absent.snapshot.status == "no_data" and absent.analysis.cards == ()
    assert absent.analysis.detections == () and not ids_path.exists()
    fixture.rows = rows
    ready = await analyzer.process_window(START + MINUTE, START + 2 * MINUTE)
    assert ready.analysis.duplicate_window is False and len(ready.analysis.cards) == 2


def test_offline_cli_outputs_explicit_mock_scope(tmp_path, capsys):
    main(["--data-dir", str(tmp_path), "--baseline", str(BASELINE)])
    output = capsys.readouterr().out
    assert "HTTP mock" in output and "외부 네트워크" in output
    assert "p95=639ms" in output and "p95=529ms" in output


@pytest.mark.asyncio
async def test_offline_result_is_compatible_with_all_existing_query_services(tmp_path):
    report = await run_offline_demo(tmp_path, BASELINE, now=START + 3 * MINUTE)
    query = TraceQueryService(report["mcp_manifest_path"])
    state = (tmp_path / "trace_ids.json").read_bytes()
    evidence = query.get_evidence("ts-order-service", report["query_from"], report["query_to"], msg_id="offline-query")
    assert evidence["reply_to"] == "offline-query" and len(evidence["evidence"]) == 1
    assert evidence["context"]["data_mode"] == "synthetic_replay"
    trace_id = evidence["evidence"][0]["data"]["representative_trace_id"]
    lookup = query.check_trace_ids([trace_id, "missing"], "ts-order-service")
    assert lookup["context"]["results"][0]["found"] is True
    assert len(lookup["context"]["results"][0]["anomalous_edges"]) == 2
    assert lookup["context"]["results"][1]["found"] is False
    summary = query.get_incident_summary("INC-20261122-001", "ts-order-service", report["query_from"], report["query_to"])
    assert summary["context"]["data"]["association_status"] == "unconfirmed"
    assert summary["context"]["data"]["counts"]["unbound_evidence_count"] == 1
    assert (tmp_path / "trace_ids.json").read_bytes() == state
