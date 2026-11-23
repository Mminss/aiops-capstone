"""학습 모델 연결 (LOG_MODEL · METRIC_MODEL). torch 가 없으면 건너뛴다 (pip install -e ".[dev,ml]")."""
from __future__ import annotations

from datetime import timedelta

import pytest

torch = pytest.importorskip("torch")       # CI 처럼 [ml] 없는 환경에선 numpy 도 없을 수 있어 먼저 건너뜀
import numpy as np  # noqa: E402

from aiops_common.envelope import IdGen  # noqa: E402
from log_agent.agent import LogAgent  # noqa: E402
from log_agent.model import SEQ, CnnLogPredictor, LogCNN, encode  # noqa: E402
from metric_agent.agent import MetricAgent  # noqa: E402
from metric_agent.forecast import CTX, HOR, PatchTST, PatchTSTPredictor, breach_probability, normalize  # noqa: E402
from metric_agent.source import FakeMetricSource  # noqa: E402
from log_agent.source import FakeLogSource  # noqa: E402
from conftest import T0  # noqa: E402

SVC = "ts-order-service"


def test_encode_pads_front_and_maps_unknown_to_zero():
    x = encode(["T0001", "T9999", "T0002"], {"T0001": 1, "T0002": 2})
    assert x.shape == (SEQ,) and list(x[-3:]) == [1, 0, 2] and not x[:-3].any()


async def test_log_agent_sends_prediction_from_cnn(tmp_path, rca, rca_transport, clock):
    model = LogCNN(2)
    torch.nn.init.constant_(model.out[1].bias, 10.0)           # 확률 ≈ 1 이 나오게 (send_floor 0.5 위)
    path = tmp_path / "log_cnn.pt"
    torch.save({"state": model.state_dict(), "vocab": {"T0001": 1, "T0002": 2}, "threshold": 0.9,
                "drain_state": None}, path)
    source = FakeLogSource()
    for i in range(120):                                       # 지난 2분, 초당 1줄
        source.add(SVC, T0 - timedelta(seconds=120 - i), f"INFO Order {i} created for user {i}")
    agent = LogAgent(source, rca, ids=IdGen("log"), predictor=CnnLogPredictor(path), clock=clock)
    await agent.ingest(SVC)
    tids, rate = agent.history(SVC, T0)
    assert len(tids) == 120 and rate == 1.0                    # 평소 기록이 없으면 평소와 같다고 봄
    for i in range(60):                                        # 25~15분 전: 분당 6줄 = 평소
        source.add(SVC, T0 - timedelta(minutes=25) + timedelta(seconds=10 * i), f"INFO Order {i} created for user {i}")
    agent = LogAgent(source, rca, ids=IdGen("log"), predictor=CnnLogPredictor(path), clock=clock)
    await agent.ingest(SVC)
    assert agent.history(SVC, T0)[1] == 10.0                   # 최근 60초 60줄 / 평소 분당 6줄
    card = await agent.predict(SVC)
    assert card["horizon_min"] == 5 and card["context"]["model_ver"] == "cnn-re2-v1"
    assert 0 <= card["probability"] <= 1 and rca_transport.cards("report_evidence")


async def test_log_cnn_below_threshold_sends_nothing(tmp_path, rca, clock):
    path = tmp_path / "log_cnn.pt"
    torch.save({"state": LogCNN(1).state_dict(), "vocab": {"T0001": 1}, "threshold": 1.01}, path)
    source = FakeLogSource()
    source.add(SVC, T0 - timedelta(seconds=5), "INFO hello 1")
    agent = LogAgent(source, rca, ids=IdGen("log"), predictor=CnnLogPredictor(path), clock=clock)
    await agent.ingest(SVC)
    assert await agent.predict(SVC) is None


def test_log_server_seeds_drain_state_from_model(tmp_path, monkeypatch):
    from log_agent import server
    path = tmp_path / "log_cnn.pt"
    torch.save({"state": LogCNN(1).state_dict(), "vocab": {"T0001": 1}, "threshold": 0.5,
                "drain_state": b"not-a-real-state"}, path)
    monkeypatch.setenv("LOG_MODEL", str(path))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("METRIC_MCP_URL", "")
    monkeypatch.setenv("TRACE_MCP_URL", "")
    with pytest.raises(Exception):                             # 가짜 상태라 Drain3 가 읽다 실패 — 씨앗 파일을 썼다는 뜻
        server.build_agent()
    assert (tmp_path / "data" / "drain3_state.bin").read_bytes() == b"not-a-real-state"


def test_normalize_is_unit_free():
    rng = np.random.default_rng(0)
    ms = rng.uniform(100, 300, (1, CTX))
    assert np.allclose(normalize(ms)[0], normalize(ms / 1000)[0], atol=1e-4)    # ms 든 s 든 같은 입력


def test_breach_probability():
    assert breach_probability(np.array([0.0, 3.0]), 1.0, 1.0) > 0.95          # 예측 최고가 기준보다 2σ 위
    assert breach_probability(np.array([0.0, -1.0]), 2.0, 1.0) < 0.05
    assert breach_probability(np.array([1.0]), 1.0, 1.0) == pytest.approx(0.5)


async def test_metric_agent_predicts_with_patchtst(tmp_path, rca, rca_transport, clock):
    torch.manual_seed(0)
    path = tmp_path / "metric.pt"
    torch.save({"state": PatchTST().state_dict(), "sigma": {"latency-90": 1.0}}, path)
    source = FakeMetricSource()
    source.inject(SVC, "latency_spike", T0 - timedelta(minutes=30))           # p99 900ms, 기준 500ms 훨씬 위
    agent = MetricAgent(source, rca, ids=IdGen("metric"), clock=clock)
    agent.predictor = PatchTSTPredictor(path, source, agent.policy)
    (pred,) = await agent.predictor.predict(SVC, T0)
    assert pred.horizon_min == HOR * 10 // 60 and pred.model_ver == "patchtst-re2-v1" and 0 <= pred.probability <= 1
    cards = await agent.predict(SVC)
    assert all(c["context"]["model_ver"] == "patchtst-re2-v1" for c in cards)


async def test_metric_worker01_checkpoint_predicts_p99_and_mem(tmp_path, rca, clock):
    torch.manual_seed(0)
    path = tmp_path / "metric.pt"
    torch.save({"state": PatchTST().state_dict(), "step_s": 30, "model_ver": "patchtst-worker01-v1",
                "sigma": {"workload": 1.0, "latency-99": 1.0, "cpu": 1.0, "mem": 0.1}, "p99_thr_s": {SVC: 0.778}}, path)
    source = FakeMetricSource()
    source.inject(SVC, "memory_leak", T0 - timedelta(minutes=40))
    agent = MetricAgent(source, rca, ids=IdGen("metric"), clock=clock)
    pred = PatchTSTPredictor(path, source, agent.policy)
    assert pred.p99_thr_ms[SVC] == pytest.approx(778)
    p99, mem = await pred.predict(SVC, T0)
    assert (p99.metric, mem.metric) == ("p99_ms", "mem_mib")
    assert p99.horizon_min == mem.horizon_min == 15 and mem.model_ver == "patchtst-worker01-v1"


def test_metric_fourier_checkpoint_adds_fourier_extrapolation(tmp_path):
    from metric_agent.forecast import fourier
    torch.manual_seed(0)
    net = PatchTST().eval()
    path = tmp_path / "metric.pt"
    torch.save({"state": net.state_dict(), "step_s": 30, "fourier": True, "sigma": {"latency-99": 1.0}}, path)
    pred = PatchTSTPredictor(path, FakeMetricSource(), {})
    z = torch.randn(2, CTX)
    fit = fourier(z)
    with torch.no_grad():
        assert torch.allclose(pred.forward(z), fit[:, CTX:] + net(z - fit[:, :CTX]))
