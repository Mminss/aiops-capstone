"""Metric 예측 모델 비교: 지난 10분 → 다음 5분 (10초 간격, 60 → 30칸). RCAEval RE2 simple_metrics.csv.

    python ml/train_metric_forecast.py <RE2-TT 폴더> [--epochs 10] [--out 모델 폴더]

변수: 서비스별 요청 수(workload) · p90 지연(latency-90, p99 대신) · CPU · 메모리. 에러율은 4개 서비스에만 있어 뺀다.
창마다 문맥 평균·표준편차로 정규화(RevIN 방식) → 서비스·변수가 달라도 한 모델로 학습 (PatchTST 는 채널 독립).
비교: ① 마지막 값 유지 ② 푸리에 외삽(문맥의 상위 K 주파수를 미래로 연장) ③ PatchTST ④ 푸리에 + PatchTST(잔차만 학습)
분할: 케이스를 주입 시각 순으로 60/20/20. 점수: 정규화 공간 MAE·MSE, 전체 / 미래 5분 안에 장애 주입이 든 창만.
"""
import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd
import torch
from torch import nn

VARS = ["workload", "latency-90", "cpu", "mem"]
STEP_S, CTX, HOR, TOPK = 10, 60, 30, 3


def load(root: Path):
    cases = sorted(root.glob("*/*/inject_time.txt"))
    common = None
    for f in cases:
        cols = set(pd.read_csv(f.parent / "simple_metrics.csv", nrows=0).columns)
        common = cols if common is None else common & cols
    services = sorted(c.rsplit("_", 1)[0] for c in common if c.endswith("_latency-90"))
    cols = [f"{s}_{v}" for s in services for v in VARS if f"{s}_{v}" in common]
    meta, series = [], []
    for f in cases:
        inj = int(f.read_text().strip())
        d = pd.read_csv(f.parent / "simple_metrics.csv", usecols=["time"] + cols)
        d = d.groupby((d.time - d.time.iloc[0]) // STEP_S).mean().interpolate(limit_direction="both")
        for c in cols:
            series.append(d[c].to_numpy(np.float32))
            meta.append({"case": f"{f.parent.parent.name}_{f.parent.name}", "inject_s": inj,
                         "t0": int(d.time.iloc[0]), "col": c, "var": c.rsplit("_", 1)[1]})
    return pd.DataFrame(meta), series


def windows(meta, series):
    X, Y, info = [], [], []
    for i, (m, s) in enumerate(zip(meta.itertuples(), series)):
        for st in range(0, len(s) - CTX - HOR + 1):
            x, y = s[st:st + CTX], s[st + CTX:st + CTX + HOR]
            if np.isnan(x).any() or np.isnan(y).any():
                continue
            t_end = m.t0 + (st + CTX) * STEP_S            # 예측 시작 시각
            X.append(x)
            Y.append(y)
            info.append((i, m.case, m.var, t_end <= m.inject_s < t_end + HOR * STEP_S))
    info = pd.DataFrame(info, columns=["series", "case", "var", "inject_in_horizon"])
    return np.stack(X), np.stack(Y), info


def normalize(X, Y):
    """log1p 뒤 문맥 평균·표준편차로. 표준편차 하한 0.05(로그 공간 ≈ 5%): 평평하던 값이 튀면 수천 배로 커지는 것 방지.
    MAE 1.0 ≈ 문맥 변동폭(최소 5%)만큼 틀림."""
    X, Y = np.log1p(np.maximum(X, 0)), np.log1p(np.maximum(Y, 0))
    mu, sd = X.mean(1, keepdims=True), np.maximum(X.std(1, keepdims=True), 0.05)
    return (X - mu) / sd, (Y - mu) / sd


def fourier(x: torch.Tensor, k: int = TOPK, total: int = CTX + HOR) -> torch.Tensor:
    """문맥 x [B, CTX]의 상위 k 주파수(직류 제외)로 0..total-1 구간을 다시 그린다 (주기 연장 = 외삽)."""
    n = x.shape[1]
    f = torch.fft.rfft(x, dim=1)
    amp = f.abs()
    amp[:, 0] = 0
    idx = amp.topk(k, dim=1).indices                              # [B, k]
    t = torch.arange(total, device=x.device, dtype=x.dtype)
    freq = idx.to(x.dtype) / n                                    # 칸당 주기 수
    coef = torch.gather(f, 1, idx) * 2 / n
    coef = torch.where(idx * 2 == n, coef / 2, coef)              # 나이퀴스트 성분은 두 배 하지 않음
    phase = 2 * torch.pi * freq.unsqueeze(2) * t                  # [B, k, total]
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
        self.enc = nn.TransformerEncoder(layer, layers)
        self.head = nn.Sequential(nn.Flatten(), nn.Dropout(0.1), nn.Linear(n * d, HOR))

    def forward(self, x):
        p = x.unfold(1, self.patch, self.stride)                  # [B, n, patch]
        return self.head(self.enc(self.embed(p) + self.pos))


def score(name, P, Y, info):
    err = P - Y
    out = {"model": name, "mae": round(float(np.abs(err).mean()), 4), "mse": round(float((err ** 2).mean()), 4)}
    m = info.inject_in_horizon.to_numpy()
    out["mae_inject_in_horizon"] = round(float(np.abs(err[m]).mean()), 4)
    out["mae_by_var"] = {v: round(float(np.abs(err[(info["var"] == v).to_numpy()]).mean()), 4) for v in VARS}
    print(json.dumps(out, ensure_ascii=False), flush=True)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("root", type=Path)
    ap.add_argument("--epochs", type=int, default=10)
    ap.add_argument("--out", type=Path, default=None)
    a = ap.parse_args()
    torch.manual_seed(0)
    meta, series = load(a.root)
    X, Y, info = windows(meta, series)
    X, Y = normalize(X, Y)
    order = meta.drop_duplicates("case").sort_values("inject_s").case.tolist()
    rank = info.case.map({c: i for i, c in enumerate(order)}).to_numpy()
    n = len(order)
    tr, va, te = rank < int(n * .6), (rank >= int(n * .6)) & (rank < int(n * .8)), rank >= int(n * .8)
    print(f"windows {len(X)} (train {tr.sum()}, val {va.sum()}, test {te.sum()}), 열 {meta.col.nunique()}", flush=True)

    dev = "cuda" if torch.cuda.is_available() else "cpu"
    Xt, Yt = torch.tensor(X), torch.tensor(Y)
    ite = info[te].reset_index(drop=True)
    results = [score("naive_last", np.repeat(X[te][:, -1:], HOR, 1), Y[te], ite),
               score("fourier_extrapolation", fourier(Xt[te])[:, CTX:].numpy(), Y[te], ite)]

    def run(name, use_fourier):
        torch.manual_seed(0)
        model = PatchTST().to(dev)
        opt = torch.optim.AdamW(model.parameters(), lr=1e-3, weight_decay=1e-4)

        def fwd(x):
            if not use_fourier:
                return model(x)
            fit = fourier(x)
            return fit[:, CTX:] + model(x - fit[:, :CTX])            # 계절성은 푸리에가, 나머지는 PatchTST 가

        def predict(mask):
            model.eval()
            with torch.no_grad():
                Xm = Xt[mask]
                return torch.cat([fwd(Xm[i:i + 4096].to(dev)).cpu() for i in range(0, len(Xm), 4096)]).numpy()

        best, best_state, idx = 1e9, None, np.flatnonzero(tr)
        for ep in range(a.epochs):
            model.train()
            np.random.default_rng(ep).shuffle(idx)
            for i in range(0, len(idx), 512):
                b = idx[i:i + 512]
                loss = nn.functional.mse_loss(fwd(Xt[b].to(dev)), Yt[b].to(dev))
                opt.zero_grad()
                loss.backward()
                opt.step()
            v = float(np.abs(predict(va) - Y[va]).mean())
            print(f"{name} epoch {ep + 1} val MAE {v:.4f}", flush=True)
            if v < best:
                best, best_state = v, {k: t.clone() for k, t in model.state_dict().items()}
        model.load_state_dict(best_state)
        if a.out:
            a.out.mkdir(parents=True, exist_ok=True)
            torch.save({"state": best_state, "ctx": CTX, "hor": HOR, "step_s": STEP_S, "fourier": use_fourier,
                        "topk": TOPK, "vars": VARS}, a.out / f"metric_{name}.pt")
        return score(name, predict(te), Y[te], ite)

    results.append(run("patchtst", False))
    results.append(run("patchtst_fourier", True))
    if a.out:
        (a.out / "metric_results.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
