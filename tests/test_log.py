from __future__ import annotations

from datetime import timedelta

import pytest

from aiops_common.envelope import IdGen, to_iso
from log_agent.agent import FixedLogPredictor, LogAgent
from log_agent.server import build_server
from log_agent.source import FakeLogSource
from log_agent.templates import TemplateBook, drop_noise, level_of
from mcp.shared.memory import create_connected_server_and_client_session as Client
from conftest import T0

SVC = "ts-order-service"
OK = "INFO order {n} created for user {n}"
DB_ERR = "ERROR Failed to connect to db 10.0.0.{n}:3306 after {n} ms"
OOM = "FATAL java.lang.OutOfMemoryError: Java heap space in thread pool-{n}"


def fill(source, start, minutes, template, per_min):
    for m in range(minutes):
        for i in range(per_min):
            source.add(SVC, start + timedelta(minutes=m, seconds=i), template.format(n=m * 100 + i))


@pytest.fixture
def source():
    s = FakeLogSource()
    fill(s, T0 - timedelta(minutes=70), 70, OK, 6)  # 평소 정상 로그
    fill(s, T0 - timedelta(minutes=70), 60, DB_ERR, 1)  # 평소에도 분당 1번 나는 에러
    return s


@pytest.fixture
def agent(source, rca, clock):
    return LogAgent(source, rca, ids=IdGen("log"), book=TemplateBook(), clock=clock,
                    predictor=FixedLogPredictor(f"{SVC}:15:0.82"))


def test_template_masking_groups_variable_values():
    book = TemplateBook()
    a = book.add(DB_ERR.format(n=1))
    b = book.add(DB_ERR.format(n=250))
    assert a == b == "T0001"
    assert "<IP>" in book.text(a) and "<NUM>" in book.text(a)
    assert level_of(OOM) == "FATAL" and level_of(OK) == "INFO"


async def test_no_card_when_error_rate_is_usual(agent, rca_transport):
    assert await agent.detect(SVC) is None
    assert rca_transport.calls == []


async def test_detection_on_3x_spike_sent_once(agent, source, clock, rca_transport):
    fill(source, T0 - timedelta(minutes=10), 10, DB_ERR, 4)  # 분당 1 → 5 (평소 10분 10회, 지금 50회)
    card = await agent.detect(SVC)
    assert card["type"] == "detection" and card["basis"] == "trend" and card["burn_rate"] is None
    data = card["evidence"][0]["data"]
    assert data["count"] >= 3 * data["baseline"] and data["template_id"].startswith("T")
    clock.now += timedelta(minutes=1)
    assert await agent.detect(SVC) is None  # 아직 높아도 같은 템플릿은 다시 안 보냄
    assert len(rca_transport.cards()) == 1


async def test_detect_logs_its_decision_every_run(agent, source, clock, caplog):
    """11/29: Log 카드가 0장이었는데 기준 미달인지 알 수 없었다 → 탐지마다 서비스별 한 줄 (카드를 안 보내도)."""
    import logging
    caplog.set_level(logging.INFO, logger="log_agent.agent")
    fill(source, T0 - timedelta(minutes=10), 10, DB_ERR, 4)
    await agent.detect(SVC)                                             # 3배 넘음 → 카드
    clock.now += timedelta(minutes=1)
    await agent.detect(SVC)                                             # 아직 높지만 이미 보냄 → 카드 없음, 줄은 남음
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith(f"탐지 {SVC}")]
    assert len(lines) == 2 and "새로 넘음 1" in lines[0] and "새로 넘음 0" in lines[1]
    assert all("Failed to connect to db" in x for x in lines)


async def test_new_fatal_template_triggers(agent, source):
    fill(source, T0 - timedelta(minutes=3), 3, OOM, 3)
    card = await agent.detect(SVC)
    assert "OutOfMemoryError" in card["evidence"][0]["detail"]
    assert card["evidence"][0]["data"]["baseline"] == 0


async def test_info_spike_is_not_a_detection(agent, source):
    fill(source, T0 - timedelta(minutes=10), 10, OK, 50)
    assert await agent.detect(SVC) is None


async def test_prediction_fixed_probability(agent, source, clock, rca_transport):
    fill(source, T0 - timedelta(minutes=5), 5, DB_ERR, 3)
    await agent.ingest(SVC)
    card = await agent.predict(SVC)
    assert (card["horizon_min"], card["probability"]) == (15, 0.82)
    assert card["evidence"] and card["evidence"][0]["data"]["template_id"]
    clock.now += timedelta(minutes=4)
    assert await agent.predict(SVC) is None  # 5분 안 같은 확률이면 안 보냄
    agent.predictor.table[SVC] = (15, 0.95)
    assert (await agent.predict(SVC))["probability"] == 0.95  # 0.1 넘게 오르면 보냄
    clock.now += timedelta(minutes=6)
    assert await agent.predict(SVC)  # 5분 지나면 다시


async def test_get_evidence_and_templates(agent, source):
    fill(source, T0 - timedelta(minutes=5), 5, OOM, 2)
    res = await agent.get_evidence(SVC, "INC-20261109-001", to_iso(T0 - timedelta(minutes=10)), to_iso(T0), 5, "rca-req-3")
    assert res["reply_to"] == "rca-req-3" and res["incident_id"] == "INC-20261109-001"
    top = res["evidence"][0]["data"]
    assert "OutOfMemoryError" in top["text"] and top["count"] == 10 and top["baseline"] == 0
    assert all(set(e) == {"id", "ev_code", "detail", "data"} for e in res["evidence"])
    assert res["evidence"][0]["ev_code"] == "EV-06"  # OutOfMemoryError → OOMKilled·재시작
    t = agent.get_templates([top["template_id"], "T9999"])
    assert "OutOfMemoryError" in t[top["template_id"]] and t["T9999"] is None


async def test_mcp_tools(agent, source):
    fill(source, T0 - timedelta(minutes=5), 5, OOM, 2)
    async with Client(build_server(agent)) as c:
        assert {t.name for t in (await c.list_tools()).tools} == {"get_evidence", "get_weak_precursors", "get_templates", "get_k8s_reasons"}
        r = await c.call_tool("get_evidence", {
            "service": SVC, "incident_id": "INC-20261109-001", "from": to_iso(T0 - timedelta(minutes=10)), "to": to_iso(T0),
        })
        assert not r.isError and "OutOfMemoryError" in r.content[0].text


WARN_SLOW = "WARN slow query on orders took {n} ms"


async def test_weak_precursors_below_card_threshold(agent, source):
    fill(source, T0 - timedelta(minutes=15), 15, WARN_SLOW, 1)  # 평소에 없던 WARN, 분당 1번 (카드 대상 아님)
    fill(source, T0 - timedelta(minutes=3), 3, OOM, 3)  # 카드 기준을 넘는 FATAL → 이미 카드로 감
    res = await agent.get_weak_precursors(
        SVC, "INC-20261116-001", to_iso(T0 - timedelta(minutes=15)), to_iso(T0), msg_id="kn-req-1")
    assert res["reply_to"] == "kn-req-1" and res["type"] == "none" and res["incident_id"] == "INC-20261116-001"
    pre = res["context"]["precursors"]
    assert len(pre) == 1  # INFO 는 평소와 비슷, FATAL 은 카드 기준을 넘어 빠짐
    assert "slow query" in pre[0]["text"] and pre[0]["count"] == 15 and pre[0]["baseline"] == 0
    assert pre[0]["first_seen_at"] == to_iso(T0 - timedelta(minutes=15))


async def test_weak_precursors_keeps_small_error_increase(agent, source):
    fill(source, T0 - timedelta(minutes=10), 10, DB_ERR, 2)  # 평소 10분 10회 → 20회: 1.5배 이상, 3배 미달
    res = await agent.get_weak_precursors(SVC, None, to_iso(T0 - timedelta(minutes=10)), to_iso(T0))
    pre = res["context"]["precursors"]
    assert len(pre) == 1 and "connect to db" in pre[0]["text"] and pre[0]["count"] == 20


async def test_weak_precursors_mcp_from_alias(agent, source):
    fill(source, T0 - timedelta(minutes=15), 15, WARN_SLOW, 1)
    async with Client(build_server(agent)) as c:
        r = await c.call_tool("get_weak_precursors", {
            "service": SVC, "incident_id": "INC-20261116-001", "from": to_iso(T0 - timedelta(minutes=15)), "to": to_iso(T0),
        })
        assert not r.isError and "first_seen_at" in r.content[0].text


async def test_get_k8s_reasons(source, rca, clock):
    ev = FakeLogSource()
    pod = f"{SVC}-7c9f-x2k"
    lines = [
        '{"type":"Warning","reason":"BackOff","involvedObject":{"kind":"Pod","name":"%s"}}' % pod,
        '{"type":"Warning","reason":"BackOff","involvedObject":{"kind":"Pod","name":"%s"}}' % pod,
        f'name={pod} kind=Pod reason=Evicted type=Warning msg="The node was low on resource: memory."',
        f'name={pod} kind=Pod reason=Pulled type=Normal msg="ok"',  # Normal 은 뺀다
        'name=ts-user-service-1 kind=Pod reason=OOMKilling type=Warning',  # 다른 서비스
        "not an event",
    ]
    for i, line in enumerate(lines):
        ev.add(SVC, T0 - timedelta(minutes=5 - i), line)
    agent = LogAgent(source, rca, ids=IdGen("log"), book=TemplateBook(), clock=clock, k8s_events=ev)
    res = await agent.get_k8s_reasons(SVC, to_iso(T0 - timedelta(minutes=10)), to_iso(T0), "rca-req-4")
    assert res["reply_to"] == "rca-req-4"
    assert [(e["ev_code"], e["data"]["reason"]) for e in res["evidence"]] == [("EV-06", "BackOff"), ("EV-08", "Evicted")]
    assert res["context"]["reasons"] == [
        {"pod": pod, "reason": "BackOff", "at": to_iso(T0 - timedelta(minutes=5)), "count": 2},
        {"pod": pod, "reason": "Evicted", "at": to_iso(T0 - timedelta(minutes=3)), "count": 1},
    ]


# ---------------------------------------------------------------- 지표에 보이는 에러 · trace_id 확인

import json
from pathlib import Path

from log_agent.peers import summarize_traces, trace_id_of

TRACED_ERR = "ERROR payment call failed trace_id={tid} after {n} ms"


class FakeMetric:
    def __init__(self, rate):
        self.rate, self.calls = rate, []

    async def error_rate(self, service, start, end):
        self.calls.append((service, start, end))
        return self.rate


class FakeTrace:
    def __init__(self, results):
        self.results, self.calls = results, []

    async def check(self, service, trace_ids, incident_id=None):
        self.calls.append((service, list(trace_ids), incident_id))
        if self.results is None:
            return None
        return [{"trace_id": t, **self.results.get(t, {"found": False})} for t in trace_ids]


def spike(source):
    fill(source, T0 - timedelta(minutes=10), 10, DB_ERR, 4)  # 평소 분당 1 → 5 (카드 기준 넘음)


@pytest.mark.parametrize("rate, sent", [(0.0002, True), (None, True), (0.02, False)])
async def test_log_card_only_when_errors_not_in_metrics(agent, source, rca_transport, rate, sent):
    spike(source)
    agent.metric = FakeMetric(rate)
    card = await agent.detect(SVC)
    assert (card is not None) == sent
    assert len(rca_transport.cards()) == (1 if sent else 0)
    service, start, end = agent.metric.calls[0]
    assert service == SVC and end - start == timedelta(minutes=10)


async def test_no_metric_probe_keeps_old_behavior(agent, source):
    spike(source)
    assert await agent.detect(SVC)


def test_trace_id_of():
    assert trace_id_of("ERROR x trace_id=abc123def456 y") == "abc123def456"
    assert trace_id_of('{"level":"ERROR","traceId": "5a214c71310e49ac9e2e360beb2547ac"}') == "5a214c71310e49ac9e2e360beb2547ac"
    assert trace_id_of("traceparent: 00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01") == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert trace_id_of("ERROR no trace here 12345") is None


def test_summarize_trace_example_response():
    raw = json.loads(Path(__file__).with_name("fixtures").joinpath("trace_check_trace_ids.response.json").read_text())
    s = summarize_traces(raw["context"]["results"])
    assert s["found"] >= 1 and "5a214c71310e49ac9e2e360beb2547ac" in s["log_only_trace_ids"]
    assert {"tr-ev-3", "tr-ev-4"} <= set(s["anomalous_edge_evidence_ids"])


async def test_detection_card_carries_trace_check(agent, source):
    for m in range(10):
        for i in range(5):
            source.add(SVC, T0 - timedelta(minutes=10 - m, seconds=-i), TRACED_ERR.format(tid=f"trace-{m}-{i}", n=m * 10 + i))
    agent.trace = FakeTrace({
        "trace-9-4": {"found": True, "span_status": "OK", "anomalous_edges": [{"evidence_id": "tr-ev-7"}]},
        "trace-9-3": {"found": True, "span_status": "ERROR", "anomalous_edges": []},
    })
    card = await agent.detect(SVC)
    ev = next(e for e in card["evidence"] if "payment call failed" in e["detail"])
    tc = ev["data"]["trace_check"]
    assert tc == {"checked": 20, "found": 2, "span_error": 1, "log_only_trace_ids": ["trace-9-4"],
                  "anomalous_edge_evidence_ids": ["tr-ev-7"], "representative_trace_id": "trace-9-4"}
    service, ids, incident = agent.trace.calls[0]
    assert service == SVC and len(ids) == 20 and ids[0] == "trace-9-4"  # 최근 것부터 최대 20개


async def test_trace_down_or_no_ids_leaves_card_unchanged(agent, source):
    spike(source)  # trace_id 없는 로그
    agent.trace = FakeTrace(None)
    card = await agent.detect(SVC)
    assert "trace_check" not in card["evidence"][0]["data"] and agent.trace.calls == []


async def test_loki_source_pages_past_limit():
    """Loki 는 한 번에 limit 줄까지만 준다 → 꽉 차면 마지막 시각 다음부터 이어 받아 전부 모은다."""
    import httpx
    from log_agent.source import LokiLogSource

    t0 = int(T0.timestamp() * 1e9)
    all_lines = [(t0 + i * 1_000_000, f"line {i}") for i in range(7)]
    starts = []

    def handler(req):
        s, e, lim = int(req.url.params["start"]), int(req.url.params["end"]), int(req.url.params["limit"])
        starts.append(s)
        page = [(str(ts), ln) for ts, ln in all_lines if s <= ts <= e][:lim]
        return httpx.Response(200, json={"data": {"result": [{"stream": {}, "values": page}]}})

    src = LokiLogSource("http://loki", limit=3)
    src.http = httpx.AsyncClient(base_url="http://loki", transport=httpx.MockTransport(handler))
    got = await src.lines("ts-order-service", T0, T0 + timedelta(seconds=1))
    assert [ln for _, ln in got] == [f"line {i}" for i in range(7)] and len(starts) == 3


class CountingSource(FakeLogSource):
    calls = 0

    async def lines(self, service, start, end):
        CountingSource.calls += 1
        return await super().lines(service, start, end)


async def test_query_tools_answer_from_memory_after_ingest(rca, clock):
    """수집해 둔 구간은 Loki 를 다시 읽지 않는다 (11/25: order get_evidence 가 RCA 제한 10초 초과)."""
    src = CountingSource()
    fill(src, T0 - timedelta(minutes=70), 70, OK, 6)
    fill(src, T0 - timedelta(minutes=70), 60, DB_ERR, 1)
    fill(src, T0 - timedelta(minutes=5), 5, OOM, 2)
    fill(src, T0 - timedelta(minutes=15), 15, WARN_SLOW, 1)
    agent = LogAgent(src, rca, ids=IdGen("log"), book=TemplateBook(), clock=clock)
    await agent.ingest(SVC)
    CountingSource.calls = 0
    res = await agent.get_evidence(SVC, None, to_iso(T0 - timedelta(minutes=10)), to_iso(T0))
    top = res["evidence"][0]["data"]
    assert "OutOfMemoryError" in top["text"] and top["count"] == 10 and top["baseline"] == 0
    assert res["evidence"][0]["ev_code"] == "EV-06"
    pre = (await agent.get_weak_precursors(SVC, None, to_iso(T0 - timedelta(minutes=15)), to_iso(T0)))["context"]["precursors"]
    assert [p["count"] for p in pre if "slow query" in p["text"]] == [15]
    assert not any("OutOfMemoryError" in p["text"] for p in pre)      # 카드 기준을 넘은 FATAL 은 빠짐
    assert CountingSource.calls == 0
    old = await agent.get_evidence(SVC, None, to_iso(T0 - timedelta(minutes=200)), to_iso(T0 - timedelta(minutes=190)))
    assert CountingSource.calls == 2 and old["evidence"] == []        # 안 모은 구간은 Loki 로


# 11/26 INC-004 실제 줄 모양 (route 지연 때 OTel 자바 에이전트의 span 전송 실패)
OTEL_BLOCK = [
    "[otel.javaagent 2026-11-26 12:30:01:123 +0000] [OkHttp http://otel-collector-opentelemetry-collector:4318/...] "
    "WARN io.opentelemetry.exporter.internal.http.HttpExporter - Failed to export spans. Full error message: timeout",
    "java.io.InterruptedIOException: timeout",
    "	at okhttp3.internal.connection.RealCall.timeoutExit(RealCall.kt:398)",
    "Caused by: java.net.SocketException: Socket closed",
    "	... 3 more",
]
APP_ERR = [
    "2026-11-26 12:30:02.001 ERROR 1 --- [nio-8080-exec-1] c.x.RouteServiceImpl : Read timed out calling ts-station-service",
    "org.springframework.web.client.ResourceAccessException: I/O error",
    "	at org.springframework.web.client.RestTemplate.doExecute(RestTemplate.java:785)",
    "Caused by: java.net.SocketTimeoutException: Read timed out",
]


def test_drop_noise_removes_otel_block_and_stack_frames_but_keeps_app_exception():
    lines = [(T0 + timedelta(seconds=i), line) for i, line in enumerate(OTEL_BLOCK + APP_ERR)]
    kept = [line for _, line in drop_noise(lines)]
    assert kept == [APP_ERR[0], APP_ERR[1], APP_ERR[3]]     # OTel 5줄 · 앱 스택 프레임 1줄 빠짐, 앱 예외 원인 줄은 남음


def test_drop_noise_removes_blank_lines():
    """11/29 INC-004: OOM 재시작 뒤 빈 줄이 템플릿 "" 으로 세져 증거에 들어감 (#54)."""
    lines = [(T0, ""), (T0, "   "), (T0, "\t"), (T0, APP_ERR[0])]
    assert [line for _, line in drop_noise(lines)] == [APP_ERR[0]]


async def test_otel_timeout_is_not_evidence(source, rca, clock):
    for m in range(10):
        for i, line in enumerate(OTEL_BLOCK):
            source.add(SVC, T0 - timedelta(minutes=10 - m, seconds=-i), line)
    agent = LogAgent(source, rca, ids=IdGen("log"), book=TemplateBook(), clock=clock)
    await agent.ingest(SVC)
    texts = [tc.text for tc in agent.window_counts(SVC, T0)]
    assert not any("timeout" in t.lower() or "at <*>" in t for t in texts)
    res = await agent.get_evidence(SVC, None, to_iso(T0 - timedelta(minutes=15)), to_iso(T0))
    assert not any(e["ev_code"] == "EV-10" for e in res["evidence"])
