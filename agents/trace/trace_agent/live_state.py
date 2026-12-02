"""실환경 Span 보관, 처리 구간, RCA 재전송 대기를 같은 SQLite에 저장한다."""

import json
import math
import sqlite3
from datetime import timedelta
from time import perf_counter

from aiops_common.envelope import to_iso

from .span import CommonSpan
from .store import SQLiteEvidenceStore, _utc_ms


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
                CREATE INDEX IF NOT EXISTS live_window_retention ON live_windows(end_ts);
                CREATE TABLE IF NOT EXISTS live_service_windows (
                    service TEXT, start_ts TEXT, end_ts TEXT, status TEXT, detail TEXT,
                    PRIMARY KEY(service, start_ts)
                );
                CREATE INDEX IF NOT EXISTS live_service_window_retention
                    ON live_service_windows(end_ts);
                CREATE TABLE IF NOT EXISTS live_window_services (service TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS live_delivery (
                    msg_id TEXT PRIMARY KEY, status TEXT, next_try TEXT
                );
                CREATE TABLE IF NOT EXISTS rca_receipts (
                    destination TEXT NOT NULL, msg_id TEXT NOT NULL,
                    response_json TEXT NOT NULL,
                    PRIMARY KEY (destination, msg_id)
                );
                CREATE TABLE IF NOT EXISTS live_latency_observations (
                    msg_id TEXT PRIMARY KEY NOT NULL,
                    evidence_id TEXT UNIQUE NOT NULL,
                    service TEXT NOT NULL,
                    window_from TEXT NOT NULL,
                    window_to TEXT NOT NULL,
                    p95_ratio REAL NOT NULL,
                    card_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS live_latency_observation_window
                    ON live_latency_observations(service, window_from, window_to);
                CREATE INDEX IF NOT EXISTS live_latency_observation_retention
                    ON live_latency_observations(window_to);
            """)

    def save_latency_observations(self, cards):
        """실측 구간의 불변 근거를 저장한다. RCA 전송 큐에는 넣지 않는다."""
        encoded = [self._encode_card(card) for card in cards]
        if not encoded:
            return
        with self._connect() as db:
            for payload, envelope, item, start, end, ratio in encoded:
                if envelope.service != item.data["callee"]:
                    raise ValueError("조회 근거의 서비스는 지연이 관측된 callee여야 합니다")
                inserted = db.execute("""
                    INSERT INTO live_latency_observations
                        (msg_id, evidence_id, service, window_from, window_to, p95_ratio, card_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING
                """, (envelope.msg_id, item.id, envelope.service, start, end, ratio, payload))
                if not inserted.rowcount:
                    existing = db.execute(
                        "SELECT card_json FROM live_latency_observations WHERE msg_id=?",
                        (envelope.msg_id,)).fetchone()
                    if existing is None or existing[0] != payload:
                        raise ValueError("조회 근거 ID가 기존 내용과 충돌합니다")

    def _latency_observations(self, service, start, end, limit=None):
        sql = """SELECT msg_id, card_json FROM live_latency_observations
                 WHERE service=? AND window_from<? AND window_to>?
                 ORDER BY p95_ratio DESC, window_to DESC, evidence_id"""
        params = [service, end, start]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        with self._connect() as db:
            rows = db.execute(sql, params).fetchall()
        return [{"msg_id": row[0], "bound_incident_id": None,
                 "evidence": json.loads(row[1])["evidence"][0]} for row in rows]

    def get_evidence(self, service, from_ts, to_ts, *, incident_id=None, top_n=5):
        # 원래 카드의 incident 필터는 유지한다. 별도로 확인한 실제 측정 구간만 보탠다.
        items = super().get_evidence(service, from_ts, to_ts, incident_id=incident_id, top_n=top_n)
        start, end = _utc_ms(from_ts), _utc_ms(to_ts)
        observations = self._latency_observations(service, start, end, top_n)
        by_id = {item["id"]: item for item in items}
        for row in observations:
            by_id.setdefault(row["evidence"]["id"], row["evidence"])
        ranked = list(by_id.values())
        # Stable passes reproduce the stored-card ordering, including tie breaks.
        ranked.sort(key=lambda item: item["id"])
        ranked.sort(key=lambda item: item["data"]["window"]["to"], reverse=True)
        ranked.sort(key=lambda item: item["data"]["p95_ms"] / item["data"]["baseline"]["p95_ms"], reverse=True)
        return ranked[:top_n]

    def get_summary_records(self, service, from_ts, to_ts, incident_id):
        records = super().get_summary_records(service, from_ts, to_ts, incident_id)
        by_id = {row["evidence"]["id"]: row for row in records}
        for row in self._latency_observations(service, _utc_ms(from_ts), _utc_ms(to_ts)):
            # 같은 시작 근거가 원래 장애에 확정 연결됐으면 그 연결을 우선한다.
            by_id.setdefault(row["evidence"]["id"], row)
        return list(by_id.values())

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

    def prune(self, before, *, batch_size=500, statement_budget_s=0.25):
        """Commit small row batches; never expire parents of a retained Span.

        A fully expired Trace may be drained over several batches. Cards,
        incident bindings and receipts are not retention targets.
        """
        if type(batch_size) is not int or not 1 <= batch_size <= 2000:
            raise ValueError("batch_size must be an integer in 1..2000")
        if (isinstance(statement_budget_s, bool) or not isinstance(statement_budget_s, (int, float))
                or not math.isfinite(statement_budget_s) or statement_budget_s <= 0):
            raise ValueError("statement_budget_s must be finite and positive")
        cutoff = to_iso(before)
        span_statement = ("live_spans", """DELETE FROM live_spans WHERE rowid IN (
                SELECT old.rowid FROM live_spans old INDEXED BY live_span_retention
                WHERE old.start_ts<? AND NOT EXISTS (
                    SELECT 1 FROM live_spans recent
                    WHERE recent.trace_id=old.trace_id AND recent.start_ts>=?
                ) ORDER BY old.start_ts LIMIT ?
            )""", (cutoff, cutoff, batch_size))
        statements = []
        for table, column in (("live_windows", "end_ts"), ("live_service_windows", "end_ts"),
                              ("live_latency_observations", "window_to")):
            statements.append((table, f"""DELETE FROM {table} WHERE rowid IN (
                SELECT rowid FROM {table} WHERE {column}<=? ORDER BY {column} LIMIT ?
            )""", (cutoff, batch_size)))
        statements.append(span_statement)
        result = {"deleted_rows": dict.fromkeys((item[0] for item in statements), 0),
                  "batch_size": batch_size, "budget_exhausted": [], "more": False}
        windows_remaining = False
        for table, sql, parameters in statements:
            if table == "live_spans" and windows_remaining:
                # Remove old coverage before draining any expired Trace. Otherwise
                # a partly deleted Trace could still appear completely collected.
                break
            try:
                # Maintenance gives foreground writers priority instead of waiting 30s.
                with self._connect(timeout_s=0.25) as db:
                    deadline = perf_counter() + statement_budget_s
                    db.set_progress_handler(lambda: int(perf_counter() >= deadline), 1000)
                    try:
                        count = db.execute(sql, parameters).rowcount
                    finally:
                        # Also remove on interruption, before rollback/commit runs.
                        db.set_progress_handler(None, 0)
                result["deleted_rows"][table] = count
                result["more"] |= count == batch_size
                if table in {"live_windows", "live_service_windows"} and count == batch_size:
                    windows_remaining = True
            except sqlite3.OperationalError as exc:
                if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_INTERRUPT:
                    raise
                result["budget_exhausted"].append(table)
                result["more"] = True
                if table in {"live_windows", "live_service_windows"}:
                    windows_remaining = True
        return result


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
