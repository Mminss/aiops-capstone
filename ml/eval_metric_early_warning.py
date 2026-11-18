"""Metric 예측을 조기 경보로 쓰면 지연 이상을 얼마나 먼저 알 수 있나 (RE2-TT, 장애 대상 서비스 p90).

    python ml/eval_metric_early_warning.py <RE2-TT 폴더> <metric_patchtst.pt>

케이스마다 기준 = max(주입 전 p90 중앙값 × 2, 주입 전 30초 평균의 99% 분위 × 1.2) (평소 대비 기준 — Train-Ticket 은 절대 500ms 가 안 맞음).
실제 이상 시각 = 주입 뒤 30초 평균이 처음 기준을 넘은 때.
① 현재값 경보: 지금 30초 평균 > 기준  ② 예측 경보: PatchTST 5분 예측이 기준을 넘을 확률 ≥ θ (θ 는 검증 케이스에서 오경보 ≤ 10% 안 최대 감지)
점수: 이상이 난 케이스 중 경보한 수 · 이상보다 먼저 울린 수 · 앞선 시간(중앙) · 오경보(주입 전에 울림) 케이스 수.
"""
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import torch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agents" / "metric"))
from metric_agent.forecast import CTX, STEP_S, PatchTST, breach_probability, normalize, to_z  # noqa: E402

ROLL = 3   # 10초 × 3 = 30초 평균


def cases(root: Path):
    out = []
    for f in sorted(root.glob("*/*/inject_time.txt")):
        svc = f.parent.parent.name.rsplit("_", 1)[0]
        col = f"{svc}_latency-90"
        d = pd.read_csv(f.parent / "simple_metrics.csv", usecols=lambda c: c in ("time", col))
        if col not in d:
            continue
        d = d.groupby((d.time - d.time.iloc[0]) // STEP_S).agg({"time": "first", col: "mean"}).interpolate(limit_direction="both")
        inj = int(f.read_text().strip())
        x = d[col].to_numpy(np.float64)
        t = d.time.to_numpy()
        pre = pd.Series(x[t < inj])
        thr = max(2 * pre.median(), 1.2 * pre.rolling(ROLL).mean().quantile(0.99))
        out.append({"case": f"{f.parent.parent.name}_{f.parent.name}", "fault": f.parent.parent.name.rsplit("_", 1)[1],
                    "inject": inj, "t": t, "x": x, "thr": thr})
    return sorted(out, key=lambda c: c["inject"])


def first(t, mask):
    idx = np.flatnonzero(mask)
    return int(t[idx[0]]) if len(idx) else None


def main():
    root, ckpt = Path(sys.argv[1]), sys.argv[2]
    ck = torch.load(ckpt, map_location="cpu", weights_only=False)
    model = PatchTST()
    model.load_state_dict(ck["state"])
    model.eval()
    sigma = float(ck["sigma"]["latency-90"])
    cs = cases(root)
    for c in cs:                                   # 문맥 60칸이 차는 시점부터 매 칸 예측 확률
        x, steps = c["x"], range(CTX, len(c["x"]) + 1)
        ctx = np.stack([x[s - CTX:s] for s in steps])
        z, stats = normalize(ctx)
        with torch.no_grad():
            zp = model(torch.from_numpy(z)).numpy()
        zthr = to_z(np.full((len(ctx), 1), c["thr"]), stats)[:, 0]
        c["tp"] = c["t"][CTX - 1:]                 # 예측 시각 = 문맥 마지막 칸
        c["prob"] = np.array([breach_probability(zp[i], zthr[i], sigma) for i in range(len(ctx))])
        c["now"] = pd.Series(x).rolling(ROLL).mean().to_numpy()[CTX - 1:] > c["thr"]
        c["event"] = first(c["tp"], (c["tp"] >= c["inject"]) & c["now"])

    def score(group, alarm_of):
        hit = early = fa = 0
        leads = []
        events = sum(c["event"] is not None for c in group)
        for c in group:
            a = alarm_of(c)
            if a is not None and a < c["inject"]:
                fa += 1
                continue
            if c["event"] is None or a is None:
                continue
            hit += 1
            if a < c["event"]:
                early += 1
            leads.append((c["event"] - a) / 60)
        return {"cases": len(group), "anomaly_cases": events, "alarmed": hit, "before_anomaly": early,
                "median_lead_min": round(float(np.median(leads)), 2) if leads else None, "max_lead_min": round(max(leads), 2) if leads else None, "false_alarm_cases": fa}

    n = len(cs)
    val, test = cs[int(n * .6):int(n * .8)], cs[int(n * .8):]
    best = None
    for th in np.round(np.arange(0.1, 1.0, 0.02), 2):
        s = score(val, lambda c: first(c["tp"], c["prob"] >= th))
        key = (s["false_alarm_cases"] <= 0.1 * len(val), s["before_anomaly"], s["alarmed"], -s["false_alarm_cases"])
        if best is None or key > best[0]:
            best = (key, float(th))
    th = best[1]
    print("current_value  ", score(test, lambda c: first(c["tp"], c["now"])))
    print(f"forecast θ={th:.2f}", score(test, lambda c: first(c["tp"], c["prob"] >= th)))


if __name__ == "__main__":
    main()
