"""RCA로 카드를 보내는 쪽 (rca.report_evidence · rca.report_verification).

규칙 (8번 안건 추천안): 호출 상한 10초, 같은 msg_id로 1회 재시도, 넘으면 "확인 불가"로 기록하고 진행.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Protocol

log = logging.getLogger(__name__)

TOOL_REPORT_EVIDENCE = "report_evidence"          # 문서 표기 rca.report_evidence (7번 안건: 등록 이름은 점 없이)
TOOL_REPORT_VERIFICATION = "report_verification"  # 문서 표기 rca.report_verification

MAX_CALL_S = 10  # 재시도 포함 호출 총합 상한
TOOL_TIMEOUT_S = {TOOL_REPORT_EVIDENCE: 1, TOOL_REPORT_VERIFICATION: 1}  # 명세 3절 도구별 값


class RcaTransport(Protocol):
    async def call(self, tool: str, card: dict[str, Any]) -> dict[str, Any]: ...


class McpRcaTransport:
    """RCA MCP 서버(streamable HTTP)를 부른다. RCA 도구는 인자 하나 `card` 로 봉투를 받는다."""

    def __init__(self, url: str):
        self.url = url

    async def call(self, tool: str, card: dict[str, Any]) -> dict[str, Any]:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client

        # terminate_on_close=False: 닫을 때 세션 삭제 요청이 5초쯤 걸려 1초 상한에 걸린다. 세션은 RCA 쪽 유휴 만료로 정리됨
        async with (
            streamablehttp_client(self.url, terminate_on_close=False) as (read, write, _),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            result = await session.call_tool(tool, {"card": card})
        if result.structuredContent is not None:
            return result.structuredContent
        text = "".join(getattr(c, "text", "") for c in result.content)
        return json.loads(text)


class IncidentTracker:
    """RCA가 준 incident_id 를 서비스별로 기억했다가 같은 장애 카드에 채운다."""

    def __init__(self, ttl_s: float = 1800):
        self.ttl_s = ttl_s
        self._by_service: dict[str, tuple[str, float]] = {}

    def get(self, service: str) -> str | None:
        item = self._by_service.get(service)
        if item and time.monotonic() - item[1] < self.ttl_s:
            return item[0]
        self._by_service.pop(service, None)
        return None

    def remember(self, service: str, incident_id: str | None) -> None:
        if incident_id:
            self._by_service[service] = (incident_id, time.monotonic())

    def forget(self, service: str) -> None:
        self._by_service.pop(service, None)


class RcaClient:
    def __init__(
        self,
        transport: RcaTransport,
        timeouts_s: dict[str, float] | None = None,
        incidents: IncidentTracker | None = None,
    ):
        self.transport = transport
        self.timeouts_s = {**TOOL_TIMEOUT_S, **(timeouts_s or {})}
        self.incidents = incidents or IncidentTracker()

    async def _call(
        self, tool: str, card: dict[str, Any], *, deadline: float | None = None,
    ) -> dict[str, Any] | None:
        timeout = min(self.timeouts_s.get(tool, MAX_CALL_S), MAX_CALL_S)
        loop = asyncio.get_running_loop()
        own_deadline = loop.time() + MAX_CALL_S
        deadline = min(deadline, own_deadline) if deadline is not None else own_deadline
        try:
            async with asyncio.timeout_at(deadline):
                for attempt in (1, 2):  # 같은 msg_id 로 1회 재시도. 재시도도 같은 총 시간 예산을 쓴다.
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        break
                    try:
                        return await asyncio.wait_for(
                            self.transport.call(tool, card), min(timeout, remaining),
                        )
                    except Exception as e:
                        log.warning("%s 실패 (%d/2) msg_id=%s: %r", tool, attempt, card["msg_id"], e)
        except TimeoutError:
            log.warning("%s 재시도 포함 호출 총합 %s초 초과", tool, MAX_CALL_S)
        log.error("확인 불가: %s msg_id=%s", tool, card["msg_id"])
        return None

    async def report_evidence(self, card: dict[str, Any]) -> dict[str, Any] | None:
        """detection · prediction · evidence 카드. incident_id 는 비어 있으면 아는 값으로 채운다."""
        deadline = asyncio.get_running_loop().time() + MAX_CALL_S
        service = card["service"]
        if card.get("incident_id") is None:
            card = {**card, "incident_id": self.incidents.get(service)}
        res = await self._call(TOOL_REPORT_EVIDENCE, card, deadline=deadline)
        if res and not res.get("accepted") and (res.get("error") or {}).get("code") == "unknown_incident":
            # RCA가 모르는 장애 (이미 끝났거나 RCA 재시작) → 새 카드로 다시 보낸다
            self.incidents.forget(service)
            res = await self._call(
                TOOL_REPORT_EVIDENCE, {**card, "incident_id": None}, deadline=deadline,
            )
        if res and res.get("accepted"):
            self.incidents.remember(service, res.get("incident_id"))
        elif res:
            log.error("RCA 거절 msg_id=%s: %s", card["msg_id"], res.get("error"))
        return res

    async def report_verification(self, card: dict[str, Any]) -> dict[str, Any] | None:
        res = await self._call(TOOL_REPORT_VERIFICATION, card)
        if res and not res.get("accepted"):
            log.error("RCA 거절 msg_id=%s: %s", card["msg_id"], res.get("error"))
        return res
