"""봉투 v2 도우미: ID 발급 · 카드 만들기 · 조회 응답.

봉투 검사 자체는 RCA 의 common/envelope.py (pydantic) 하나만 쓴다. 레포 루트가 sys.path 에 있어야 한다.
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from common.envelope import parse_card

ID_PREFIX = {"metric": "met", "log": "log", "trace": "tr", "knowledge": "kn", "rca": "rca"}


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(dt: datetime) -> str:
    """ISO 8601 UTC, 밀리초까지: 2026-11-09T05:20:00.000Z"""
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def from_iso(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)


class IdGen:
    """msg_id 와 증거 ID 발급. 증거 ID는 에이전트 안에서 계속 증가한다 (met-ev-516).

    state_path 를 주면 번호를 파일에 남겨 재시작해도 이어진다.
    """

    def __init__(self, source: str, state_path: str | Path | None = None):
        self.source = source
        self.prefix = ID_PREFIX[source]
        self._path = Path(state_path) if state_path else None
        self._lock = threading.Lock()
        self._ev = 0
        self._msg = 0
        if self._path and self._path.exists():
            saved = json.loads(self._path.read_text())
            self._ev, self._msg = saved.get("ev", 0), saved.get("msg", 0)

    def _save(self) -> None:
        if self._path:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"ev": self._ev, "msg": self._msg}))
            os.replace(tmp, self._path)

    def evidence_id(self) -> str:
        with self._lock:
            self._ev += 1
            self._save()
            return f"{self.prefix}-ev-{self._ev}"

    def msg_id(self, service: str, at: datetime | None = None) -> str:
        """met-20261109-052100-ts-order-17 처럼 시각·서비스·순번. 순번이 있어 같은 초에 여러 장이어도 유일."""
        at = at or now_utc()
        short = service.removesuffix("-service")
        with self._lock:
            self._msg += 1
            self._save()
            return f"{self.prefix}-{at.strftime('%Y%m%d-%H%M%S')}-{short}-{self._msg}"


def evidence(id: str, detail: str, data: dict[str, Any], ev_code: str | None = None) -> dict[str, Any]:
    return {"id": id, "ev_code": ev_code, "detail": detail, "data": data}


def make_card(
    *,
    msg_id: str,
    type: str,
    source: str,
    service: str,
    observed_at: datetime | str,
    incident_id: str | None = None,
    reply_to: str | None = None,
    basis: str | None = None,
    burn_rate: dict | None = None,
    context: dict | None = None,
    evidence: list[dict] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    card = {
        "msg_id": msg_id,
        "reply_to": reply_to,
        "type": type,
        "source": source,
        "incident_id": incident_id,
        "service": service,
        "observed_at": observed_at if isinstance(observed_at, str) else to_iso(observed_at),
        "basis": basis,
        "burn_rate": burn_rate,
        "context": context or {},
        "evidence": evidence or [],
        "hypothesis": None,
        "recommendation": None,
    }
    card.update(extra)
    errors = validate_card(card)
    if errors:
        raise ValueError("; ".join(errors))
    return card


def validate_card(card: dict[str, Any]) -> list[str]:
    """RCA 가 쓰는 것과 같은 봉투 모델로 검사한다. 빈 목록이면 통과."""
    _, rejected = parse_card(card)
    if rejected is None:
        return []
    e = rejected["error"]
    return [f"{e['code']}: {e['field']}: {e['message']}"]


def response(*, msg_id: str, reply_to: str | None, **result: Any) -> dict[str, Any]:
    """조회 도구 응답. 봉투처럼 msg_id · reply_to · type=none 에 결과 필드를 붙인다 (RCA 는 모르는 필드를 버림)."""
    return {"msg_id": msg_id, "reply_to": reply_to, "type": "none", **result}
