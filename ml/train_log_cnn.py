"""Log 조기 감지 모델: 템플릿 번호 시퀀스 → "장애 진행 중" 확률. CNN + Logkey2vec(학습되는 템플릿 임베딩).

    python ml/train_log_cnn.py <prep_logs 폴더> [--epochs 15]

데이터 (prep_re2_logs.py 출력): 케이스마다 24분, 12분에 장애 주입.
샘플: (케이스, 서비스, 시각 t) — t 는 10초 간격, 입력은 그 서비스의 t 이전 10분 안 최근 256개 템플릿 번호.
정답: t ≥ 주입 + 60초 → 1, t < 주입 → 0, 그 사이 60초는 애매해서 뺀다. 입력에 로그 양(최근 60초 / 평소)도 붙인다.
경보: 서비스마다 확률 ≥ 임계값이 k번 연속이면 울림. 임계값·k 는 검증셋에서 오경보 케이스 ≤ 10% 안에서 감지 최대로.
분할: 케이스를 주입 시각 순으로 60/20/20 (명세 "시간순").
비교 기준: 같은 256개의 템플릿 빈도 + 로그 양 + 로지스틱 회귀.

cases.csv 에 event_s(지표 사건 시각, prep_worker01_logs.py)가 있으면 지표 기준 정답:
  t ≥ max(주입, 사건 − --lead-min) → 1, t < 주입 → 0, 주입 뒤 ~ 그 시각(최소 60초)은 뺀다.
  사건이 없는 장애 run(기준을 안 넘음)은 주입 뒤도 0. 결과에 케이스별 "사건보다 몇 분 먼저 울렸나"를 붙인다.
"""
import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import torch
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, precision_recall_fscore_support
from torch import nn

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agents" / "log"))
from log_agent.model import SEQ, WIN_S, LogCNN  # noqa: E402   운영과 같은 모델 코드

STEP_S, GAP_S, MIN_RATE = 10, 60, 1.0   # MIN_RATE: 초당 1줄 이상 남기는 서비스만
NEVER = 4_000_000_000                   # prep_worker01_logs.NEVER


def label_start(c, lead_s):
    """정답이 1이 되는 시각. 지표 사건이 없는 장애 run 은 NEVER (주입 뒤도 0)."""
    if "event_s" not in c:
        return c.inject_s
    return NEVER if c.event_s >= NEVER else max(c.inject_s, c.event_s - lead_s)


def load(prep: Path, lead_s: int):
    cases = pd.read_csv(prep / "cases.csv").sort_values("inject_s").reset_index(drop=True)
    vocab = {t: i + 1 for i, t in enumerate(pd.read_csv(prep / "templates.csv").tid)}   # 0 = 빈칸
    samples = []   # (case_idx, service, t_s, label, seq)
    for ci, c in cases.iterrows():
        d = pd.read_parquet(prep / f"{c.case}.parquet", columns=["ts_ns", "service", "tid"])
        t0, t1 = d.ts_ns.min() // 10**9, d.ts_ns.max() // 10**9
        start = label_start(c, lead_s)
        skip_to = c.inject_s if start >= NEVER else max(start, c.inject_s + GAP_S)
        for svc, g in d.groupby("service", observed=True):
            if len(g) / (t1 - t0) < MIN_RATE:
                continue
            ts = g.ts_ns.to_numpy() // 10**9
            ids = g.tid.map(vocab).to_numpy(np.int64)
            base = max(np.searchsorted(ts, t0 + 120) / 2, 1.0)      # 케이스 앞 2분의 60초당 줄 수 (운영에선 지난 1시간)
            for t in range(t0 + 120, t1 + 1, STEP_S):
                if c.inject_s <= t < skip_to:
                    continue
                lo, hi = np.searchsorted(ts, t - WIN_S), np.searchsorted(ts, t)
                seq = ids[max(lo, hi - SEQ):hi]
                rate = np.log1p((hi - np.searchsorted(ts, t - 60)) / base)
                samples.append((ci, svc, t, int(t >= start), np.pad(seq, (SEQ - len(seq), 0)), rate))
    return cases, vocab, samples


def case_alarms(p, meta, th, k):
    """서비스마다 확률 ≥ th 가 k 번(10초 × k) 연속이면 경보. 케이스 경보 시각 = 서비스 중 가장 이른 것. {case_idx: t | None}"""
    m = meta.assign(hit=p >= th).sort_values(["case_idx", "service", "t"])
    run = m.groupby(["case_idx", "service"], observed=True).hit.transform(
        lambda h: h.groupby((~h).cumsum()).cumsum())
    fired = m[run >= k].groupby("case_idx").t.min()
    return {ci: fired.get(ci) for ci in meta.case_idx.unique()}


def case_scores(alarms, cases):
    false_alarm, delays = 0, {}
    for ci, t in alarms.items():
        inj = cases.inject_s[ci]
        if t is not None and t < inj:
            false_alarm += 1
            t = None                       # 주입 전에 울리면 그 케이스는 놓친 걸로 (경보 뒤 사람이 끔)
        delays[ci] = None if t is None else (t - inj) / 60
    return false_alarm, delays


def tune(p, meta, cases, max_false=0.1):
    """검증셋에서 (임계값, 연속 횟수) 고르기: 오경보 케이스 ≤ 10% 중 감지 케이스가 가장 많은 것, 같으면 빠른 것."""
    best = None
    for k in (1, 3, 6, 12):
        for th in np.round(np.arange(0.3, 0.99, 0.02), 2):
            fa, d = case_scores(case_alarms(p, meta, th, k), cases)
            found = [v for v in d.values() if v is not None]
            key = (fa <= max_false * len(d), len(found), -fa, -(np.median(found) if found else 99))
            if best is None or key > best[0]:
                best = (key, float(th), k)
    return best[1], best[2]


def report(name, y, p, th, k, meta, cases):
    prec, rec, f1, _ = precision_recall_fscore_support(y, p >= th, average="binary", zero_division=0)
    fa, d = case_scores(case_alarms(p, meta, th, k), cases)
    found = [v for v in d.values() if v is not None]
    by_fault = {}
    for ci, v in d.items():
        by_fault.setdefault(cases.fault[ci], []).append(v)
    res = {"model": name, "threshold": th, "consecutive": k,
           "window_precision": round(prec, 3), "window_recall": round(rec, 3), "pr_auc": round(average_precision_score(y, p), 3),
           "cases": len(d), "cases_detected": len(found), "cases_false_alarm": fa,
           "median_delay_min": round(float(np.median(found)), 1) if found else None,
           "detected_by_fault": {f: f"{sum(x is not None for x in v)}/{len(v)}" for f, v in sorted(by_fault.items())}}
    if "event_s" in cases:   # 케이스별: 주입 뒤 몇 분에 울렸나, 지표 사건보다 몇 분 먼저 (음수 = 사건 뒤)
        res["by_case"] = {cases.case[ci]: {
            "alarm_min_after_inject": None if v is None else round(v, 1),
            "event_min_after_inject": None if cases.event_s[ci] >= NEVER else round((cases.event_s[ci] - cases.inject_s[ci]) / 60, 1),
            "lead_vs_event_min": None if v is None or cases.event_s[ci] >= NEVER
            else round((cases.event_s[ci] - cases.inject_s[ci]) / 60 - v, 1)} for ci, v in d.items()}
    print(json.dumps(res, ensure_ascii=False), flush=True)
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("prep", type=Path)
    ap.add_argument("--epochs", type=int, default=15)
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--lead-min", type=int, default=10, help="지표 기준 정답: 사건 몇 분 전부터 1 (event_s 있을 때만)")
    a = ap.parse_args()
    torch.manual_seed(0)
    cases, vocab, samples = load(a.prep, a.lead_min * 60)
    meta = pd.DataFrame([(s[0], s[1], s[2], s[3]) for s in samples], columns=["case_idx", "service", "t", "y"])
    X = np.stack([s[4] for s in samples])
    R = np.array([s[5] for s in samples], np.float32)
    y = meta.y.to_numpy()
    n = len(cases)
    split = np.select([meta.case_idx < int(n * .6), meta.case_idx < int(n * .8)], ["train", "val"], "test")
    print(f"samples {len(y)} (양성 {y.mean():.2f}), 서비스 {meta.service.nunique()}, 템플릿 {len(vocab)}, "
          + ", ".join(f"{k} {(split == k).sum()}" for k in ("train", "val", "test")))

    # 비교 기준: 템플릿 빈도 + 로지스틱 회귀
    def counts(Z):
        C = np.zeros((len(Z), len(vocab) + 1), np.float32)
        np.add.at(C, (np.repeat(np.arange(len(Z)), SEQ), Z.ravel()), 1)
        return C[:, 1:] / np.maximum(C[:, 1:].sum(1, keepdims=True), 1)
    tr, va, te = (split == "train"), (split == "val"), (split == "test")
    feats = lambda m: np.hstack([counts(X[m]), R[m, None]])                      # noqa: E731
    lr = LogisticRegression(max_iter=2000, C=1.0).fit(feats(tr), y[tr])
    mv, mt = meta[va].reset_index(drop=True), meta[te].reset_index(drop=True)
    th, k = tune(lr.predict_proba(feats(va))[:, 1], mv, cases)
    results = [report("logreg_counts_rate", y[te], lr.predict_proba(feats(te))[:, 1], th, k, mt, cases)]

    # ponytail: 서비스 묶음(MIL, 묶음 점수 = 서비스 최대)도 해 봤는데 감지 3/18로 더 나빠서 서비스별 학습 + 케이스 경보로 둔다
    dev = "cuda" if torch.cuda.is_available() else "cpu"
    model = LogCNN(len(vocab)).to(dev)
    opt = torch.optim.Adam(model.parameters(), lr=1e-3)
    Xt, Rt, yt = torch.tensor(X), torch.tensor(R), torch.tensor(y, dtype=torch.float32)

    def predict(mask):
        model.eval()
        with torch.no_grad():
            Xm, Rm = Xt[mask], Rt[mask]
            return torch.cat([torch.sigmoid(model(Xm[i:i + 2048].to(dev), Rm[i:i + 2048].to(dev))).cpu()
                              for i in range(0, len(Xm), 2048)]).numpy()
    best, best_state = -1, None
    idx = np.flatnonzero(tr)
    for ep in range(a.epochs):
        model.train()
        np.random.default_rng(ep).shuffle(idx)
        for i in range(0, len(idx), 256):
            b = idx[i:i + 256]
            loss = nn.functional.binary_cross_entropy_with_logits(model(Xt[b].to(dev), Rt[b].to(dev)), yt[b].to(dev))
            opt.zero_grad(); loss.backward(); opt.step()
        ap_val = average_precision_score(y[va], predict(va))
        print(f"epoch {ep + 1} loss {loss.item():.3f} val PR-AUC {ap_val:.3f}", flush=True)
        if ap_val > best:
            best, best_state = ap_val, {k: v.clone() for k, v in model.state_dict().items()}
    model.load_state_dict(best_state)
    th, k = tune(predict(va), mv, cases)
    results.append(report("cnn_logkey2vec_rate", y[te], predict(te), th, k, mt, cases))
    if a.out:
        a.out.mkdir(parents=True, exist_ok=True)
        torch.save({"state": best_state, "vocab": vocab, "threshold": th, "consecutive": k, "seq": SEQ,
                    "drain_state": (a.prep / "drain3_state.bin").read_bytes()}, a.out / "log_cnn.pt")
        (a.out / "log_results.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
