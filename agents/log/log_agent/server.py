"""Log MCP 서버 (:8102). 실행: python -m log_agent.server

환경 변수
  LOG_SOURCE            fake(기본) | loki
  LOKI_URL / LOKI_SELECTOR  LOG_SOURCE=loki 일 때. 선택자 기본 {app="$service"}
  LOKI_K8S_SELECTOR     K8s 이벤트(event exporter) 선택자. 기본 {job="k8s-events"} |= "$service"
  RCA_MCP_URL           카드를 보낼 RCA 서버 (기본 http://127.0.0.1:8105/mcp)
  METRIC_MCP_URL        에러가 지표에도 보이는지 물을 Metric 서버 (기본 http://127.0.0.1:8101/mcp, 빈 값이면 안 물음)
  TRACE_MCP_URL         로그 trace_id 를 확인할 Trace 서버 (기본 http://127.0.0.1:8103/mcp, 빈 값이면 안 물음)
  LOG_SERVICES          감시할 서비스, 쉼표로 구분 (기본 ts-order-service)
  LOG_FIXED_PREDICTION  mock 예측 'ts-order-service:15:0.82' (비우면 예측 카드 없음)
  LOG_MODEL             CNN 체크포인트 경로 (ml/train_log_cnn.py 출력 log_cnn.pt). 주면 고정 확률 대신 모델로 예측.
                        DATA_DIR 에 Drain3 상태가 없으면 학습 때 상태로 시작해 템플릿 번호를 맞춘다. torch 필요: pip install -e ".[ml]"
  LOG_HOST / LOG_PORT   기본 127.0.0.1 / 8102 (공용 서버 규칙: 로컬만, 팀원은 SSH 터널. 노트북 직접 접속은 LOG_HOST=0.0.0.0)
  DATA_DIR              증거 ID 번호 · Drain3 템플릿을 남길 곳 (기본 data)
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Annotated

import anyio
from pydantic import Field

from aiops_common.envelope import IdGen
from aiops_common.mcp_util import env_list, every, from_alias
from aiops_common.rca_client import McpRcaTransport, RcaClient
from mcp.server.fastmcp import FastMCP

from .agent import FixedLogPredictor, LogAgent
from .peers import McpMetricProbe, McpTraceChecker
from .source import FakeLogSource, LokiLogSource
from .templates import TemplateBook

DETECT_INTERVAL_S = 60
PREDICT_INTERVAL_S = 60


def build_server(agent: LogAgent) -> FastMCP:
    mcp = FastMCP("log", instructions="Log 에이전트: 로그 템플릿(Drain3) 빈도 증거 · 템플릿 원문", stateless_http=True)

    @mcp.tool(name="get_evidence", description="[from, to) 에서 평소 대비 늘어난 템플릿 상위 N")
    @from_alias
    async def get_evidence(
        service: str,
        from_: Annotated[str, Field(alias="from")],
        to: str,
        incident_id: str | None = None,
        top_n: int = 5,
        msg_id: str | None = None,
    ) -> dict:
        return await agent.get_evidence(service, incident_id, from_, to, top_n, msg_id)

    @mcp.tool(name="get_weak_precursors", description="[from, to) 에서 늘었지만 카드 기준에 못 미친 템플릿 (first_seen_at 포함)")
    @from_alias
    async def get_weak_precursors(
        service: str,
        from_: Annotated[str, Field(alias="from")],
        to: str,
        incident_id: str | None = None,
        top_n: int = 10,
        msg_id: str | None = None,
    ) -> dict:
        return await agent.get_weak_precursors(service, incident_id, from_, to, top_n, msg_id)

    @mcp.tool(name="get_templates", description="템플릿 번호 → 원문. 모르는 번호는 null")
    async def get_templates(template_ids: list[str]) -> dict:
        return agent.get_templates(template_ids)

    @mcp.tool(name="get_k8s_reasons", description="[from, to) 의 서비스 파드 K8s Warning 이벤트 reason (OOMKilling · BackOff · Evicted …)")
    @from_alias
    async def get_k8s_reasons(
        service: str, from_: Annotated[str, Field(alias="from")], to: str, msg_id: str | None = None,
    ) -> dict:
        return await agent.get_k8s_reasons(service, from_, to, msg_id)

    return mcp


def build_agent() -> LogAgent:
    if os.environ.get("LOG_SOURCE", "fake") == "loki":
        url = os.environ["LOKI_URL"]
        source = LokiLogSource(url, os.environ.get("LOKI_SELECTOR", '{app="$service"}'))
        k8s_events = LokiLogSource(url, os.environ.get("LOKI_K8S_SELECTOR", '{job="k8s-events"} |= "$service"'))
    else:
        source, k8s_events = FakeLogSource(), FakeLogSource()
    data = Path(os.environ.get("DATA_DIR", "data"))
    rca = RcaClient(McpRcaTransport(os.environ.get("RCA_MCP_URL", "http://127.0.0.1:8105/mcp")))
    metric_url = os.environ.get("METRIC_MCP_URL", "http://127.0.0.1:8101/mcp")
    trace_url = os.environ.get("TRACE_MCP_URL", "http://127.0.0.1:8103/mcp")
    state = data / "drain3_state.bin"
    if model := os.environ.get("LOG_MODEL"):
        from .model import CnnLogPredictor               # torch 는 모델을 쓸 때만 import
        predictor = CnnLogPredictor(model)
        if not state.exists() and predictor.drain_state:
            state.parent.mkdir(parents=True, exist_ok=True)
            state.write_bytes(predictor.drain_state)     # 학습 때 템플릿 번호(T0001…)를 그대로 이어 씀
    else:
        predictor = FixedLogPredictor(os.environ.get("LOG_FIXED_PREDICTION", ""))
    return LogAgent(
        source, rca,
        ids=IdGen("log", data / "log_ids.json"),
        book=TemplateBook(state),
        predictor=predictor,
        k8s_events=k8s_events,
        metric=McpMetricProbe(metric_url) if metric_url else None,
        trace=McpTraceChecker(trace_url) if trace_url else None,
    )


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    agent = build_agent()
    mcp = build_server(agent)
    services = env_list("LOG_SERVICES", "ts-order-service")

    async def detect_all():
        for s in services:
            await agent.detect(s)

    async def predict_all():
        for s in services:
            await agent.predict(s)

    async with anyio.create_task_group() as tg:
        tg.start_soon(every, DETECT_INTERVAL_S, detect_all, "detection")
        tg.start_soon(every, PREDICT_INTERVAL_S, predict_all, "prediction")
        mcp.settings.host = os.environ.get("LOG_HOST") or "127.0.0.1"
        mcp.settings.port = int(os.environ.get("LOG_PORT", 8102))
        await mcp.run_streamable_http_async()


if __name__ == "__main__":
    anyio.run(main)
