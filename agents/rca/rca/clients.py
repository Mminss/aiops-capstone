"""다른 에이전트 도구 호출. 실패하면 None을 돌려주고 "확인 불가"만 남긴다 — RCA는 죽지 않는다.

    from rca import clients
    clients.call("metric", "get_burn_rate", service="ts-order-service")
    clients.call("metric", "get_series", service="ts-order-service", metrics=["cpu_cores", "mem_mib"],
                 step_s=5, **{"from": t0, "to": t1})
    clients.call("metric", "start_verification", incident_id=inc_id, action_id="A3",
                 service="ts-order-service", t0=t0)      # target·parameters 등은 합의 후
    clients.call("log", "get_evidence", incident_id=inc_id, service=..., **{"from": t0, "to": t1})

`from`은 파이썬 예약어라 **{"from": ...}로 넘긴다. 서버 안(이벤트 루프 안)에서는 await acall(...).
"""
import functools
import json
import os
from typing import Any

import anyio
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from rca.logline import say

DEFAULT_URLS = {
    "metric": "http://localhost:8101/mcp",
    "log": "http://localhost:8102/mcp",
    "trace": "http://localhost:8103/mcp",
    "knowledge": "http://localhost:8104/mcp",
}
MAX_TIMEOUT_S = 10      # SPEC 3절: 기본 5초, 재시도 포함 총합 10초, 1회 재시도
RETRIES = 1


def url_for(agent: str) -> str:
    return os.environ.get(f"{agent.upper()}_MCP_URL", DEFAULT_URLS[agent])


async def _call_once(url: str, tool: str, args: dict) -> Any:
    async with streamablehttp_client(url, terminate_on_close=False) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool(tool, args)
    text = next((c.text for c in result.content if getattr(c, "type", None) == "text"), None)
    if result.isError:
        raise RuntimeError(text or "tool error")
    if text is None:
        return result.structuredContent
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


async def acall(agent: str, tool: str, timeout_s: float = 5, **args) -> Any | None:
    url = url_for(agent)
    timeout_s = min(timeout_s, MAX_TIMEOUT_S)
    deadline = anyio.current_time() + MAX_TIMEOUT_S
    reason = ""
    try:
        with anyio.fail_after(MAX_TIMEOUT_S):
            for _ in range(1 + RETRIES):
                remaining = deadline - anyio.current_time()
                if remaining <= 0:
                    reason = f"재시도 포함 호출 총합 {MAX_TIMEOUT_S}초 초과"
                    break
                try:
                    with anyio.fail_after(min(timeout_s, remaining)):
                        return await _call_once(url, tool, args)
                except TimeoutError:
                    reason = f"{min(timeout_s, remaining)}초 타임아웃"
                except Exception as e:
                    reason = _first_cause(e)
    except TimeoutError:
        reason = f"재시도 포함 호출 총합 {MAX_TIMEOUT_S}초 초과"
    say(f"{agent}.{tool} 확인 불가 ({reason})")
    return None


def call(agent: str, tool: str, timeout_s: float = 5, **args) -> Any | None:
    """동기 버전. 이벤트 루프 밖(스크립트·테스트)에서 쓴다."""
    return anyio.run(functools.partial(acall, agent, tool, timeout_s, **args))


def _first_cause(e: BaseException) -> str:
    while isinstance(e, BaseExceptionGroup) and e.exceptions:
        e = e.exceptions[0]
    return f"{type(e).__name__}: {e}"
