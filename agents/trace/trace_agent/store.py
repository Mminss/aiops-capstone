"""EV-12 카드의 원본 JSON과 조회용 메타데이터를 SQLite에 저장한다."""

import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
from typing import Any

from common.envelope import parse_card


SQLITE_TIMEOUT_S = 30.0


def connect_sqlite(path, *, timeout_s=SQLITE_TIMEOUT_S):
    """Share the busy timeout across evidence and RCA receipt connections."""
    return sqlite3.connect(path, timeout=timeout_s)


def sqlite_busy(error):
    code = getattr(error, "sqlite_errorcode", None)
    if code is not None:
        return code & 0xff in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    return str(error).lower() in {
        "database is locked", "database table is locked", "database schema is locked",
    }


def _utc_ms(value: datetime | str) -> str:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("시간대가 있는 시각이 필요합니다")
    value = value.astimezone(timezone.utc)
    if value.microsecond % 1000:
        raise ValueError("시각 경계는 밀리초 단위여야 합니다")
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _check_incident_id(value: str) -> None:
    if not isinstance(value, str) or re.fullmatch(r"INC-\d{8}-\d{3}", value) is None:
        raise ValueError("incident_id 형식이 올바르지 않습니다")


class SQLiteEvidenceStore:
    def __init__(self, path: str | Path):
        if str(path) == ":memory:":
            raise ValueError("이 저장소에는 SQLite 파일 경로가 필요합니다")
        self._path = Path(path).resolve()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS trace_cards (
                    msg_id TEXT PRIMARY KEY NOT NULL,
                    evidence_id TEXT UNIQUE NOT NULL,
                    service TEXT NOT NULL,
                    window_from TEXT NOT NULL,
                    window_to TEXT NOT NULL,
                    p95_ratio REAL NOT NULL,
                    bound_incident_id TEXT,
                    card_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS trace_cards_window
                    ON trace_cards(service, window_from, window_to);
            """)

    @contextmanager
    def _connect(self, *, timeout_s=SQLITE_TIMEOUT_S):
        connection = connect_sqlite(self._path, timeout_s=timeout_s)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _encode_card(self, card: dict[str, Any]):
        payload = json.dumps(card, ensure_ascii=False, sort_keys=True, allow_nan=False)
        envelope, rejected = parse_card(json.loads(payload))
        if rejected is not None or envelope is None:
            raise ValueError("공통 Envelope 규격에 맞는 카드가 필요합니다")
        if envelope.source != "trace" or envelope.type != "detection":
            raise ValueError("Trace detection 카드만 저장할 수 있습니다")
        if len(envelope.evidence) != 1 or envelope.evidence[0].ev_code != "EV-12":
            raise ValueError("현재 저장 단위는 카드당 EV-12 한 건입니다")
        item = envelope.evidence[0]
        if not envelope.msg_id.strip() or not envelope.service.strip() or not item.id.strip():
            raise ValueError("msg_id, service, Evidence ID는 비어 있을 수 없습니다")

        try:
            start = _utc_ms(item.data["window"]["from"])
            end = _utc_ms(item.data["window"]["to"])
            current = item.data["p95_ms"]
            baseline = item.data["baseline"]["p95_ms"]
            values = (current, baseline)
            if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in values):
                raise ValueError("p95 값은 숫자여야 합니다")
            if not all(isfinite(v) for v in values) or current < 0 or baseline <= 0:
                raise ValueError("p95 값의 범위가 올바르지 않습니다")
            ratio = current / baseline
            if start >= end or not isfinite(ratio):
                raise ValueError("분석 구간 또는 p95 비율이 올바르지 않습니다")
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"EV-12 조회 데이터가 올바르지 않습니다: {exc}") from exc

        return payload, envelope, item, start, end, ratio

    def save_card(self, card: dict[str, Any]) -> bool:
        payload, envelope, item, start, end, ratio = self._encode_card(card)
        with self._connect() as connection:
            inserted = connection.execute("""
                INSERT INTO trace_cards
                    (msg_id, evidence_id, service, window_from, window_to, p95_ratio, card_json)
                VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING
            """, (envelope.msg_id, item.id, envelope.service, start, end, ratio, payload))
            if inserted.rowcount == 1:
                return True
            existing = connection.execute(
                "SELECT card_json FROM trace_cards WHERE msg_id = ?", (envelope.msg_id,),
            ).fetchone()
            if existing is not None and existing[0] == payload:
                return False
            raise ValueError("msg_id 또는 Evidence ID가 기존 데이터와 충돌합니다")

    def get_card(self, msg_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT card_json FROM trace_cards WHERE msg_id = ?", (msg_id,),
            ).fetchone()
        return None if row is None else json.loads(row[0])

    def bind_incident(self, msg_id: str, incident_id: str) -> None:
        _check_incident_id(incident_id)
        with self._connect() as connection:
            updated = connection.execute("""
                UPDATE trace_cards SET bound_incident_id = ?
                WHERE msg_id = ? AND (bound_incident_id IS NULL OR bound_incident_id = ?)
            """, (incident_id, msg_id, incident_id))
            if updated.rowcount == 0:
                row = connection.execute(
                    "SELECT msg_id FROM trace_cards WHERE msg_id = ?", (msg_id,),
                ).fetchone()
                if row is None:
                    raise KeyError(msg_id)
                raise ValueError("이미 다른 incident에 연결된 카드입니다")

    def get_evidence(
        self, service: str, from_ts: datetime | str, to_ts: datetime | str,
        *, incident_id: str | None = None, top_n: int = 5,
    ) -> list[dict[str, Any]]:
        start, end = _utc_ms(from_ts), _utc_ms(to_ts)
        if start >= end:
            raise ValueError("조회 구간의 종료는 시작보다 뒤여야 합니다")
        if not isinstance(service, str) or not service.strip():
            raise ValueError("service가 필요합니다")
        if isinstance(top_n, bool) or not isinstance(top_n, int) or top_n < 1:
            raise ValueError("top_n은 1 이상의 정수여야 합니다")
        where = "service = ? AND window_from < ? AND window_to > ?"
        parameters: list[str | int] = [service, end, start]
        if incident_id is not None:
            _check_incident_id(incident_id)
            where += " AND (bound_incident_id = ? OR bound_incident_id IS NULL)"
            parameters.append(incident_id)
        parameters.append(top_n)
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT card_json FROM trace_cards WHERE " + where
                + " ORDER BY p95_ratio DESC, window_to DESC, evidence_id ASC LIMIT ?",
                parameters,
            ).fetchall()
        return [json.loads(row[0])["evidence"][0] for row in rows]

    def get_summary_records(self, service, from_ts, to_ts, incident_id):
        """Read confirmed and unbound records, keeping their association explicit."""
        start, end = _utc_ms(from_ts), _utc_ms(to_ts)
        _check_incident_id(incident_id)
        if start >= end:
            raise ValueError("Summary window must be increasing")
        if not isinstance(service, str) or not service or any(c.isspace() for c in service):
            raise ValueError("A service without whitespace is required")
        with self._connect() as connection:
            rows = connection.execute("""
                SELECT msg_id, bound_incident_id, card_json FROM trace_cards
                WHERE service = ? AND window_from < ? AND window_to > ?
                  AND (bound_incident_id = ? OR bound_incident_id IS NULL)
                ORDER BY window_from, evidence_id
            """, (service, end, start, incident_id)).fetchall()
        return [{"msg_id": row[0], "bound_incident_id": row[1],
                 "evidence": json.loads(row[2])["evidence"][0]} for row in rows]
