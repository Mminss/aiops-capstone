"""실환경 Span 보관, 처리 구간, RCA 재전송 대기를 같은 SQLite에 저장한다."""

import json
from datetime import timedelta

from aiops_common.envelope import to_iso

from .span import CommonSpan
from .store import SQLiteEvidenceStore


class LiveStore(SQLiteEvidenceStore):
    def __init__(self, path):
        super().__init__(path)
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS live_spans (
                    trace_id TEXT, span_id TEXT, service TEXT, start_ts TEXT,
                    payload TEXT NOT NULL, PRIMARY KEY (trace_id, span_id)
                );
                CREATE INDEX IF NOT EXISTS live_span_window
                    ON live_spans(service, start_ts);
                CREATE INDEX IF NOT EXISTS live_span_retention ON live_spans(start_ts);
                CREATE TABLE IF NOT EXISTS live_windows (
                    start_ts TEXT PRIMARY KEY, end_ts TEXT, status TEXT, detail TEXT
                );
                CREATE TABLE IF NOT EXISTS live_service_windows (
                    service TEXT, start_ts TEXT, end_ts TEXT, status TEXT, detail TEXT,
                    PRIMARY KEY(service, start_ts)
                );
                CREATE TABLE IF NOT EXISTS live_window_services (service TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS live_delivery (
                    msg_id TEXT PRIMARY KEY, status TEXT, next_try TEXT
                );
                CREATE TABLE IF NOT EXISTS rca_receipts (
                    destination TEXT NOT NULL, msg_id TEXT NOT NULL,
                    response_json TEXT NOT NULL,
                    PRIMARY KEY (destination, msg_id)
                );
            """)

    def save_spans(self, spans):
        with self._connect() as db:
            db.executemany("""
                INSERT INTO live_spans VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(trace_id, span_id) DO UPDATE SET
                    service=excluded.service, start_ts=excluded.start_ts,
                    payload=excluded.payload
                WHERE live_spans.payload != excluded.payload
            """, [(s.trace_id, s.span_id, s.service, to_iso(s.start_ts), s.model_dump_json())
                  for s in spans])

    def spans_for_ids(self, ids):
        if not ids:
            return []
        marks = ",".join("?" for _ in ids)
        with self._connect() as db:
            rows = db.execute(
                f"SELECT payload FROM live_spans WHERE trace_id IN ({marks}) ORDER BY start_ts, span_id",
                list(ids),
            ).fetchall()
        return [CommonSpan.model_validate_json(row[0]) for row in rows]

    def spans_for_window(self, service, start, end):
        # 서비스의 구간 내 Span을 고른 뒤 부모를 포함한 Trace 전체를 반환한다.
        with self._connect() as db:
            rows = db.execute("""
                SELECT payload FROM live_spans WHERE trace_id IN (
                    SELECT trace_id FROM live_spans
                    WHERE service=? AND start_ts>=? AND start_ts<?
                ) ORDER BY start_ts, span_id
            """, (service, to_iso(start), to_iso(end))).fetchall()
        return [CommonSpan.model_validate_json(row[0]) for row in rows]

    def scoped(self, services):
        services = tuple(services)
        with self._connect() as db:
            # Legacy windows do not identify monitored services. Preserve them
            # but never present them as complete auth (or other service) data.
            db.executemany("INSERT OR IGNORE INTO live_window_services VALUES (?)",
                           [(service,) for service in services])
        return ScopedLiveStore(self, services)

    def finish_window(self, start, end, status, detail=None, *, services=None):
        with self._connect() as db:
            values = (to_iso(start), to_iso(end), status, detail)
            if services is None:
                db.execute("INSERT OR REPLACE INTO live_windows VALUES (?, ?, ?, ?)", values)
            else:
                db.executemany("INSERT OR REPLACE INTO live_service_windows VALUES (?, ?, ?, ?, ?)",
                               [(service, *values) for service in services])

    def window_done(self, start, end, *, services=None):
        with self._connect() as db:
            if services is not None:
                return all(db.execute("SELECT 1 FROM live_service_windows WHERE service=? AND start_ts=? AND end_ts=?",
                                      (service, to_iso(start), to_iso(end))).fetchone() is not None
                           for service in services)
            row = db.execute("SELECT end_ts FROM live_windows WHERE start_ts=?", (to_iso(start),)).fetchone()
        return row is not None and row[0] == to_iso(end)

    def coverage(self, start, end, *, service=None):
        with self._connect() as db:
            scoped = service is not None and db.execute(
                "SELECT 1 FROM live_window_services WHERE service=?", (service,)).fetchone() is not None
            if scoped:
                rows = db.execute("""SELECT start_ts, end_ts, status FROM live_service_windows
                    WHERE service=? AND start_ts<? AND end_ts>? ORDER BY start_ts
                """, (service, to_iso(end), to_iso(start))).fetchall()
            else:
                rows = db.execute("""SELECT start_ts, end_ts, status FROM live_windows
                    WHERE start_ts<? AND end_ts>? ORDER BY start_ts
                """, (to_iso(end), to_iso(start))).fetchall()
        cursor = to_iso(start)
        complete = bool(rows)
        for left, right, status in rows:
            complete &= left <= cursor and status == "processed"
            cursor = max(cursor, right)
        return {"complete": bool(complete and cursor >= to_iso(end)),
                "processed_windows": sum(r[2] == "processed" for r in rows),
                "unavailable_windows": sum(r[2] != "processed" for r in rows)}

    def pending_reports(self, destination, now, limit=5):
        with self._connect() as db:
            rows = db.execute("""
                SELECT c.msg_id FROM trace_cards c
                LEFT JOIN rca_receipts r ON r.msg_id=c.msg_id AND r.destination=?
                LEFT JOIN live_delivery d ON d.msg_id=c.msg_id
                WHERE r.msg_id IS NULL AND COALESCE(d.status, '')!='rejected'
                  AND (d.next_try IS NULL OR d.next_try<=?)
                ORDER BY c.window_to, c.msg_id LIMIT ?
            """, (destination, to_iso(now), limit)).fetchall()
        return [row[0] for row in rows]

    def delivery_result(self, msg_id, status, now):
        with self._connect() as db:
            db.execute("INSERT OR REPLACE INTO live_delivery VALUES (?, ?, ?)",
                       (msg_id, status, to_iso(now + timedelta(seconds=30))))

    def prune(self, before):
        # 같은 Trace의 부모만 따로 지우지 않는다. 카드와 수신 기록은 보존한다.
        with self._connect() as db:
            db.execute("""DELETE FROM live_spans WHERE trace_id IN (
                SELECT DISTINCT old.trace_id FROM live_spans old
                WHERE old.start_ts<? AND NOT EXISTS (
                    SELECT 1 FROM live_spans recent
                    WHERE recent.trace_id=old.trace_id AND recent.start_ts>=?
                ) LIMIT 2000
            )""", (to_iso(before), to_iso(before)))
            db.execute("DELETE FROM live_windows WHERE end_ts<?", (to_iso(before),))
            db.execute("DELETE FROM live_service_windows WHERE end_ts<?", (to_iso(before),))


class ScopedLiveStore:
    """One DB and shared cards, with independent per-service window coverage."""

    def __init__(self, store, services):
        self.store, self.services = store, services

    def __getattr__(self, name):
        return getattr(self.store, name)

    def window_done(self, start, end):
        return self.store.window_done(start, end, services=self.services)

    def finish_window(self, start, end, status, detail=None):
        self.store.finish_window(start, end, status, detail, services=self.services)
