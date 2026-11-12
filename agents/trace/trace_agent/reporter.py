"""저장된 Trace 카드를 RCA에 보내고 수신 확인을 별도 SQLite에 남긴다."""

import argparse
import asyncio
import json
import math
import re
import sqlite3
from contextlib import closing
from pathlib import Path

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from .store import SQLiteEvidenceStore


class RcaMcpTransport:
    def __init__(self, url):
        self.url = url

    async def call(self, tool, card):
        async with httpx.AsyncClient(timeout=10) as http:
            async with streamable_http_client(
                self.url, http_client=http, terminate_on_close=False,
            ) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.call_tool(tool, {"card": card})
        text = "".join(part.text for part in result.content if part.type == "text")
        if result.isError:
            raise RuntimeError(f"RCA 도구 오류: {text}")
        if result.structuredContent is not None:
            return result.structuredContent
        return json.loads(text)


def _validate_ack(raw, card):
    if not isinstance(raw, dict) or type(raw.get("accepted")) is not bool:
        raise ValueError("RCA accepted 응답이 필요합니다")
    if not isinstance(raw.get("msg_id"), str) or not raw["msg_id"].strip():
        raise ValueError("RCA 응답 msg_id가 필요합니다")
    if raw.get("reply_to") != card["msg_id"]:
        raise ValueError("RCA reply_to가 보낸 카드와 다릅니다")
    if raw["accepted"]:
        if raw.get("service") != card["service"] or "incident_id" not in raw:
            raise ValueError("RCA service/incident_id 응답이 올바르지 않습니다")
        incident = raw["incident_id"]
        if incident is not None and (
            not isinstance(incident, str)
            or re.fullmatch(r"INC-\d{8}-\d{3}", incident) is None
        ):
            raise ValueError("RCA incident_id 형식이 올바르지 않습니다")
        level = raw.get("level")
        if type(level) is not int or not 0 <= level <= 4:
            raise ValueError("RCA level은 0~4 정수여야 합니다")
        if type(raw.get("attached")) is not bool:
            raise ValueError("RCA attached 응답이 필요합니다")
    elif not isinstance(raw.get("error"), dict):
        raise ValueError("RCA 거절 사유가 필요합니다")


def _reason(exc):
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    return str(exc) or type(exc).__name__


class RcaReporter:
    def __init__(self, store, receipt_path, *, url="http://127.0.0.1:8105/mcp",
                 timeout_s=1.0, transport=None):
        if (isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float))
                or not math.isfinite(timeout_s) or timeout_s <= 0):
            raise ValueError("timeout_s는 양의 유한한 숫자여야 합니다")
        if str(receipt_path) == ":memory:":
            raise ValueError("수신 확인 기록에는 파일 경로가 필요합니다")
        self.store = store
        self.url = url
        self.timeout_s = min(timeout_s, 10)
        self.transport = transport if transport is not None else RcaMcpTransport(url)
        self.receipt_path = Path(receipt_path)
        self.receipt_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.receipt_path)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS rca_receipts (
                    destination TEXT NOT NULL, msg_id TEXT NOT NULL,
                    response_json TEXT NOT NULL,
                    PRIMARY KEY (destination, msg_id)
                )
            """)

    def _receipt(self, msg_id):
        with closing(sqlite3.connect(self.receipt_path)) as db:
            row = db.execute(
                "SELECT response_json FROM rca_receipts WHERE destination=? AND msg_id=?",
                (self.url, msg_id),
            ).fetchone()
        return None if row is None else json.loads(row[0])

    def _remember(self, msg_id, response):
        payload = json.dumps(response, ensure_ascii=False, allow_nan=False)
        with closing(sqlite3.connect(self.receipt_path)) as db, db:
            db.execute("""
                INSERT INTO rca_receipts VALUES (?, ?, ?) ON CONFLICT DO NOTHING
            """, (self.url, msg_id, payload))

    async def report(self, msg_id):
        card = self.store.get_card(msg_id)
        if card is None:
            raise KeyError(f"저장된 카드가 없습니다: {msg_id}")
        cached = self._receipt(msg_id)
        if cached is not None:
            return {"msg_id": msg_id, "status": "accepted", "attempts": 0,
                    "cached": True, "response": cached}
        payload = json.dumps(card, ensure_ascii=False, allow_nan=False)
        reason = ""
        for attempt in (1, 2):
            try:
                async with asyncio.timeout(self.timeout_s):
                    response = await self.transport.call(
                        "report_evidence", json.loads(payload),
                    )
                _validate_ack(response, card)
            except Exception as exc:
                reason = _reason(exc)
                continue
            if not response["accepted"]:
                return {"msg_id": msg_id, "status": "rejected", "attempts": attempt,
                        "cached": False, "response": response}
            # 로컬 기록 실패 시 예외를 알린다. 다음 실행도 같은 원본 카드로 재시도한다.
            if response["incident_id"] is not None:
                self.store.bind_incident(msg_id, response["incident_id"])
            self._remember(msg_id, response)
            return {"msg_id": msg_id, "status": "accepted", "attempts": attempt,
                    "cached": False, "response": response}
        return {"msg_id": msg_id, "status": "unknown", "attempts": 2,
                "cached": False, "response": None, "reason": reason}


async def report_demo(manifest_path, *, url="http://127.0.0.1:8105/mcp", timeout_s=1.0):
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8-sig"))
    if not isinstance(manifest, dict) or manifest.get("mode") != "synthetic_replay":
        raise ValueError("완료된 Trace 데모 실행 정보가 필요합니다")
    database = manifest.get("database_path")
    if not isinstance(database, str) or not Path(database).is_file():
        raise ValueError("데모 DB가 없습니다. 먼저 trace_agent.demo를 실행하세요")
    msg_ids = manifest.get("msg_ids")
    if not isinstance(msg_ids, list) or any(
        not isinstance(item, str) or not item.strip() for item in msg_ids
    ):
        raise ValueError("데모 실행 정보의 msg_ids가 올바르지 않습니다")
    store = SQLiteEvidenceStore(database)
    reporter = RcaReporter(
        store, Path(database).with_name("rca-receipts.sqlite3"),
        url=url, timeout_s=timeout_s,
    )
    return [await reporter.report(msg_id) for msg_id in msg_ids]


def main(argv=None):
    parser = argparse.ArgumentParser(description="저장된 Trace 데모 카드를 RCA로 전송")
    parser.add_argument("--manifest", type=Path, default=Path("data/trace-demo/latest.json"))
    parser.add_argument("--url", default="http://127.0.0.1:8105/mcp")
    parser.add_argument("--timeout", type=float, default=1.0)
    args = parser.parse_args(argv)
    try:
        results = asyncio.run(report_demo(
            args.manifest, url=args.url, timeout_s=args.timeout,
        ))
    except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
        parser.exit(1, f"Trace 전송 실패: {exc}\n")
    print(f"Trace → RCA 전송 (가상 데이터) / 대상: {args.url}")
    failures = 0
    for result in results:
        if result["status"] == "accepted":
            response = result["response"]
            state = "기존 수신 확인" if result["cached"] else "수신 확인"
            print(f"{result['msg_id']}: {state}, 시도 {result['attempts']}회, "
                  f"level={response['level']}, incident_id={response['incident_id']}")
        else:
            failures += 1
            reason = result.get("reason", result["response"])
            print(f"{result['msg_id']}: {result['status']} / {reason}")
    if failures:
        parser.exit(1, "unknown은 RCA 실행 상태를 확인한 뒤 재시도하세요. "
                    "rejected는 표시된 거절 사유를 먼저 확인하세요.\n")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nTrace 전송을 중단했습니다. 다음 실행에서 저장된 카드로 다시 확인합니다.")