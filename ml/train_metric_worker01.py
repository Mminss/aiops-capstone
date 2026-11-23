"""Metric 예측 모델: worker01 캠페인 데이터, 30초 간격 지난 30분 → 다음 15분 (60 → 30칸).

    python ml/train_metric_worker01.py <worker01 데이터 폴더> [--epochs 15] [--out 모델 폴더]

데이터: run 폴더마다 simple_metrics.csv (5초) — 정상 전용 1개 + 장애 run (inject_time.txt 있음). v2 = 11-20·11-23 캠페인 장애 run 12개. 1508 같은 시험 run 은 --skip.
변수: 서비스별 workload · latency-99 · cpu · mem. 정규화는 운영과 같은 metric_agent.forecast.normalize.
평가 (장애 run 하나씩 빼기): 뺀 run 은 학습에 안 쓰고,
  - 대상 서비스의 p99 / mem 이 기준을 넘는 첫 시각(사건)을 예측 경보가 얼마나 먼저 울렸나 (앞선 분)
  - 그 run 의 장애 전 60분에 울린 경보 = 오경보
  기준: p99 = max(500ms, 정상 run 에서 그 서비스 30초 p99 의 99.5% 분위 × 1.2), mem = limit(1Gi) × 0.9.
마지막에 전체 run 으로 다시 학습해 --out 에 저장 (운영 METRIC_MODEL).
"""
import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import torch
from torch import nn

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agents" / "metric"))
from metric_agent.forecast import CTX, HOR, TOPK, Z_CLIP, PatchTST, breach_probability, fourier, normalize, to_z  # noqa: E402

STEP_S = 30
VARS = ["workload", "latency-99", "cpu", "mem"]
LIMIT = 1024 * 2**20           # 대상 5개 서비스 memory limit 1Gi
THETAS = [0.3, 0.5, 0.6, 0.8]  # 0.3 = 전송 하한, 0.6 = 단계 판정 확률 (common/policy.yaml)


def load_runs(root: Path, skip: list[str]):
    runs = []
    for d in sorted(p for p in root.iterdir() if (p / "simple_metrics.csv").exists()):
        if any(d.name.startswith(s) for s in skip):
            continue
        df = pd.read_csv(d / "simple_metrics.csv")
        df = df.groupby((df.time - df.time.iloc[0]) // STEP_S).mean()
        df = df.interpolate(limit=4, limit_direction="both")
        meta = json.loads((d / "meta.json").read_text())
        inj = d / "inject_time.txt"
        runs.append({"name": d.name, "df": df, "svc": meta.get("svc"), "fault": meta.get("fault"),
                     "inject": int(inj.read_text()) if inj.exists() else None})
    return runs


def series_of(run):
    df = run["df"]
    return [(c, c.rsplit("_", 1)[1], df[c].to_numpy(np.float32)) for c in df.columns
            if c != "time" and c.rsplit("_", 1)[-1] in VARS and df[c].notna().sum() > CTX + HOR]


def windows(runs):
    X, Y, V = [], [], []
    for r in runs:
        for _, var, s in series_of(r):
            for st in range(0, len(s) - CTX - HOR + 1):
                w = s[st:st + CTX + HOR]
                if np.isnan(w).any():
                    continue
                X.append(w[:CTX])
                Y.append(w[CTX:])
                V.append(var)
    X, Y = np.stack(X), np.stack(Y)
    Z, stats = normalize(X)
    return Z, np.clip(to_z(Y, stats), -Z_CLIP, Z_CLIP), np.array(V)


def train(X, Y, V, use_fourier, epochs, dev, seed=0):
    torch.manual_seed(seed)
    rng = np.random.default_rng(seed)
    idx = rng.permutation(len(X))
    va, tr = idx[:len(X) // 10], idx[len(X) // 10:]
    Xt, Yt = torch.tensor(X), torch.tensor(Y)
    model = PatchTST().to(dev)
    opt = torch.optim.AdamW(model.parameters(), lr=1e-3, weight_decay=1e-4)
    fwd = make_fwd(model, use_fourier)

    def predict(ix):
        model.eval()
        with torch.no_grad():
            return torch.cat([fwd(Xt[ix[i:i + 4096]].to(dev)).cpu() for i in range(0, len(ix), 4096)]).numpy()

    best, state = 1e9, None
    for ep in range(epochs):
        model.train()
        rng.shuffle(tr)
        for i in range(0, len(tr), 512):
            b = tr[i:i + 512]
            loss = nn.functional.mse_loss(fwd(Xt[b].to(dev)), Yt[b].to(dev))
            opt.zero_grad()
            loss.backward()
            opt.step()
        v = float(np.abs(predict(va) - Y[va]).mean())
        if v < best:
            best, state = v, {k: t.clone() for k, t in model.state_dict().items()}
    model.load_state_dict(state)
    res = Y[va] - predict(va)
    sigma = {v: round(float(res[V[va] == v].std()), 4) for v in VARS}
    return model, sigma, best


def make_fwd(model, use_fourier):
    def fwd(x):
        if not use_fourier:
            return model(x)
        fit = fourier(x)
        return fit[:, CTX:] + model(x - fit[:, :CTX])   # 계절성은 푸리에, 나머지는 PatchTST
    return fwd


def thresholds(normal_run):
    """서비스별 p99 기준 (초). 정상 run 의 30초 p99 99.5% 분위 × 1.2, 최소 500ms."""
    df = normal_run["df"]
    return {c.rsplit("_", 1)[0]: max(0.5, 1.2 * float(df[c].quantile(0.995)))
            for c in df.columns if c.endswith("_latency-99") and df[c].notna().any()}


def probs(model, use_fourier, sigma, x, thr, var, dev):
    """매 칸(문맥 60칸이 찬 뒤) 15분 안에 thr 를 넘을 확률."""
    steps = range(CTX, len(x) + 1)
    ctx = np.stack([x[s - CTX:s] for s in steps])
    ok = ~np.isnan(ctx).any(1)
    out = np.full(len(ctx), np.nan)
    if not ok.any():
        return out
    z, stats = normalize(ctx[ok])
    fwd = make_fwd(model, use_fourier)
    model.eval()
    with torch.no_grad():
        zp = fwd(torch.from_numpy(z).to(dev)).cpu().numpy()
    zthr = to_z(np.full((ok.sum(), 1), thr), stats)[:, 0]
    out[ok] = [breach_probability(zp[i], zthr[i], sigma[var]) for i in range(len(zp))]
    return out


TARGETS = ["ts-order-service", "ts-auth-service", "ts-route-service", "ts-train-service", "ts-travel-service"]


def evaluate(run, model, use_fourier, sigma, p99_thr, dev):
    """대상 서비스 p99·mem: 사건 시각, θ 별 첫 경보 → 앞선 분.
    오경보: 장애 전 60분 동안 대상 5개 서비스 중 경보가 한 번이라도 울린 서비스 수 (θ 별)."""
    df, svc, inj = run["df"], run["svc"], run["inject"]
    t = df.time.to_numpy()
    tp = t[CTX - 1:]
    out = []
    for var in ("latency-99", "mem"):
        fa = {th: 0 for th in THETAS}
        row = {"run": run["name"], "var": var}
        for s in TARGETS:
            thr = p99_thr.get(s, 0.5) if var == "latency-99" else 0.9 * LIMIT
            x = df[f"{s}_{var}"].to_numpy(np.float64)
            p = probs(model, use_fourier, sigma, x, thr, var, dev)
            for th in THETAS:
                fa[th] += bool(((tp < inj) & (p >= th)).any())
            if s != svc:
                continue
            now = pd.Series(x).rolling(2).mean().to_numpy() > thr          # 1분 평균이 기준 초과
            ev = next((t[i] for i in range(len(t)) if t[i] >= inj and now[i]), None)
            row["thr"] = round(thr, 3) if var != "mem" else "0.9Gi"
            row["event_min_after_inject"] = None if ev is None else round((ev - inj) / 60, 1)
            for th in THETAS:
                first = next((tp[i] for i in range(len(tp)) if tp[i] >= inj and p[i] >= th), None)
                row[f"lead_θ{th}"] = None if ev is None or first is None else round((ev - first) / 60, 1)
        row["false_alarm_services"] = {f"θ{th}": n for th, n in fa.items()}
        out.append(row)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("root", type=Path)
    ap.add_argument("--skip", nargs="*", default=["20261120-1508"])
    ap.add_argument("--epochs", type=int, default=15)
    ap.add_argument("--out", type=Path, default=None)
    a = ap.parse_args()
    dev = "cuda" if torch.cuda.is_available() else "cpu"
    runs = load_runs(a.root, a.skip)
    normal = next(r for r in runs if r["inject"] is None)
    faults = [r for r in runs if r["inject"] is not None]
    p99_thr = thresholds(normal)
    print("p99 기준(초):", {s: round(v, 3) for s, v in p99_thr.items() if s in {r["svc"] for r in faults}}, flush=True)

    results = []
    for name, use_fourier in (("patchtst", False), ("patchtst_fourier", True)):
        for held in faults:
            X, Y, V = windows([r for r in runs if r is not held])
            model, sigma, val = train(X, Y, V, use_fourier, a.epochs, dev)
            # 같은 run 의 정답을 그대로 맞히는 naive 기준: 뺀 run 의 창에서 마지막 값 유지 MAE
            Xh, Yh, _ = windows([held])
            fwd = make_fwd(model, use_fourier)
            model.eval()
            with torch.no_grad():
                P = torch.cat([fwd(torch.tensor(Xh[i:i + 4096]).to(dev)).cpu() for i in range(0, len(Xh), 4096)]).numpy()
            mae = {"model": round(float(np.abs(P - Yh).mean()), 4),
                   "naive_last": round(float(np.abs(np.repeat(Xh[:, -1:], HOR, 1) - Yh).mean()), 4),
                   "fourier": round(float(np.abs(fourier(torch.tensor(Xh))[:, CTX:].numpy() - Yh).mean()), 4)}
            for row in evaluate(held, model, use_fourier, sigma, p99_thr, dev):
                row.update(model=name, held_out_mae=mae)
                print(json.dumps(row, ensure_ascii=False), flush=True)
                results.append(row)

    if a.out:
        a.out.mkdir(parents=True, exist_ok=True)
        (a.out / "metric_worker01_results.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
        for name, use_fourier in (("patchtst", False), ("patchtst_fourier", True)):
            X, Y, V = windows(runs)
            model, sigma, _ = train(X, Y, V, use_fourier, a.epochs, dev)
            torch.save({"state": {k: v.cpu() for k, v in model.state_dict().items()}, "ctx": CTX, "hor": HOR,
                        "step_s": STEP_S, "fourier": use_fourier, "topk": TOPK, "vars": VARS, "sigma": sigma,
                        "p99_thr_s": p99_thr, "model_ver": f"{name}-worker01-v2"}, a.out / f"metric_worker01_{name}.pt")
            print(f"saved {name} sigma {sigma}", flush=True)


if __name__ == "__main__":
    main()
