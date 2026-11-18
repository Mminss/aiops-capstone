"""다른 에이전트의 MCP 조회 도구를 부르는 쪽.

규칙 (8번 안건): 도구별 타임아웃(상한 10초), 1회 재시도, 넘으면 "확인 불가"로 기록하고 None.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

log = logging.getLogger(__name__)

MAX_CALL_S = 10


async def call_once(url: str, tool: str, args: dict[str, Any]) -> Any:
    """MCP 서버(streamable HTTP)의 도구 하나를 부르고 결과 JSON 을 돌려준다. 도구 오류면 RuntimeError."""
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    # terminate_on_close=False: 닫을 때 세션 삭제 요청이 5초쯤 걸려 짧은 상한에 걸린다. 세션은 상대 쪽 유휴 만료로 정리됨
    async with (
        streamablehttp_client(url, terminate_on_close=False) as (read, write, _),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        result = await session.call_tool(tool, args)
    text = "".join(getattr(c, "text", "") for c in result.content)
    if result.isError:
        raise RuntimeError(text or f"{tool} 도구 오류")
    if result.structuredContent is not None:
        return result.structuredContent
    return json.loads(text)


async def call_tool(url: str, tool: str, args: dict[str, Any], timeout_s: float = 5) -> Any | None:
    """call_once + 타임아웃 + 1회 재시도. 실패하면 None (부르는 쪽은 "확인 불가"로 진행)."""
    timeout_s = min(timeout_s, MAX_CALL_S)
    for attempt in (1, 2):
        try:
            return await asyncio.wait_for(call_once(url, tool, args), timeout_s)
        except Exception as e:  # noqa: BLE001 — 실패 이유와 상관없이 같은 규칙
            log.warning("%s 실패 (%d/2) %s: %r", tool, attempt, url, e)
    log.error("확인 불가: %s %s", tool, url)
    return None
