import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import socket

import pytest
import pytest_asyncio
import uvicorn

from aiops_common.envelope import IdGen
from metric_agent.agent import MetricAgent
from metric_agent.server import build_server
from metric_agent.source import FakeMetricSource
import trace_agent.metric as metric_module
from trace_agent.metric import MetricContextClient
from test_trace_evidence import builder, started  # noqa: F401


START = datetime(2026, 11, 13, tzinfo=timezone.utc)
END = START + timedelta(minutes=1)
SERVICE = "ts-order-service"


class MetricTransport:
    def __init__(self):
        self.calls = []
        self.failures = 0
        self.change = None
        self.pods = {"order-1": "service", "order-2": "service"}

    async def call(self, tool, arguments):
        self.calls.append((tool, deepcopy(arguments)))
        if self.failures:
            self.failures -= 1
            raise TimeoutError("Metric unavailable")
        raw = {"msg_id": f"metric-response-{len(self.calls)}", "source": "metric",
               "type": "none", "reply_to": arguments["msg_id"]}
        if tool == "get_series":
            raw.update(service=arguments["service"], context={
                "start": arguments["from"], "step_s": 5,
                "cpu_cores": [0.5] * 12, "mem_mib": [512] * 12, "missing": [],
            })
            if self.change is not None:
                self.change(raw)
        elif tool == "get_job_type":
            raw["pods"] = deepcopy(self.pods)
        else:
            raise AssertionError(tool)
        return raw


async def test_reads_current_metric_response_and_embeds_context(builder, started):
    transport = MetricTransport()
    stats = started.assessment.stats
    context = await MetricContextClient(transport=transport).get_context(
        stats.caller, stats.from_ts, stats.to_ts,
    )
    assert context["cpu_cores"] == 0.5
    assert context["mem_mib"] == 512
    assert context["job_type"] == "service"
    assert context["series_status"] == "complete"
    assert context["summary"] == {"method": "last_sample", "at": "2026-11-12T00:00:55.000Z"}
    assert [tool for tool, _ in transport.calls] == ["get_series", "get_job_type"]
    assert transport.calls[0][1]["metrics"] == ["cpu_cores", "mem_mib"]
    card = builder.build_detection(started, metric_context=context)
    assert card["evidence"][0]["data"]["metric_context"] == context
    assert context["service"] == card["service"]
    assert context["window"] == card["evidence"][0]["data"]["window"]
    context["series"]["cpu_cores"][0] = 999
    assert card["evidence"][0]["data"]["metric_context"]["series"]["cpu_cores"][0] == 0.5


async def test_last_missing_sample_is_not_forward_filled():
    transport = MetricTransport()

    def missing(raw):
        raw["context"]["cpu_cores"][-1] = None
        raw["context"]["missing"] = [11]

    transport.change = missing
    context = await MetricContextClient(transport=transport).get_context(SERVICE, START, END)
    assert context["cpu_cores"] is None
    assert context["mem_mib"] == 512
    assert context["series_status"] == "partial"
    assert context["series"]["missing"] == [11]


async def test_zero_is_valid_and_all_missing_is_unavailable():
    transport = MetricTransport()
    transport.change = lambda raw: raw["context"].update(cpu_cores=[0] * 12, mem_mib=[0] * 12)
    client = MetricContextClient(transport=transport)
    assert (await client.get_context(SERVICE, START, END))["cpu_cores"] == 0
    transport.change = lambda raw: raw["context"].update(
        cpu_cores=[None] * 12, mem_mib=[None] * 12, missing=list(range(12)),
    )
    before = len(transport.calls)
    assert await client.get_context(SERVICE, START, END) is None
    assert len(transport.calls) == before + 1


@pytest.mark.parametrize("case", ["bool", "negative", "nan", "infinity", "string",
                                  "length", "missing", "step", "start", "reply", "service"])
async def test_invalid_metric_data_becomes_null(case):
    transport = MetricTransport()

    def changed(raw):
        ctx = raw["context"]
        invalid = {"bool": True, "negative": -1, "nan": float("nan"),
                   "infinity": float("inf"), "string": "0.5"}
        if case in invalid:
            ctx["cpu_cores"][0] = invalid[case]
        elif case == "length":
            ctx["mem_mib"].pop()
        elif case == "missing":
            ctx["missing"] = [0]
        elif case == "step":
            ctx["step_s"] = True
        elif case == "start":
            ctx["start"] = "2026-11-13T00:00:05.000Z"
        else:
            raw["reply_to" if case == "reply" else "service"] = "different-request"

    transport.change = changed
    assert await MetricContextClient(transport=transport).get_context(SERVICE, START, END) is None
    assert len(transport.calls) == 1


@pytest.mark.parametrize("pods,expected,status", [
    ({"one": "service", "two": "training"}, None, "mixed"),
    ([{"pod": "one", "job_type": "inference"}], "inference", "available"),
    ({}, None, "no_pods"),
    ({"one": "unknown"}, None, "unavailable"),
    ([{"pod": "same", "job_type": "service"}, {"pod": "same", "job_type": "training"}], None, "unavailable"),
])
async def test_job_types_are_not_guessed(pods, expected, status):
    transport = MetricTransport()
    transport.pods = pods
    context = await MetricContextClient(transport=transport).get_context(SERVICE, START, END)
    assert context["cpu_cores"] == 0.5
    assert context["job_type"] == expected
    assert context["job_type_status"] == status


async def test_retry_keeps_same_arguments_and_metric_failure_does_not_block_ev12(builder, started):
    transport = MetricTransport()
    transport.failures = 1
    context = await MetricContextClient(transport=transport).get_context(SERVICE, START, END)
    assert context is not None
    assert transport.calls[0] == transport.calls[1]
    assert transport.calls[1][1]["msg_id"] != transport.calls[2][1]["msg_id"]
    transport.failures = 2
    context = await MetricContextClient(transport=transport).get_context(SERVICE, START, END)
    assert context is None
    card = builder.build_detection(started, metric_context=context)
    assert card["evidence"][0]["ev_code"] == "EV-12"
    assert card["evidence"][0]["data"]["metric_context"] is None


@pytest.mark.parametrize("service,start,end", [
    ("", START, END), (SERVICE, START.replace(tzinfo=None), END),
    (SERVICE, END, START), (SERVICE, START, START + timedelta(hours=2)),
    (SERVICE, START, START + timedelta(seconds=6)),
])
async def test_invalid_query_is_rejected_before_network(service, start, end):
    transport = MetricTransport()
    with pytest.raises(ValueError):
        await MetricContextClient(transport=transport).get_context(service, start, end)
    assert transport.calls == []


async def test_context_total_timeout_preserves_successful_series(monkeypatch):
    monkeypatch.setattr(metric_module, "MAX_CONTEXT_S", 0.12)
    transport = MetricTransport()
    original = transport.call

    async def slow_jobs(tool, args):
        if tool == "get_job_type":
            await asyncio.sleep(30)
        return await original(tool, args)

    transport.call = slow_jobs
    async with asyncio.timeout(1):
        context = await MetricContextClient(transport=transport).get_context(SERVICE, START, END)
    assert context["cpu_cores"] == 0.5
    assert context["job_type_status"] == "unavailable"


async def test_caller_cancellation_propagates():
    class SlowTransport:
        async def call(self, *args):
            await asyncio.sleep(30)

    task = asyncio.create_task(MetricContextClient(transport=SlowTransport()).get_context(SERVICE, START, END))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest_asyncio.fixture
async def live_metric(tmp_path):
    class NoRcaCalls:
        async def report_evidence(self, *args):
            raise AssertionError("Metric 조회 중 RCA 전송이 발생했습니다")

    agent = MetricAgent(FakeMetricSource(), NoRcaCalls(), ids=IdGen("metric", tmp_path / "ids.json"))
    app = build_server(agent).streamable_http_app()
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(128)
    listener.setblocking(False)
    url = f"http://127.0.0.1:{listener.getsockname()[1]}/mcp"
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="on"))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        for _ in range(250):
            if server.started:
                break
            if task.done():
                await task
                raise RuntimeError("Metric 테스트 서버 시작 실패")
            await asyncio.sleep(0.02)
        assert server.started
        yield url
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=5)
        listener.close()


async def test_real_metric_mcp_response(live_metric):
    context = await MetricContextClient(live_metric).get_context(SERVICE, START, END)
    assert context is not None
    assert len(context["series"]["cpu_cores"]) == 12
    assert context["cpu_cores"] >= 0
    assert context["mem_mib"] > 0
    assert context["job_type"] == "service"