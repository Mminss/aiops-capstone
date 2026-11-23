"""로그 한 줄: "<시각> [rca] <메시지>" 를 stdout 에 (flush). 통합 테스트 때 "카드 받은 시각 / 보낸 시각" 을 로그에서 뽑기 위해 시각이 앞.

    from rca.logline import say
    say(f"{inc.incident_id} 카드 수신 …")      # → 2026-11-23T17:20:01+09:00 [rca] INC-… 카드 수신 …

시각은 서버 PC 의 로컬 시간대(오프셋 포함, 초 단위). "[rca] " 접두는 그대로 — 테스트가 그 부분 문자열을 본다.
"""
from datetime import datetime, timezone


def stamp() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def say(msg: str) -> None:
    print(f"{stamp()} [rca] {msg}", flush=True)
