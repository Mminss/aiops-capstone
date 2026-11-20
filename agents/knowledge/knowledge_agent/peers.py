"""장애 종료 후 Log · Metric · Trace 정리 자료 수집 (Knowledge 가 MCP 클라이언트가 되는 부분).

store_evaluation 을 저장한 뒤 서버가 뒤에서 Collector.collect() 를 한 번 돌린다. RCA 응답은 기다리게 하지 않는다.
결과는 environment_observation 에 observation_type 별로 한 행씩 남는다.

  observation_type     부르는 도구                     구간
  log_templates        log.get_templates              사례의 template_ids (없으면 skipped)
  log_weak_precursors  log.get_weak_precursors        [opened_at − 15분, resolved_at)  명세 5절. first_seen_at 으로 사건 몇 분 전부터 늘었는지 본다
  metric_baseline      metric.get_baseline            at = opened_at (기준 기간·전조 구간은 Metric 이 policy 로 정함)
  trace_summary        trace.get_incident_summary     [opened_at, resolved_at)

value = {"status": "ok" | "unavailable" | "skipped", "args": 보낸 인자, "result": 응답 context (get_templates 는 사전 그대로)}
15분 = 사건 종료 후 전조를 찾으려고 opened_at 앞을 거슬러 보는 범위 (lookback). 명세 5절 · 통합 명세 3절 값.
Log 모델의 예측 horizon(앞으로 몇 분 뒤를 맞히나, 지금 HORIZON_MIN=5)과는 다른 값이다.

공통 규칙: 호출 상한 10초, 1회 재시도, 넘으면 "확인 불가"(unavailable)로 기록하고 다음 것으로 진행.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import timedelta
from typing import Any, Awaitable, Callable

from aiops_common.envelope import to_iso

from .store import KnowledgeStore

log = logging.getLogger("knowledge.peers")

MAX_CALL_S = 10
LOG_PRECURSOR_LOOKBACK = timedelta(minutes=15)  # 사후 전조 조회 범위: from = opened_at − 15분 (명세 5절). Log 예측 horizon 과 별개
URL_ENV = {
    "log": ("LOG_MCP_URL", "http://127.0.0.1:8102/mcp"),
    "metric": ("METRIC_MCP_URL", "http://127.0.0.1:8101/mcp"),
    "trace": ("TRACE_MCP_URL", "http://127.0.0.1:8103/mcp"),
}

# (agent, tool, args) → 응답 dict, 확인 불가면 None. 테스트에서는 가짜 함수를 넣는다.
PeerCall = Callable[[str, str, dict[str, Any]], Awaitable[dict[str, Any] | None]]


class McpPeers:
    """Log · Metric · Trace MCP 서버(streamable HTTP)를 부른다."""

    def __init__(self, urls: dict[str, str] | None = None, timeout_s: float = 5):
        self.urls = urls or {agent: os.environ.get(env, default) for agent, (env, default) in URL_ENV.items()}
        self.timeout_s = min(timeout_s, MAX_CALL_S)

    async def __call__(self, agent: str, tool: str, args: dict[str, Any]) -> dict[str, Any] | None:
        url = self.urls.get(agent)
        if not url:
            log.error("[knowledge] %s.%s 확인 불가: 주소 없음", agent, tool)
            return None
        for attempt in (1, 2):
            try:
                return await asyncio.wait_for(self._once(url, tool, args), self.timeout_s)
            except Exception as e:  # noqa: BLE001 — 실패 이유와 상관없이 같은 규칙
                log.warning("[knowledge] %s.%s 실패 (%d/2): %r", agent, tool, attempt, e)
        log.error("[knowledge] %s.%s 확인 불가", agent, tool)
        return None

    @staticmethod
    async def _once(url: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client

        # terminate_on_close=False: 닫을 때 세션 삭제 요청이 오래 걸릴 수 있다 (common/aiops_common/rca_client.py 와 같은 이유)
        async with (
            streamablehttp_client(url, terminate_on_close=False) as (read, write, _),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            result = await session.call_tool(tool, args)
        text = "".join(getattr(c, "text", "") for c in result.content)
        if result.isError:
            raise RuntimeError(text or "tool error")
        return json.loads(text) if text else (result.structuredContent or {})


def _result(response: dict[str, Any]) -> Any:
    """봉투 응답이면 context 만 (msg_id 등은 버림), 아니면 그대로."""
    if "context" in response and "type" in response:
        return response["context"]
    return response


class Collector:
    def __init__(self, store: KnowledgeStore, call: PeerCall):
        self.store = store
        self.call = call
        self._tasks: set[asyncio.Task] = set()

    def start(self, incident_id: str) -> asyncio.Task:
        """뒤에서 collect 를 돌린다. 실패해도 store_evaluation 응답에는 영향 없음."""
        task = asyncio.create_task(self.collect(incident_id))
        self._tasks.add(task)
        task.add_done_callback(self._done)
        return task

    def _done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception():
            log.error("[knowledge] 정리 자료 수집 실패: %r", task.exception())

    async def wait(self) -> None:
        """테스트용: 돌고 있는 수집이 끝날 때까지."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def collect(self, incident_id: str) -> dict[str, str]:
        """정리 자료 4가지를 모아 저장하고 {observation_type: status} 를 돌려준다."""
        window = self.store.incident_window(incident_id)
        if window is None:
            log.warning("[knowledge] %s 정리 자료 수집 건너뜀: 저장된 장애 없음", incident_id)
            return {}
        service, opened, resolved = window["service"], window["opened_at"], window["resolved_at"]

        plan: dict[str, tuple[str, str, dict[str, Any]] | None] = {
            "log_templates": ("log", "get_templates", {"template_ids": window["template_ids"]})
            if window["template_ids"] else None,
            "log_weak_precursors": ("log", "get_weak_precursors", {
                "service": service, "incident_id": incident_id,
                "from": to_iso(opened - LOG_PRECURSOR_LOOKBACK), "to": to_iso(resolved),
            }),
            "metric_baseline": ("metric", "get_baseline", {
                "service": service, "incident_id": incident_id, "at": to_iso(opened),
            }),
            "trace_summary": ("trace", "get_incident_summary", {
                "service": service, "incident_id": incident_id,
                "from": to_iso(opened), "to": to_iso(resolved),
            }),
        }

        async def run(step: tuple[str, str, dict[str, Any]] | None) -> dict[str, Any]:
            if step is None:
                return {"status": "skipped", "args": None, "result": None}
            agent, tool, args = step
            response = await self.call(agent, tool, args)
            if response is None:
                return {"status": "unavailable", "args": args, "result": None}
            return {"status": "ok", "args": args, "result": _result(response)}

        values = await asyncio.gather(*(run(step) for step in plan.values()))
        rows = dict(zip(plan, values))
        self.store.replace_observations(incident_id, rows)
        status = {name: row["status"] for name, row in rows.items()}
        log.info("[knowledge] %s 정리 자료 저장: %s", incident_id, status)
        return status
