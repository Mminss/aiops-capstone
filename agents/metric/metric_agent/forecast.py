"""Metric 예측 모델 (PatchTST). 학습: ml/train_metric_forecast.py, 운영: PatchTSTPredictor (METRIC_MODEL 환경 변수).

torch 가 필요하다 (pip install -e ".[ml]"). 고정 확률(FixedPredictor)만 쓸 땐 import 하지 않는다.

    지난 60칸 → 다음 30칸 예측 → 그 안에 기준을 넘을 확률. 칸 간격은 체크포인트 step_s (없으면 10초).
    worker01 모델 (ml/train_metric_worker01.py): 30초 × 60칸 = 30분 → 15분, p99 (서비스별 기준) + mem (limit 90%).
    RE2 모델 (ml/train_metric_forecast.py): 10초 → 5분, p99 (normal.max_p99_ms) 만.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta

import numpy as np
import torch
from torch import nn

CTX, HOR, STEP_S, TOPK = 60, 30, 10, 3
SD_FLOOR = 0.05   # 로그 공간 표준편차 하한 (≈5%). 평평하던 값이 튀면 정규화 값이 수천 배로 커지는 것 방지
Z_CLIP = 10.0     # 학습 정답 상한 — 문맥이 0 근처였다가 튀는 창이 손실을 독차지하지 않게
MODEL_VER = "patchtst-re2-v1"   # 체크포인트에 model_ver 가 없을 때
MEM_LIMIT_MIB = 1024            # worker01 학습 때 limit 1Gi. 운영은 promql mem_limit_mib 로 읽고, 못 읽을 때만 이 값


def normalize(X: np.ndarray):
    """단위와 무관한 정규화: log(x + 문맥 평균의 1%) → 문맥 평균·표준편차.
    ms 든 s 든, MiB 든 byte 든 같은 값이 나온다 (학습 RE2 와 운영 Prometheus 단위가 달라도 됨). → (z, (off, mu, sd))"""
    X = np.maximum(np.asarray(X, np.float64), 0)
    off = 0.01 * X.mean(1, keepdims=True) + 1e-9
    lx = np.log(X + off)
    mu, sd = lx.mean(1, keepdims=True), np.maximum(lx.std(1, keepdims=True), SD_FLOOR)
    return ((lx - mu) / sd).astype(np.float32), (off, mu, sd)


def to_z(Y: np.ndarray, stats) -> np.ndarray:
    off, mu, sd = stats
    return ((np.log(np.maximum(np.asarray(Y, np.float64), 0) + off) - mu) / sd).astype(np.float32)


def from_z(Z: np.ndarray, stats) -> np.ndarray:
    off, mu, sd = stats
    return np.exp(np.asarray(Z, np.float64) * sd + mu) - off


def fourier(x: torch.Tensor, k: int = TOPK, total: int = CTX + HOR) -> torch.Tensor:
    """문맥 x [B, CTX]의 상위 k 주파수(직류 제외)로 0..total-1 구간을 다시 그린다 (주기 연장 = 외삽)."""
    n = x.shape[1]
    f = torch.fft.rfft(x, dim=1)
    amp = f.abs()
    amp[:, 0] = 0
    idx = amp.topk(k, dim=1).indices
    t = torch.arange(total, device=x.device, dtype=x.dtype)
    coef = torch.gather(f, 1, idx) * 2 / n
    coef = torch.where(idx * 2 == n, coef / 2, coef)              # 나이퀴스트 성분은 두 배 하지 않음
    phase = 2 * torch.pi * (idx.to(x.dtype) / n).unsqueeze(2) * t
    wave = (coef.real.unsqueeze(2) * torch.cos(phase) - coef.imag.unsqueeze(2) * torch.sin(phase)).sum(1)
    return wave + x.mean(1, keepdim=True)


class PatchTST(nn.Module):
    """채널 독립 PatchTST (최소판): 문맥을 길이 10·간격 5 패치로 잘라 Transformer 인코더 → 평탄화 → 30칸."""

    def __init__(self, patch=10, stride=5, d=64, heads=4, layers=2):
        super().__init__()
        self.patch, self.stride = patch, stride
        n = (CTX - patch) // stride + 1
        self.embed = nn.Linear(patch, d)
        self.pos = nn.Parameter(torch.zeros(1, n, d))
        layer = nn.TransformerEncoderLayer(d, heads, 4 * d, dropout=0.1, batch_first=True, norm_first=True)
        self.enc = nn.TransformerEncoder(layer, layers, enable_nested_tensor=False)
        self.head = nn.Sequential(nn.Flatten(), nn.Dropout(0.1), nn.Linear(n * d, HOR))

    def forward(self, x):
        p = x.unfold(1, self.patch, self.stride)                  # [B, n, patch]
        return self.head(self.enc(self.embed(p) + self.pos))


def breach_probability(z_pred: np.ndarray, z_thr: float, sigma: float) -> float:
    """예측 경로 중 가장 높은 값이 기준을 넘을 확률. 잔차를 정규분포 N(0, sigma) 로 본다 (sigma = 검증셋 잔차 표준편차)."""
    gap = (float(np.max(z_pred)) - z_thr) / max(sigma, 1e-6)
    return 0.5 * (1 + math.erf(gap / math.sqrt(2)))


class PatchTSTPredictor:
    """MetricAgent.predictor 자리에 FixedPredictor 대신 넣는다. predict(service, at) → [Prediction] (p99, 학습했으면 mem)."""

    def __init__(self, path, source, policy):
        ck = torch.load(path, map_location="cpu", weights_only=False)
        self.model = PatchTST()
        self.model.load_state_dict(ck["state"])
        self.model.eval()
        self.step_s = int(ck.get("step_s", STEP_S))
        self.model_ver = ck.get("model_ver", MODEL_VER)
        self.sigma = ck["sigma"]
        self.p99_thr_ms = {s: v * 1000 for s, v in ck.get("p99_thr_s", {}).items()}
        self.fourier = bool(ck.get("fourier", False))   # 학습 때처럼 푸리에 외삽 + PatchTST(잔차)
        self.source, self.policy = source, policy

    async def predict(self, service: str, at: datetime):
        from .agent import Prediction, recovering                 # 순환 import 방지
        default_p99 = float(self.policy["normal"]["max_p99_ms"])
        targets = [("p99_ms", self.p99_thr_ms.get(service, default_p99), self.sigma.get("latency-99", self.sigma.get("latency-90")))]
        if "mem" in self.sigma:
            try:   # 실제 limit (A3 로 올리면 기준도 올라감). 못 읽으면 학습 때 limit
                limit = await self.source.instant(service, "mem_limit_mib", 60, at) or MEM_LIMIT_MIB
            except Exception:
                limit = MEM_LIMIT_MIB
            targets.append(("mem_mib", 0.9 * limit, self.sigma["mem"]))
        out = []
        for metric, thr, sigma in targets:
            x = await self.source.series(service, metric, at - timedelta(seconds=CTX * self.step_s), at, self.step_s)
            x = _fill(x[-CTX:])
            if x is None:
                continue
            z, stats = normalize(x[None])
            zp = self.forward(torch.from_numpy(z)).numpy()[0]
            prob = breach_probability(zp, float(to_z(np.array([[thr]]), stats)[0, 0]), float(sigma))
            out.append(Prediction(HOR * self.step_s // 60, round(prob, 3), self.model_ver, metric,
                                  recovering([float(v) for v in x], thr)))
        return out


    @torch.no_grad()
    def forward(self, z: torch.Tensor) -> torch.Tensor:
        """학습(ml/train_metric_worker01.make_fwd)과 같은 계산. [B, CTX] → [B, HOR]"""
        if not self.fourier:
            return self.model(z)
        fit = fourier(z)
        return fit[:, CTX:] + self.model(z - fit[:, :CTX])


def _fill(values) -> np.ndarray | None:
    """빈칸(None)은 앞 값으로. 칸이 모자라거나 절반 넘게 비면 None (예측 안 함)."""
    if len(values) < CTX or sum(v is None for v in values) > CTX // 2:
        return None
    out, last = [], next((v for v in values if v is not None), None)
    for v in values:
        last = v if v is not None else last
        out.append(last)
    return np.array(out, np.float32)
