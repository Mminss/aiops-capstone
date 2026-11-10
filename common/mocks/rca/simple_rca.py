"""Log · Metric 개발용 가짜 RCA 서버 (:8105). RCA 담당의 mock 이 올라오면 그것을 쓴다.

봉투를 검사하고 incident_id 를 발급하기만 한다. 받은 카드는 로그로 찍는다.
실행: python common/mocks/rca/simple_rca.py
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from typing import Any

from mcp.server.fastmcp import FastMCP

from aiops_common.envelope import validate_card

log = logging.getLogger("mock-rca")
mcp = FastMCP("rca", host="0.0.0.0", port=int(os.environ.get("RCA_PORT", 8105)))
_open: dict[str, str] = {}  # 서비스 → 열린 incident_id
_seen: dict[str, dict] = {}  # msg_id → 앞 결과 (중복은 한 번만 처리)
_n = 0


def _handle(card: dict[str, Any], tool: str) -> dict:
    global _n
    if card["msg_id"] in _seen:
        return _seen[card["msg_id"]]
    errors = validate_card(card)
    rid = f"rca-res-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{len(_seen) + 1}"
    if errors:
        code = "unknown_field" if errors[0].startswith("unknown_field") else "invalid_envelope"
        return {"accepted": False, "msg_id": rid, "reply_to": card["msg_id"], "error": {"code": code, "message": errors}}
    log.info("%s %s", tool, json.dumps(card, ensure_ascii=False))
    if tool == "report_verification":
        res = {"accepted": True, "msg_id": rid, "reply_to": card["msg_id"]}
    else:
        service = card["service"]
        attached = service in _open
        if not attached:
            _n += 1
            _open[service] = f"INC-{datetime.now(timezone.utc):%Y%m%d}-{_n:03d}"
        res = {"accepted": True, "msg_id": rid, "reply_to": card["msg_id"], "incident_id": _open[service],
               "service": service, "level": 1, "attached": attached}
    _seen[card["msg_id"]] = res
    return res


@mcp.tool(name="report_evidence")
async def report_evidence(card: dict[str, Any]) -> dict:
    return _handle(card, "report_evidence")


@mcp.tool(name="report_verification")
async def report_verification(card: dict[str, Any]) -> dict:
    return _handle(card, "report_verification")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s")
    mcp.run(transport="streamable-http")
