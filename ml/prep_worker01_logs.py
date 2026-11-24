"""worker01 캠페인 logs.csv → 템플릿 번호 시퀀스. 출력 형식은 prep_re2_logs.py 와 같아 train_log_cnn.py 가 그대로 읽는다.

    python ml/prep_worker01_logs.py <worker01 데이터 폴더> <출력 폴더> [--skip 20261120-1508]

worker01 logs.csv: time(Loki 수집 시각, unix 초) · container_name · message. 장애 정보는 meta.json · inject_time.txt.
정상 전용 run(inject_time.txt 없음)은 주입 시각을 끝 뒤로 둬서 전부 정상(0)으로 쓰인다.
cases.csv 의 event_s = 지표 사건 시각: 주입 뒤 대상 서비스 p99 또는 mem 의 1분 평균이 기준을 처음 넘은 때
(기준은 train_metric_worker01 과 같음). 안 넘으면 NEVER. train_log_cnn.py 가 이걸로 정답을 만든다.
"""
import argparse
import sys
from pathlib import Path

import json
import numpy as np
import pandas as pd
from drain3.file_persistence import FilePersistence

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agents" / "log"))
from log_agent.templates import TemplateBook, level_of  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from train_metric_worker01 import LIMIT, load_runs, thresholds  # noqa: E402

NEVER = 4_000_000_000   # 정상 전용 run 의 주입 시각 (2096년) → 라벨 전부 0


def event_s(run, p99_thr) -> int:
    if run["inject"] is None:
        return NEVER
    df, s = run["df"], run["svc"]
    hit = np.zeros(len(df), bool)
    for var, thr in (("latency-99", p99_thr.get(s, 0.5)), ("mem", 0.9 * LIMIT)):
        if f"{s}_{var}" in df:
            hit |= (df[f"{s}_{var}"].rolling(2).mean() > thr).to_numpy()
    t = df.time.to_numpy()
    ok = hit & (t >= run["inject"])
    return int(t[ok][0]) if ok.any() else NEVER


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("root", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--skip", nargs="*", default=["20261120-1508"])
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    book, cases = TemplateBook(), []
    runs = {r["name"]: r for r in load_runs(a.root, a.skip)}
    p99_thr = thresholds(next(r for r in runs.values() if r["inject"] is None))
    for d in sorted(p for p in a.root.iterdir() if (p / "logs.csv").exists()):
        if any(d.name.startswith(s) for s in a.skip):
            continue
        meta = json.loads((d / "meta.json").read_text())
        inj = d / "inject_time.txt"
        cases.append({"case": d.name, "service": meta.get("svc") or "none", "fault": meta.get("fault") or "none",
                      "inject_s": int(inj.read_text()) if inj.exists() else NEVER,
                      "event_s": event_s(runs[d.name], p99_thr)})
        logs = pd.read_csv(d / "logs.csv", usecols=["time", "container_name", "message"])
        msgs = logs["message"].fillna("").astype(str)
        pd.DataFrame({
            "ts_ns": (logs["time"] * 1e9).astype("int64"),
            "service": logs["container_name"].astype("category"),
            "level": [level_of(m) for m in msgs],
            "tid": [book.add(m) for m in msgs],
        }).to_parquet(a.out / f"{d.name}.parquet", index=False)
        print(f"{d.name}: {len(logs)} lines, templates so far {len(book.miner.drain.clusters)}", flush=True)
    pd.DataFrame(cases).to_csv(a.out / "cases.csv", index=False)
    pd.DataFrame([(book.template_id(c.cluster_id), c.get_template()) for c in book.miner.drain.clusters],
                 columns=["tid", "template"]).to_csv(a.out / "templates.csv", index=False)
    book.miner.persistence_handler = FilePersistence(str(a.out / "drain3_state.bin"))
    book.miner.save_state("done")


if __name__ == "__main__":
    main()
