from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from aiops_common.envelope import IdGen, to_iso
from aiops_common.policy import Policy
from metric_agent.agent import FixedPredictor, MetricAgent, Prediction, recovering
from metric_agent.server import build_server
from metric_agent.source import FakeMetricSource
from mcp.shared.memory import create_connected_server_and_client_session as Client
from conftest import T0

SVC = "ts-order-service"


@pytest.fixture
def source():
    return FakeMetricSource()


@pytest.fixture
def agent(source, rca, clock):
    async def no_sleep(_):
        return None
    return MetricAgent(source, rca, ids=IdGen("metric"), clock=clock, sleep=no_sleep,
                       predictor=FixedPredictor(f"{SVC}:10:0.78,{SVC}:20:0.2"))


async def test_normal_service_has_low_burn_and_no_card(agent, rca_transport):
    burn = await agent.burn_rate(SVC)
    assert burn["availability"]["1h"] == pytest.approx(0.2)
    assert await agent.detect(SVC) is None
    assert rca_transport.calls == []


async def test_detection_sent_once_per_new_level(agent, source, clock, rca_transport):
    source.inject(SVC, "error_spike", T0 - timedelta(hours=2))  # 에러율 2% → 1h 소진율 20배
    card = await agent.detect(SVC)
    assert card["type"] == "detection" and card["burn_rate"]["availability"]["1h"] >= 14.4
    assert card["evidence"][0]["data"]["metric"] == "burn_rate_availability_1h"
    assert card["evidence"][0]["ev_code"] == "EV-02"
    clock.now += timedelta(seconds=10)
    assert await agent.detect(SVC) is None  # 같은 단계면 다시 안 보냄
    assert len(rca_transport.cards()) == 1


async def test_detection_resent_after_recovery(agent, source, clock):
    source.inject(SVC, "error_spike", T0 - timedelta(hours=2))
    assert await agent.detect(SVC)
    source.clear(SVC)
    assert await agent.detect(SVC) is None
    source.inject(SVC, "error_spike", T0 - timedelta(hours=2))
    assert await agent.detect(SVC)


async def test_startup_skips_leftover_3d_burn_only(agent, monkeypatch, rca_transport):
    """켜자마자 3d 만 넘으면(지난 테스트 흔적) 카드 안 보냄, 그 뒤 1h 로 오르면 보냄. 켤 때 6h 를 넘고 있으면 바로 보냄."""
    burn = {"availability": {"1h": 0.1, "6h": 0.1, "3d": 1.3}, "latency": {"1h": 0.0, "6h": 0.0, "3d": 0.0}}

    async def fake_burn(service, at=None):
        return burn
    monkeypatch.setattr(agent, "burn_rate", fake_burn)
    assert await agent.detect(SVC) is None
    burn["availability"]["1h"] = 20.0
    assert await agent.detect(SVC)
    burn["availability"].update({"1h": 0.1, "6h": 7.0})
    assert await agent.detect("ts-auth-service")
    assert len(rca_transport.cards()) == 2


async def test_restart_sends_detection_card_with_ev06_once_per_10_min(agent, source, clock, rca_transport):
    """소진율이 경계 아래여도 재시작이 나면 EV-06 탐지 카드 (11/25 order OOM: 카드 없음)."""
    source.inject(SVC, "memory_leak", T0 - timedelta(minutes=25))      # 20분 넘으면 restarts 1
    card = await agent.detect(SVC)
    assert card["type"] == "detection" and "EV-06" in {e["ev_code"] for e in card["evidence"]}
    clock.now += timedelta(minutes=5)
    assert await agent.detect(SVC) is None                              # 10분 안엔 다시 안 보냄
    clock.now += timedelta(minutes=6)
    assert await agent.detect(SVC)
    assert len(rca_transport.cards()) == 2


async def test_prediction_only_above_floor(agent, source, rca_transport):
    source.inject(SVC, "memory_leak", T0 - timedelta(minutes=20))
    assert await agent.predict(SVC) == []                                           # p99 는 2분 연속일 때만
    cards = await agent.predict(SVC)
    assert [(c["horizon_min"], c["probability"]) for c in cards] == [(10, 0.78)]  # 0.2 는 0.3 미만
    assert any(e["data"]["metric"] == "mem_mib" for e in cards[0]["evidence"])
    assert rca_transport.cards()[0]["basis"] == "pattern"


async def test_prediction_logs_every_probability(agent, source, caplog):
    import logging
    caplog.set_level(logging.INFO, logger="metric_agent.agent")
    source.inject(SVC, "memory_leak", T0 - timedelta(minutes=20))
    await agent.predict(SVC)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("예측")]
    assert len(lines) == 2 and any("확률 0.200" in x for x in lines)   # 하한 0.3 아래인 0.2 도 남음


async def test_get_series_shape_and_limits(agent):
    res = await agent.get_series(SVC, ["mem_mib", "cpu_cores"], to_iso(T0), to_iso(T0 + timedelta(minutes=1)), 5, "rca-req-1")
    assert res["reply_to"] == "rca-req-1"
    ctx = res["context"]  # RCA mock metric/get_series.json 모양
    assert ctx["step_s"] == 5 and ctx["start"] == to_iso(T0)
    assert len(ctx["mem_mib"]) == 12 and len(ctx["cpu_cores"]) == 12 and ctx["missing"] == []
    with pytest.raises(ValueError):
        await agent.get_series(SVC, ["mem_mib"], to_iso(T0), to_iso(T0))  # 빈 구간
    with pytest.raises(ValueError):
        await agent.get_series(SVC, ["severity"], to_iso(T0), to_iso(T0 + timedelta(minutes=1)))


async def test_get_job_type_defaults_to_service(agent):
    res = await agent.get_job_type(SVC)
    assert set(res["pods"].values()) == {"service"}


@pytest.mark.parametrize("method, decided_at", [("fixed", 60), ("sprt", 10)])
async def test_verification_success(agent, rca_transport, method, decided_at):
    agent.policy = Policy(overrides={"verification": {**Policy()["verification"], "method": method}})
    cards = await agent.verify("INC-20261109-001", SVC, "A3", "deployment/ts-order-service", {}, to_iso(T0), [SVC], 2)
    assert len(cards) == 1
    ctx = cards[0]["context"]
    assert (ctx["outcome"], ctx["decided_at_s"], ctx["revised"], ctx["method"]) == (1, decided_at, False, method)
    assert rca_transport.cards("report_verification")[0]["incident_id"] == "INC-20261109-001"


async def test_sprt_waits_for_recovery_then_decides_early(agent, source):
    """조치 직후 아직 나쁜 건 실패가 아님: 40초에 회복되면 그 뒤 몇 초 만에 +1 (120초까지 안 기다림)."""
    source.inject(SVC, "error_spike", T0 - timedelta(minutes=5))
    source.value = (lambda orig: lambda svc, m, at: orig(svc, m, at) if at < T0 + timedelta(seconds=40)
                    else FakeMetricSource().value(svc, m, at))(source.value)
    cards = await agent.verify("INC-20261109-001", SVC, "A3", "deployment/x", {}, to_iso(T0), [SVC], 2)
    ctx = cards[0]["context"]
    assert (ctx["outcome"], ctx["method"]) == (1, "sprt") and 40 < ctx["decided_at_s"] < 60


async def test_sprt_worse_is_decided_after_streak_not_on_blip(agent, source):
    """조치 전보다 나쁜 게 worse_streak(10)초 이어져야 -1. 5초짜리 튐은 넘기고 결국 +1."""
    blip = FakeMetricSource()
    blip.inject(SVC, "latency_spike", T0)
    source.value = lambda svc, m, at: (blip.value(svc, m, at) if at < T0 + timedelta(seconds=5)
                                       else FakeMetricSource().value(svc, m, at))
    cards = await agent.verify("INC-20261109-001", SVC, "A7", "deployment/x", {}, to_iso(T0), [SVC], 2)
    assert [c["context"]["outcome"] for c in cards] == [1]

    source.inject(SVC, "error_spike", T0 + timedelta(seconds=10))
    del source.value                                                  # 인스턴스에 붙인 가짜를 지우고 원래 값으로
    cards = await agent.verify("INC-20261109-002", SVC, "A6", "pod/x", {}, to_iso(T0), [SVC], 2)
    assert [(c["context"]["outcome"], c["context"]["decided_at_s"]) for c in cards] == [(-1, 19)]


async def test_verification_dry_run_stays_abnormal_gives_zero(agent, source):
    source.inject(SVC, "error_spike", T0 - timedelta(minutes=5))  # 조치가 아무것도 안 바꿈 (dry-run)
    cards = await agent.verify("INC-20261109-001", SVC, "A3", "deployment/x", {}, to_iso(T0), [SVC], 2)
    assert [c["context"]["outcome"] for c in cards] == [0]
    assert cards[0]["context"]["decided_at_s"] == 120


async def test_verification_worse_gives_minus_one(agent, source):
    source.inject(SVC, "error_spike", T0 + timedelta(seconds=10))  # 조치 직후 나빠짐
    cards = await agent.verify("INC-20261109-001", SVC, "A6", "pod/x", {}, to_iso(T0), [SVC], 2)
    assert cards[-1]["context"]["outcome"] == -1


async def test_verification_revised_when_relapse(agent, source):
    source.inject(SVC, "latency_spike", T0 + timedelta(seconds=100))  # 60초엔 성공, 120초에 다시 나빠짐
    cards = await agent.verify("INC-20261109-001", SVC, "A7", "deployment/x", {}, to_iso(T0), [SVC, "ts-order-mysql"], 2)
    assert [(c["context"]["outcome"], c["context"]["revised"]) for c in cards] == [(1, False), (-1, True)]


class MemRisk:
    """mem_mib 예측 확률을 시각에 따라 돌려주는 가짜 모델."""
    def __init__(self, prob_at):
        self.prob_at = prob_at

    async def predict(self, service, at):
        return [Prediction(15, self.prob_at(at), "test", "mem_mib")]


@pytest.mark.parametrize("prob_after, outcome, decided_at", [(1.0, 0, 120), (0.1, 1, 60)])
async def test_verification_after_prediction_uses_forecast_not_slo(agent, prob_after, outcome, decided_at):
    """11/29 INC-001: 예측으로 연 장애는 조치 전에도 에러율·p99 정상 → dry-run 인데 10초 만에 +1.
    예측 카드를 보낸 지표의 확률이 하한 아래로 내려가야 +1, 그대로면 120초에 0 (조치 효과 없음)."""
    agent.predictor = MemRisk(lambda at: 1.0 if at < T0 else prob_after)
    agent._last_pred[(SVC, "mem_mib")] = (T0 - timedelta(minutes=1), 1.0)
    cards = await agent.verify("INC-20261129-001", SVC, "A3", "deployment/x", {}, to_iso(T0), [SVC], 1)
    ctx = cards[-1]["context"]
    assert (ctx["outcome"], ctx["decided_at_s"], ctx["method"]) == (outcome, decided_at, "forecast")


@pytest.mark.parametrize("prob_after, outcomes", [
    (lambda off: 1.0, [(0, False)]),                              # 위험 그대로 → 120초에 0
    (lambda off: 0.1 if off < 90 else 1.0, [(1, False), (0, True)]),  # 60초엔 사라졌다 120초에 다시 → 정정 0
])
async def test_verification_forecast_even_if_latency_was_bad_before(agent, source, prob_after, outcomes):
    """12/01 INC-002: 조치 직전 p99 가 높으면 forecast 를 건너뛰고 sprt(에러율·p99만)로 10초 만에 +1.
    예측 카드가 있으면 조치 전 상태와 상관없이 forecast — 메모리 위험이 남아 있으면 +1 이 아니다."""
    source.inject(SVC, "latency_spike", T0 - timedelta(minutes=5))
    source.value = (lambda orig: lambda svc, m, at: orig(svc, m, at) if at < T0 + timedelta(seconds=5)
                    else FakeMetricSource().value(svc, m, at))(source.value)
    agent.predictor = MemRisk(lambda at: 1.0 if at < T0 else prob_after((at - T0).total_seconds()))
    agent._last_pred[(SVC, "mem_mib")] = (T0 - timedelta(minutes=1), 1.0)
    cards = await agent.verify("INC-20261130-002", SVC, "A3", "deployment/x", {}, to_iso(T0), [SVC], 1)
    assert [(c["context"]["outcome"], c["context"]["revised"]) for c in cards] == outcomes
    assert {c["context"]["method"] for c in cards} == {"forecast"}


async def test_verification_before_is_taken_at_action_start_not_after_rollout(agent, source):
    """#62: 롤아웃(4분) 중 p99 가 튀었다가 t0 뒤에도 안 내려옴. 조치 전 값을 실행 직전에서 읽어야 악화(-1)를 본다."""
    started = T0 - timedelta(minutes=4)
    source.inject(SVC, "latency_spike", started + timedelta(seconds=30))
    run = lambda **kw: agent.verify("INC-20261201-001", SVC, "A3", "deployment/x", {}, to_iso(T0), [SVC], 1, **kw)  # noqa: E731
    assert (await run(action_started_at=to_iso(started)))[-1]["context"]["outcome"] == -1
    assert (await run())[-1]["context"]["outcome"] == 0                 # 안 주면 지금처럼 t0 직전이 조치 전


async def test_verification_prediction_window_counts_from_action_start(agent):
    """예측 카드 30분 기준도 실행 직전: 카드 28분 뒤 실행 + 롤아웃 4분이면 t0 기준으로는 32분이지만 forecast 로 본다."""
    agent.predictor = MemRisk(lambda at: 1.0)
    agent._last_pred[(SVC, "mem_mib")] = (T0 - timedelta(minutes=32), 1.0)
    cards = await agent.verify("INC-20261201-001", SVC, "A3", "deployment/x", {}, to_iso(T0), [SVC], 1,
                               action_started_at=to_iso(T0 - timedelta(minutes=4)))
    assert (cards[-1]["context"]["method"], cards[-1]["context"]["outcome"]) == ("forecast", 0)


async def test_start_verification_rejects_bad_action_started_at(agent):
    with pytest.raises(ValueError):
        agent.start_verification("INC-20261201-001", SVC, "A3", "deployment/x", {}, to_iso(T0), [SVC], 1, "not-a-time")


def test_memory_queries_use_largest_pod_not_service_sum():
    """12/01 order: 롤아웃 중 파드 3개의 합(2189MiB)을 한 파드 값처럼 봐서 INC-002·003. 사용량과 limit 은 같은 방식이어야 한다."""
    import yaml
    from metric_agent import source
    q = yaml.safe_load((Path(source.__file__).parent / "promql.yaml").read_text(encoding="utf-8"))
    for name in ("mem_mib", "mem_limit_mib"):
        assert q[name].startswith("max(sum by (pod) ("), name


def test_recovering_ignores_small_wobble_far_below_threshold():
    """11/29 route: 장애(p99 900ms) 뒤 평소값 45→55ms 흔들림(10% 넘음)에 회복 판정이 꺼져 INC-009 가 열림."""
    after_fault = [900.0] * 5 + [45.0] * 15 + [55.0] * 10
    assert recovering(after_fault, 500)
    assert not recovering([900.0] * 5 + [45.0] * 15 + [300.0] * 10, 500)   # 기준 절반 넘게 다시 오르면 회복 아님


def test_recovering_ignores_wobble_between_half_and_threshold():
    """12/02 auth(#69): 장애(p99 2400ms) 뒤 기준(778ms) 절반 위 470ms 근처 흔들림(10% 넘음)에 회복 판정이 꺼져 INC-003 이 열림."""
    thr = 778.5
    assert recovering([2400.0] * 5 + [470.0] * 5 + [430.0] * 10 + [480.0] * 10, thr)
    assert not recovering([2400.0] * 5 + [470.0] * 5 + [430.0] * 10 + [650.0] * 10, thr)   # 기준의 20% 넘게 다시 오르면 회복 아님


async def test_policy_reload(tmp_path, source, rca):
    p = tmp_path / "policy.yaml"
    p.write_text(Policy().path.read_text(encoding="utf-8"), encoding="utf-8")
    policy = Policy(p)
    assert policy["burn_rate_levels"]["1h"] == 14.4
    p.write_text(p.read_text(encoding="utf-8").replace("14.4", "10"), encoding="utf-8")
    import os
    os.utime(p, (1, 1))
    assert policy["burn_rate_levels"]["1h"] == 10


async def test_mcp_tools_registered_without_dots(agent):
    async with Client(build_server(agent)) as c:
        names = {t.name for t in (await c.list_tools()).tools}
        assert names == {"get_burn_rate", "get_series", "get_baseline", "get_job_type", "start_verification"}
        r = await c.call_tool("get_series", {
            "service": SVC, "metrics": ["mem_mib"], "from": to_iso(T0), "to": to_iso(T0 + timedelta(seconds=30)),
            "msg_id": "rca-req-9",
        })
        assert not r.isError and '"reply_to": "rca-req-9"' in r.content[0].text
        r = await c.call_tool("start_verification", {
            "incident_id": "INC-20261109-001", "service": SVC, "action_id": "A3", "target": "deployment/x", "t0": to_iso(T0),
            "parameters": {"memory_limit": "2Gi -> 3Gi"}, "affected_services": [SVC], "level": 2,
            "action_started_at": to_iso(T0 - timedelta(minutes=4)),
        })
        assert '"max_wait_s": 120' in r.content[0].text


async def test_baseline_normal_service_has_no_precursor(agent):
    res = await agent.get_baseline(SVC, to_iso(T0), "INC-20261116-001", "kn-req-2")
    ctx = res["context"]
    assert res["reply_to"] == "kn-req-2" and res["incident_id"] == "INC-20261116-001" and res["type"] == "none"
    assert ctx["baseline_window"] == {"from": to_iso(T0 - timedelta(minutes=390)), "to": to_iso(T0 - timedelta(minutes=30))}
    mem = next(m for m in ctx["metrics"] if m["metric"] == "mem_mib")
    assert mem == {"metric": "mem_mib", "p50": 640.0, "p95": 640.0}
    assert {m["metric"] for m in ctx["metrics"]} == {"rps", "error_rate", "p99_ms", "cpu_cores", "mem_mib"}
    assert ctx["precursors"] == []


async def test_baseline_finds_memory_leak_precursor(agent, source):
    source.inject(SVC, "memory_leak", T0 - timedelta(minutes=20))
    res = await agent.get_baseline(SVC, to_iso(T0))
    pre = res["context"]["precursors"]
    assert [p["metric"] for p in pre] == ["mem_mib"]
    # 주입 1분 뒤 첫 칸에서 640 + 40 > p95(640)
    assert pre[0]["threshold"] == 640.0 and pre[0]["value"] == 680.0
    assert pre[0]["observed_at"] == to_iso(T0 - timedelta(minutes=19))


async def test_baseline_mcp(agent):
    async with Client(build_server(agent)) as c:
        r = await c.call_tool("get_baseline", {"service": SVC, "at": to_iso(T0), "incident_id": "INC-20261116-001"})
        assert not r.isError and '"baseline_window"' in r.content[0].text


async def test_traffic_and_restart_evidence(agent, source):
    source.inject(SVC, "traffic_spike", T0 - timedelta(minutes=10))
    source.inject(SVC, "memory_leak", T0 - timedelta(minutes=25))
    codes = {e["ev_code"] for e in await agent.trend_evidence(SVC, T0)}
    assert {"EV-03", "EV-05", "EV-06"} <= codes


async def test_trend_evidence_ignores_tiny_absolute_changes(rca, clock):
    """비율은 넘어도 증가폭이 작으면 증거 없음 (11/25 INC-005·006: 3→5rps 가 EV-03 으로 memory_leak 을 기각)."""
    class Tiny:
        async def instant(self, service, metric, window_s, at):
            now = at == T0
            return {"restarts": 0, "rps": 5 if now else 3, "cpu_cores": 0.04 if now else 0.02,
                    "mem_mib": 120 if now else 100, "p99_ms": 30 if now else 20}[metric]

        async def series(self, service, metric, start, end, step_s):
            return [3, None, 3]
    agent = MetricAgent(Tiny(), rca, ids=IdGen("metric"), clock=clock)
    assert await agent.trend_evidence(SVC, T0) == []


async def test_get_series_keeps_last_hour(agent):
    res = await agent.get_series(SVC, ["cpu_cores"], to_iso(T0 - timedelta(hours=3)), to_iso(T0), 60)
    assert res["context"]["start"] == to_iso(T0 - timedelta(hours=1)) and len(res["context"]["cpu_cores"]) == 60


class MemPredictor:
    def __init__(self, prob):
        self.prob = prob

    async def predict(self, service, at):
        from metric_agent.agent import Prediction
        return [Prediction(15, self.prob, "test", "mem_mib")]


async def test_mem_prediction_carries_ev17_and_early_ev05(source, rca, clock):
    """누수 초반 (20분 전보다 1.2배 미만): trend 규칙엔 EV-05 가 없지만 mem 예측 카드엔 EV-05 · EV-17 이 붙는다."""
    agent = MetricAgent(source, rca, ids=IdGen("metric"), clock=clock, predictor=MemPredictor(0.9))
    source.inject(SVC, "memory_leak", T0 - timedelta(minutes=2))       # 640 → 720MiB (1.125배)
    assert not any(e["ev_code"] == "EV-05" for e in await agent.trend_evidence(SVC, T0))
    (card,) = await agent.predict(SVC)
    assert {"EV-05", "EV-17"} <= {e["ev_code"] for e in card["evidence"]}
    source.clear(SVC)
    agent._last_pred.clear()
    (flat,) = await agent.predict(SVC)                                    # 메모리가 안 오르면 EV-05 없음
    assert [e["ev_code"] for e in flat["evidence"]] == ["EV-17"]


async def test_prediction_card_quiet_5_min_unless_prob_rises(source, rca, clock, rca_transport):
    pred = MemPredictor(0.7)
    agent = MetricAgent(source, rca, ids=IdGen("metric"), clock=clock, predictor=pred)
    assert len(await agent.predict(SVC)) == 1
    clock.now += timedelta(minutes=4)
    assert await agent.predict(SVC) == []          # 5분 안, 같은 확률 → 안 보냄
    pred.prob = 0.85
    assert len(await agent.predict(SVC)) == 1      # 0.1 넘게 오름 → 보냄
    clock.now += timedelta(minutes=6)
    assert len(await agent.predict(SVC)) == 1      # 5분 지나면 다시 — RCA escalated_close_s(600초) 안에 다음 카드
    assert len(rca_transport.cards()) == 3


def test_recovering_after_breach_but_not_before_or_during():
    from metric_agent.agent import recovering
    flat, thr = [100.0] * 20, 500.0
    assert not recovering(flat + [110, 120, 130] * 7, thr)            # 기준을 넘은 적 없음 = 초기 경고는 그대로
    assert not recovering(flat + [600.0] * 20, thr)                     # 지금 기준 위 = 장애 중
    assert recovering(flat + [600.0] * 10 + [100.0] * 20, thr)          # 넘었다가 내려와 평평 = 회복
    assert not recovering(flat + [600.0] * 10 + [100.0] * 10 + [300.0] * 10, thr)  # 내려왔다 다시 오름


async def test_recovering_prediction_is_logged_not_sent(source, rca, clock, rca_transport, caplog):
    import logging
    from metric_agent.agent import Prediction

    class Rec:
        async def predict(self, service, at):
            return [Prediction(15, 0.9, "test", "p99_ms", recovering=True)]

    caplog.set_level(logging.INFO, logger="metric_agent.agent")
    agent = MetricAgent(source, rca, ids=IdGen("metric"), clock=clock, predictor=Rec())
    assert await agent.predict(SVC) == [] and rca_transport.calls == []
    assert any("회복 중" in r.getMessage() for r in caplog.records)


async def test_prometheus_series_rate_window_at_least_60s(monkeypatch):
    """5초 칸이어도 rate 창은 60초 (5초 창은 샘플 하나라 빈 값 → 11/25 cpu_ratio=None)."""
    from metric_agent.source import PrometheusMetricSource
    src = PrometheusMetricSource("http://prom")
    seen = []

    class R:
        def raise_for_status(self):
            pass

        def json(self):
            return {"data": {"result": []}}

    async def get(path, params):
        seen.append(params["query"])
        return R()

    monkeypatch.setattr(src.http, "get", get)
    await src.series(SVC, "cpu_cores", T0, T0 + timedelta(minutes=1), 5)
    assert "[60s]" in seen[0] and "[5s]" not in seen[0]


async def test_weak_prediction_needs_two_minutes_in_a_row(source, rca, clock, rca_transport):
    """11/26 INC-006: 0.7 미만 확률이 한 분만 튀면 안 보냄, 2분 연속이면 보냄. 0.7 이상은 바로."""
    pred = MemPredictor(0.406)
    agent = MetricAgent(source, rca, ids=IdGen("metric"), clock=clock, predictor=pred)
    assert await agent.predict(SVC) == []          # 한 분만 0.406
    pred.prob = 0.05
    clock.now += timedelta(minutes=1)
    assert await agent.predict(SVC) == []
    pred.prob = 0.616
    clock.now += timedelta(minutes=1)
    assert await agent.predict(SVC) == []          # 앞 분이 0.05 → 안 보냄
    clock.now += timedelta(minutes=1)
    assert len(await agent.predict(SVC)) == 1      # 2분 연속 0.616 → 보냄
    other = MetricAgent(source, rca, ids=IdGen("metric"), clock=clock, predictor=MemPredictor(1.0))
    assert len(await other.predict(SVC)) == 1      # mem 0.7 이상은 첫 분에 바로 (11/26 order 19:41 1.0)


async def test_strong_p99_prediction_still_needs_two_minutes(source, rca, clock, rca_transport):
    """12/02 1203 INC-010: 다른 서비스 장애 중 route p99 0.916 이 한 분만 튀고 0.034 → 오경보. p99 는 0.7 이상도 2분 연속만."""
    from metric_agent.agent import Prediction

    class P99:
        prob = 0.916

        async def predict(self, service, at):
            return [Prediction(15, self.prob, "test", "p99_ms")]

    pred = P99()
    agent = MetricAgent(source, rca, ids=IdGen("metric"), clock=clock, predictor=pred)
    assert await agent.predict(SVC) == []          # 한 분만 0.916
    pred.prob = 0.034
    clock.now += timedelta(minutes=1)
    assert await agent.predict(SVC) == []
    pred.prob = 0.707                              # 12/02 route 실제 장애: 0.707 → 0.999
    clock.now += timedelta(minutes=1)
    assert await agent.predict(SVC) == []
    pred.prob = 0.999
    clock.now += timedelta(minutes=1)
    assert len(await agent.predict(SVC)) == 1


async def test_one_minute_out_of_recovering_is_not_two_in_a_row(source, rca, clock, rca_transport):
    """12/03 1203b INC-006: 회복 중 0.617 → 한 분만 회복이 풀린 0.657 → 다시 회복 중. 회복 중인 분은 직전 분으로 안 침."""
    from metric_agent.agent import Prediction

    class P99:
        prob, rec = 0.617, True

        async def predict(self, service, at):
            return [Prediction(15, self.prob, "test", "p99_ms", recovering=self.rec)]

    pred = P99()
    agent = MetricAgent(source, rca, ids=IdGen("metric"), clock=clock, predictor=pred)
    assert await agent.predict(SVC) == []          # 회복 중
    pred.prob, pred.rec = 0.657, False
    clock.now += timedelta(minutes=1)
    assert await agent.predict(SVC) == []          # 직전 분이 회복 중이라 1분째
    clock.now += timedelta(minutes=1)
    assert len(await agent.predict(SVC)) == 1      # 회복이 풀린 채 2분 연속이면 보냄
    assert len(rca_transport.cards()) == 1


async def test_rps_evidence_compares_with_recent_hour_peak(rca, clock):
    """11/26 INC-001: 평소 사인파 부하의 오르막(4→12rps)은 EV-03 아님. 60~20분 전 최고(12)의 1.5배를 넘어야 붙음."""
    class Sine:
        def __init__(self, now_rps):
            self.now_rps = now_rps

        async def instant(self, service, metric, window_s, at):
            if metric == "rps":
                return self.now_rps if at == T0 else 4
            return 0

        async def series(self, service, metric, start, end, step_s):
            assert metric == "rps" and end - start == timedelta(minutes=40)
            return [4, 8, 12, 8, 4, None]

    def codes(src):
        return MetricAgent(src, rca, ids=IdGen("metric"), clock=clock).trend_evidence(SVC, T0)

    assert [e["ev_code"] for e in await codes(Sine(12))] == []
    assert [e["ev_code"] for e in await codes(Sine(20))] == ["EV-03"]
