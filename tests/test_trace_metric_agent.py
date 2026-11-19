import asyncio
from datetime import timedelta
import json

import pytest

import trace_agent.agent as agent_module
from trace_agent.agent import TraceAgent
from trace_agent.baseline import BaselineSettings
from trace_agent import demo
from trace_agent.metric import MetricContextClient
from trace_agent.store import SQLiteEvidenceStore
from test_trace_agent import START, ORDER, PAYMENT, FailOnceStore, make_settings, run_window, setup_agent
from test_trace_demo import NOW, config_file
from test_trace_metric import live_metric  # noqa: F401


class MetricProvider:
    def __init__(self, failure=None):
        self.calls = []
        self.failure = failure

    async def get_context(self, service, start, end):
        self.calls.append((service, start, end))
        context = {
            "service": service,
            "window": {"from": start.isoformat(), "to": end.isoformat()},
            "cpu_cores": 0.4, "mem_mib": 640, "job_type": "service",
        }
        if self.failure == "raise":
            raise TimeoutError("Metric unavailable")
        if self.failure == "none":
            return None
        if self.failure == "nan":
            context["cpu_cores"] = float("nan")
        elif self.failure == "service":
            context["service"] = "another-service"
        elif self.failure == "window":
            context["window"]["from"] = (start - timedelta(minutes=1)).isoformat()
        elif self.failure == "not_dict":
            return [0.4, 640]
        return context


async def process(agent, number, metric):
    start = START + timedelta(minutes=number)
    return await agent.process_window_with_metrics(start, start + timedelta(minutes=1), metric)


async def test_metrics_are_loaded_only_for_new_cards_and_saved_with_matching_scope(tmp_path):
    agent, source, builder, store = setup_agent(tmp_path)
    metric = MetricProvider()
    assert (await process(agent, 0, metric)).cards == ()
    assert metric.calls == []
    result = await process(agent, 1, metric)
    assert len(result.cards) == 2
    assert {service for service, _, _ in metric.calls} == {ORDER, PAYMENT}
    assert len(metric.calls) == 2
    for card in result.cards:
        context = card["evidence"][0]["data"]["metric_context"]
        assert context["service"] == card["service"]
        assert context["window"] == card["evidence"][0]["data"]["window"]
        assert all((left, right) == (result.from_ts, result.to_ts) for _, left, right in metric.calls)
        assert context["cpu_cores"] == 0.4
        assert store.get_card(card["msg_id"]) == card
    read_count = source.calls
    replay = await process(agent, 1, metric)
    assert replay.duplicate_window and replay.cards == ()
    assert source.calls == read_count and len(metric.calls) == 2
    assert (await process(agent, 2, metric)).cards == ()
    assert len(metric.calls) == 2


@pytest.mark.parametrize("failure", ["raise", "none", "nan", "service", "window", "not_dict"])
async def test_metric_failure_never_blocks_valid_ev12(tmp_path, failure):
    agent, source, builder, store = setup_agent(tmp_path)
    run_window(agent, 0)
    result = await process(agent, 1, MetricProvider(failure))
    assert len(result.cards) == 2
    assert all(card["evidence"][0]["data"]["metric_context"] is None for card in result.cards)
    assert len(store.get_evidence(ORDER, START, START + timedelta(minutes=3))) == 1


async def test_one_service_metric_failure_preserves_other_service_context(tmp_path):
    agent, source, builder, store = setup_agent(tmp_path)
    run_window(agent, 0)

    class PartialMetric(MetricProvider):
        async def get_context(self, service, left, right):
            if service == ORDER:
                raise ConnectionError("one service unavailable")
            await asyncio.sleep(0)
            return await super().get_context(service, left, right)

    result = await process(agent, 1, PartialMetric())
    cards = {card["service"]: card for card in result.cards}
    assert cards[ORDER]["evidence"][0]["data"]["metric_context"] is None
    assert cards[PAYMENT]["evidence"][0]["data"]["metric_context"]["service"] == PAYMENT


async def test_fanout_reuses_one_metric_query_per_caller(tmp_path):
    agent, source, builder, store = setup_agent(tmp_path)
    rows = json.loads(source.adapter.path.read_text(encoding="utf-8"))
    for row in rows:
        if row["span_id"] == "0000000000000003":
            row["parent_span_id"] = "0000000000000001"
    source.adapter.path.write_text(json.dumps(rows), encoding="utf-8")
    config = make_settings().model_dump()
    config["baselines"][1]["caller"] = ORDER
    agent = TraceAgent(source, BaselineSettings.model_validate(config), builder, store)
    run_window(agent, 0)
    metric = MetricProvider()
    result = await process(agent, 1, metric)
    assert len(result.cards) == 2 and len(metric.calls) == 1
    first = result.cards[0]["evidence"][0]["data"]["metric_context"]
    second = result.cards[1]["evidence"][0]["data"]["metric_context"]
    first["cpu_cores"] = 999
    assert second["cpu_cores"] == 0.4


async def test_pending_save_retry_reuses_original_metric_snapshot(tmp_path):
    store = FailOnceStore(tmp_path / "evidence.sqlite3")
    agent, source, builder, store = setup_agent(tmp_path, store=store)
    run_window(agent, 0)
    metric = MetricProvider()
    with pytest.raises(OSError):
        await process(agent, 1, metric)
    queries, reads = len(metric.calls), source.calls
    metric.failure = "raise"
    result = await process(agent, 1, metric)
    assert len(metric.calls) == queries and source.calls == reads
    assert [card["evidence"][0]["id"] for card in result.cards] == ["tr-ev-1", "tr-ev-2"]
    assert all(card["evidence"][0]["data"]["metric_context"]["cpu_cores"] == 0.4 for card in result.cards)


async def test_waiting_for_metric_blocks_other_windows_and_releases_after_completion(tmp_path):
    agent, source, builder, store = setup_agent(tmp_path)
    run_window(agent, 0)
    started = asyncio.Event()
    release = asyncio.Event()

    class WaitingMetric(MetricProvider):
        async def get_context(self, service, left, right):
            started.set()
            await release.wait()
            return await super().get_context(service, left, right)

    task = asyncio.create_task(process(agent, 1, WaitingMetric()))
    await asyncio.wait_for(started.wait(), 1)
    try:
        with pytest.raises(RuntimeError, match="처리 중"):
            run_window(agent, 2)
        with pytest.raises(RuntimeError, match="처리 중"):
            await process(agent, 1, MetricProvider())
    finally:
        release.set()
    assert len((await task).cards) == 2
    assert run_window(agent, 2).cards == ()


async def test_cancellation_does_not_consume_window_or_confirmation_state(tmp_path):
    agent, source, builder, store = setup_agent(tmp_path)
    run_window(agent, 0)
    started = asyncio.Event()

    class WaitingMetric:
        async def get_context(self, *args):
            started.set()
            await asyncio.sleep(30)

    task = asyncio.create_task(process(agent, 1, WaitingMetric()))
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store.get_evidence(ORDER, START, START + timedelta(minutes=3)) == []
    assert len((await process(agent, 1, MetricProvider())).cards) == 2


async def test_slow_metric_is_bounded_and_parallel_across_services(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_module, "METRIC_TIMEOUT_S", 0.12)
    agent, source, builder, store = setup_agent(tmp_path)
    run_window(agent, 0)

    class SlowMetric:
        active = 0
        peak = 0

        async def get_context(self, *args):
            self.active += 1
            self.peak = max(self.peak, self.active)
            try:
                await asyncio.sleep(30)
            finally:
                self.active -= 1

    metric = SlowMetric()
    async with asyncio.timeout(1):
        result = await process(agent, 1, metric)
    assert len(result.cards) == 2
    assert metric.peak == 2 and metric.active == 0
    assert all(card["evidence"][0]["data"]["metric_context"] is None for card in result.cards)


async def test_builder_failure_with_metrics_does_not_save_partial_cards(tmp_path, monkeypatch):
    agent, source, builder, store = setup_agent(tmp_path)
    run_window(agent, 0)
    original = builder.build_detection
    count = 0

    def failing(detection, **kwargs):
        nonlocal count
        count += 1
        if count == 2:
            raise ValueError("builder failure")
        return original(detection, **kwargs)

    monkeypatch.setattr(builder, "build_detection", failing)
    with pytest.raises(ValueError, match="builder failure"):
        await process(agent, 1, MetricProvider())
    assert store.get_evidence(ORDER, START, START + timedelta(minutes=3)) == []
    monkeypatch.setattr(builder, "build_detection", original)
    assert len((await process(agent, 1, MetricProvider())).cards) == 2


async def test_metric_wait_does_not_reload_a_changed_span_source(tmp_path):
    agent, source, builder, store = setup_agent(tmp_path)
    run_window(agent, 0)

    class ChangingMetric(MetricProvider):
        async def get_context(self, service, start, end):
            source.adapter.path.write_text("[]", encoding="utf-8")
            return await super().get_context(service, start, end)

    result = await process(agent, 1, ChangingMetric())
    assert len(result.cards) == 2
    assert source.calls == 2


async def test_real_metric_http_context_reaches_sqlite(tmp_path, live_metric):
    agent, source, builder, store = setup_agent(tmp_path)
    run_window(agent, 0)
    result = await process(agent, 1, MetricContextClient(live_metric))
    assert len(result.cards) == 2
    for card in result.cards:
        saved = store.get_card(card["msg_id"])
        context = saved["evidence"][0]["data"]["metric_context"]
        assert context["service"] == card["service"]
        assert context["window"] == saved["evidence"][0]["data"]["window"]
        assert len(context["series"]["cpu_cores"]) == 12
        assert context["job_type"] == "service"


def test_metric_enabled_demo_persists_context_and_advances_ids(tmp_path):
    config = config_file(tmp_path)
    metric = MetricProvider()
    manifest = demo.run_demo(tmp_path / "data", config, now=NOW, metric_client=metric)
    assert [w["new_cards"] for w in manifest["windows"]] == [0, 2, 0]
    assert manifest["metric_context_requested"] is True
    assert manifest["metric_context_cards"] == 2 and len(metric.calls) == 2
    first_store = SQLiteEvidenceStore(manifest["database_path"])
    first_cards = [first_store.get_card(msg_id) for msg_id in manifest["msg_ids"]]
    assert all(card["evidence"][0]["data"]["metric_context"] for card in first_cards)
    next_run = demo.run_demo(tmp_path / "data", config, now=NOW, metric_client=MetricProvider("raise"))
    assert next_run["metric_context_cards"] == 0
    assert len(next_run["msg_ids"]) == 2
    next_store = SQLiteEvidenceStore(next_run["database_path"])
    assert [next_store.get_card(msg_id)["evidence"][0]["id"] for msg_id in next_run["msg_ids"]] == ["tr-ev-3", "tr-ev-4"]


def test_metric_cli_prints_context_counts_and_values(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(demo, "MetricContextClient", lambda url: MetricProvider())
    demo.main(["--data-dir", str(tmp_path / "data"), "--baseline", str(config_file(tmp_path)),
               "--metric-url", "http://127.0.0.1:8101/mcp"])
    output = capsys.readouterr().out
    assert "Metric Context: 2/2개 카드" in output
    assert "CPU=0.4 cores" in output and "Memory=640 MiB" in output
