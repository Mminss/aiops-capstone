"""Metric MCP 서버 (:8101). 실행: python -m metric_agent.server

환경 변수
  METRIC_SOURCE            fake(기본) | prometheus
  PROMETHEUS_URL           METRIC_SOURCE=prometheus 일 때
  RCA_MCP_URL              카드를 보낼 RCA 서버 (기본 http://127.0.0.1:8105/mcp)
  METRIC_SERVICES          감시할 서비스, 쉼표로 구분 (기본 ts-order-service)
  METRIC_FIXED_PREDICTION  mock 예측 'ts-order-service:10:0.78' (비우면 예측 카드 없음)
  METRIC_MODEL             PatchTST 체크포인트 경로 (ml/train_metric_forecast.py 출력 metric_patchtst.pt).
                           주면 고정 확률 대신 모델로 예측. torch 필요: pip install -e ".[ml]"
  METRIC_HOST / METRIC_PORT  기본 127.0.0.1 / 8101 (공용 서버 규칙: 로컬만, 팀원은 SSH 터널. 노트북 직접 접속은 METRIC_HOST=0.0.0.0)
  DATA_DIR                 증거 ID 번호를 남길 곳 (기본 data)
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Annotated, Any

import anyio
from pydantic import Field

from aiops_common.envelope import IdGen
from aiops_common.policy import Policy
from aiops_common.mcp_util import env_list, every, from_alias
from aiops_common.rca_client import McpRcaTransport, RcaClient
from mcp.server.fastmcp import FastMCP

from .agent import FixedPredictor, MetricAgent
from .source import FakeMetricSource, PrometheusMetricSource

DETECT_INTERVAL_S = 10
PREDICT_INTERVAL_S = 60


def build_server(agent: MetricAgent) -> FastMCP:
    mcp = FastMCP("metric", instructions="Metric 에이전트: SLO 소진율 · 지표 시계열 · 파드 작업 유형 · 조치 검증", stateless_http=True)

    @mcp.tool(name="get_burn_rate", description="SLO 소진율 배수. {availability: {1h,6h,3d}, latency: {...}}")
    async def get_burn_rate(service: str, msg_id: str | None = None) -> dict:
        return await agent.get_burn_rate(service, msg_id)

    @mcp.tool(name="get_series", description="[from, to) 시계열, 최대 1시간 (넘으면 최근 1시간). metrics: rps · error_rate · p99_ms · cpu_cores · mem_mib")
    @from_alias
    async def get_series(
        service: str,
        metrics: list[str],
        from_: Annotated[str, Field(alias="from")],
        to: str,
        step_s: int = 5,
        msg_id: str | None = None,
    ) -> dict:
        return await agent.get_series(service, metrics, from_, to, step_s, msg_id)

    @mcp.tool(name="get_baseline", description="지표별 평소 p50 · p95 와 at 직전 전조 (Knowledge 사건 정리용)")
    async def get_baseline(service: str, at: str, incident_id: str | None = None, msg_id: str | None = None) -> dict:
        return await agent.get_baseline(service, at, incident_id, msg_id)

    @mcp.tool(name="get_job_type", description="파드별 service | training | inference (파드 라벨 job_type)")
    async def get_job_type(service: str | None = None, pod: str | None = None, msg_id: str | None = None) -> dict:
        return await agent.get_job_type(service, pod, msg_id)

    @mcp.tool(name="start_verification", description="조치 검증 시작. t0 = 관찰 시작(롤아웃 완료), action_started_at = 실행 직전(없으면 t0). 결과는 t0 뒤 120초 안에 rca.report_verification 으로 보낸다")
    async def start_verification(
        incident_id: str,
        service: str,
        action_id: str,
        t0: str,
        target: str | None = None,
        parameters: dict[str, Any] | None = None,
        affected_services: list[str] | None = None,
        level: int | None = None,
        action_started_at: str | None = None,
    ) -> dict:
        return agent.start_verification(
            incident_id, service, action_id, target or "", parameters or {}, t0, affected_services or [service], level or 0,
            action_started_at)

    return mcp


def build_agent() -> MetricAgent:
    if os.environ.get("METRIC_SOURCE", "fake") == "prometheus":
        source = PrometheusMetricSource(os.environ["PROMETHEUS_URL"])
    else:
        source = FakeMetricSource()
    rca = RcaClient(McpRcaTransport(os.environ.get("RCA_MCP_URL", "http://127.0.0.1:8105/mcp")))
    ids = IdGen("metric", Path(os.environ.get("DATA_DIR", "data")) / "metric_ids.json")
    policy = Policy()
    if model := os.environ.get("METRIC_MODEL"):
        from .forecast import PatchTSTPredictor          # torch 는 모델을 쓸 때만 import
        predictor = PatchTSTPredictor(model, source, policy)
    else:
        predictor = FixedPredictor(os.environ.get("METRIC_FIXED_PREDICTION", ""))
    return MetricAgent(source, rca, policy=policy, ids=ids, predictor=predictor)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    agent = build_agent()
    mcp = build_server(agent)
    services = env_list("METRIC_SERVICES", "ts-order-service")

    async def detect_all():
        for s in services:
            await agent.detect(s)

    async def predict_all():
        for s in services:
            await agent.predict(s)

    async with anyio.create_task_group() as tg:
        tg.start_soon(every, DETECT_INTERVAL_S, detect_all, "detection")
        tg.start_soon(every, PREDICT_INTERVAL_S, predict_all, "prediction")
        mcp.settings.host = os.environ.get("METRIC_HOST") or "127.0.0.1"
        mcp.settings.port = int(os.environ.get("METRIC_PORT", 8101))
        await mcp.run_streamable_http_async()


if __name__ == "__main__":
    anyio.run(main)
