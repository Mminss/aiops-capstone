"""봉투 v2: 카드(먼저 보내는 것)와 응답의 공통 형식.

통합 연동 명세 v1 2절. 3·4·5·6번 안건은 문서의 추천안 기준으로 구현했다.
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ENVELOPE_FIELDS = (
    "msg_id", "reply_to", "type", "source", "incident_id", "service", "observed_at",
    "basis", "burn_rate", "context", "evidence", "hypothesis", "recommendation",
)
# 명세 6절 기준 샘플(Metric 예측 카드)에 최상위로 들어 있는 필드
EXTRA_FIELDS_BY_TYPE = {"prediction": ("horizon_min", "probability")}

TYPES = {"detection", "prediction", "evidence", "request", "none", "verification"}
SOURCES = {"metric", "log", "trace", "knowledge", "rca"}
BASIS = {"trend", "pattern", "case", None}
EVIDENCE_FIELDS = {"id", "ev_code", "detail", "data"}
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
    """RCA 거절 응답과 같은 기준으로 미리 확인한다. 빈 목록이면 통과."""
    errors = []
    allowed = set(ENVELOPE_FIELDS) | set(EXTRA_FIELDS_BY_TYPE.get(card.get("type"), ()))
    for k in card:
        if k not in allowed:
            errors.append(f"unknown_field: {k}")
    for k in ENVELOPE_FIELDS:
        if k not in card:
            errors.append(f"invalid_envelope: {k} 없음")
    if card.get("type") not in TYPES:
        errors.append(f"invalid_envelope: type={card.get('type')!r}")
    if card.get("source") not in SOURCES:
        errors.append(f"invalid_envelope: source={card.get('source')!r}")
    if card.get("basis") not in BASIS:
        errors.append(f"invalid_envelope: basis={card.get('basis')!r}")
    try:
        from_iso(card.get("observed_at") or "")
    except ValueError:
        errors.append("invalid_envelope: observed_at 형식")
    for ev in card.get("evidence") or []:
        if set(ev) != EVIDENCE_FIELDS:
            errors.append(f"invalid_envelope: evidence 항목 필드 {sorted(ev)}")
    if card.get("type") == "prediction":
        p = card.get("probability")
        if not isinstance(p, (int, float)) or not 0 <= p <= 1:
            errors.append("invalid_envelope: probability 는 0~1")
    return errors


def response(*, msg_id: str, reply_to: str | None, **result: Any) -> dict[str, Any]:
    """조회 도구 응답. RCA 응답 샘플과 같이 msg_id · reply_to 에 결과 필드를 붙인다."""
    return {"msg_id": msg_id, "reply_to": reply_to, **result}
