"""Log 조기 감지 모델 (CNN + Logkey2vec). 학습: ml/train_log_cnn.py, 운영: CnnLogPredictor (LOG_MODEL 환경 변수).

torch 가 필요하다 (pip install -e ".[ml]"). 고정 확률(FixedLogPredictor)만 쓸 땐 import 하지 않는다.

    서비스의 최근 10분 안 템플릿 번호 256개 + 로그 양(최근 60초 / 평소) → "장애 진행 중" 확률
"""
from __future__ import annotations

import math
from datetime import datetime

import numpy as np
import torch
from torch import nn

SEQ, WIN_S = 256, 600
TRAIN_STEP_S, PREDICT_EVERY_S = 10, 60   # 학습 창 간격 · 운영 예측 주기 (log_agent.server PREDICT_INTERVAL_S)
HORIZON_MIN = 5          # RE2 로는 5~15분 앞 예측을 학습할 수 없어 조기 감지로 학습 (ml 문서 참고). 카드 형식은 그대로
MODEL_VER = "cnn-re2-v1"


class LogCNN(nn.Module):
    def __init__(self, vocab_size: int, dim: int = 32, ch: int = 64):
        super().__init__()
        self.emb = nn.Embedding(vocab_size + 1, dim, padding_idx=0)           # Logkey2vec (0 = 빈칸·모르는 템플릿)
        self.convs = nn.ModuleList(nn.Conv1d(dim, ch, k) for k in (3, 4, 5))
        self.out = nn.Sequential(nn.Dropout(0.3), nn.Linear(3 * ch + 1, 1))

    def forward(self, x, rate):
        h = self.emb(x).transpose(1, 2)
        h = torch.cat([conv(h).relu().amax(dim=2) for conv in self.convs] + [rate.unsqueeze(1)], dim=1)
        return self.out(h).squeeze(1)


def encode(tids: list[str], vocab: dict[str, int]) -> np.ndarray:
    """템플릿 번호 → 모델 입력 번호, 앞을 0으로 채워 SEQ 칸. 학습 때 없던 템플릿은 0."""
    ids = np.array([vocab.get(t, 0) for t in tids[-SEQ:]], np.int64)
    return np.pad(ids, (SEQ - len(ids), 0))


class CnnLogPredictor:
    """LogAgent.predictor 자리에 FixedLogPredictor 대신 넣는다.
    predict(service, at, history) → (horizon_min, probability) | None. 확률이 모델 임계값보다 낮으면 None."""

    model_ver = MODEL_VER

    def __init__(self, path):
        ck = torch.load(path, map_location="cpu", weights_only=False)
        self.vocab: dict[str, int] = ck["vocab"]
        self.threshold: float = float(ck["threshold"])
        self.drain_state: bytes | None = ck.get("drain_state")   # 학습 때 Drain3 상태 — 운영 템플릿 번호를 학습과 맞춤
        # 학습 때 경보 조건 "10초 창 k번 연속" → 운영은 1분마다 보므로 ceil(k×10/60)번 연속
        self.need = max(1, math.ceil(int(ck.get("consecutive", 1)) * TRAIN_STEP_S / PREDICT_EVERY_S))
        self._streak: dict[str, int] = {}
        self.model = LogCNN(len(self.vocab))
        self.model.load_state_dict(ck["state"])
        self.model.eval()

    def probability(self, tids: list[str], rate: float) -> float:
        with torch.no_grad():
            x = torch.from_numpy(encode(tids, self.vocab))[None]
            return float(torch.sigmoid(self.model(x, torch.tensor([np.log1p(rate)], dtype=torch.float32)))[0])

    async def predict(self, service: str, at: datetime, history: tuple[list[str], float] | None = None):
        if not history or not history[0]:
            return None
        prob = self.probability(*history)
        self._streak[service] = self._streak.get(service, 0) + 1 if prob >= self.threshold else 0
        return (HORIZON_MIN, round(prob, 3)) if self._streak[service] >= self.need else None
