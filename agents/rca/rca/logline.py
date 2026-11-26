"""로그 한 줄: "<시각> [rca] <메시지>" 를 stdout 에 (flush) + 파일에 append. 통합 테스트 때 "카드 받은 시각 / 보낸 시각" 을 로그에서 뽑기 위해 시각이 앞.

    from rca.logline import say
    say(f"{inc.incident_id} 카드 수신 …")      # → 2026-11-26T08:20:01.123Z [rca] INC-… 카드 수신 …

시각은 UTC ISO 밀리초 Z (카드 observed_at·Knowledge 로그와 같은 형식). "[rca] " 접두는 그대로 — 테스트가 그 부분 문자열을 본다.
파일: 환경변수 RCA_LOG_FILE, 없으면 data/rca.log (data/ 는 gitignore). tmux 화면 기록(2000줄)은 httpx·uvicorn 줄에 밀려 잘리므로
통합 테스트 날 결과는 이 파일에서 뽑는다. 파일 쓰기 실패(권한·경로 없음)는 무시한다 — 로그 때문에 서버가 죽지 않게.
"""
import os
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_LOG_FILE = Path(__file__).resolve().parents[1] / "data" / "rca.log"


def stamp() -> str:
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def log_file() -> Path:
    return Path(os.environ.get("RCA_LOG_FILE") or DEFAULT_LOG_FILE)


def say(msg: str) -> None:
    line = f"{stamp()} [rca] {msg}"
    print(line, flush=True)
    try:
        path = log_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:               # 파일 쓰기 실패는 무시 (stdout 에는 이미 찍혔다)
        pass
