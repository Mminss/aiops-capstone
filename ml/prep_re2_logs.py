"""RCAEval RE2 logs.csv → 템플릿 번호 시퀀스 (Log 모델 학습용).

    python ml/prep_re2_logs.py <RE2-TT 폴더> <출력 폴더>

라이브 Log 에이전트와 같은 마스킹·Drain3(agents/log/log_agent/templates.py)를 써서 학습·운영 템플릿이 같게 한다.
출력: <출력>/<케이스>.parquet (ts_ns, service, level, tid) · cases.csv (케이스, 서비스, 장애 종류, 주입 시각) ·
      drain3_state.bin (템플릿 사전, 운영 Log 에이전트가 그대로 읽을 수 있음) · templates.csv (tid, 원문)
"""
import sys
from pathlib import Path

import pandas as pd
from drain3.file_persistence import FilePersistence

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agents" / "log"))
from log_agent.templates import TemplateBook, level_of  # noqa: E402


def main(root: Path, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    book = TemplateBook()      # 바뀔 때마다 파일에 쓰면 느리고 Windows 에서 쓰기 충돌 → 끝에서 한 번 저장
    cases = []
    for inj in sorted(root.glob("*/*/inject_time.txt")):
        case_dir = inj.parent
        name = f"{case_dir.parent.name}_{case_dir.name}"
        service, fault = case_dir.parent.name.rsplit("_", 1)
        cases.append({"case": name, "service": service, "fault": fault, "inject_s": int(inj.read_text().strip())})
        dst = out / f"{name}.parquet"
        if dst.exists():
            continue
        logs = pd.read_csv(case_dir / "logs.csv", usecols=["timestamp", "container_name", "message"])
        msgs = logs["message"].fillna("").astype(str)
        pd.DataFrame({
            "ts_ns": logs["timestamp"].astype("int64"),
            "service": logs["container_name"].astype("category"),
            "level": [level_of(m) for m in msgs],
            "tid": [book.add(m) for m in msgs],
        }).to_parquet(dst, index=False)
        print(f"{name}: {len(logs)} lines, templates so far {len(book.miner.drain.clusters)}", flush=True)
    pd.DataFrame(cases).to_csv(out / "cases.csv", index=False)
    pd.DataFrame([(book.template_id(c.cluster_id), c.get_template()) for c in book.miner.drain.clusters],
                 columns=["tid", "template"]).to_csv(out / "templates.csv", index=False)
    book.miner.persistence_handler = FilePersistence(str(out / "drain3_state.bin"))
    book.miner.save_state("done")


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
