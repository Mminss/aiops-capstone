"""Knowledge MCP 서버 (:8104).

레포 루트에서 실행:
  PYTHONPATH=.:agents/knowledge .venv/bin/python -m knowledge_agent.server

환경 변수
  KNOWLEDGE_DB_URL  DB 연결 주소.
                    기본 sqlite:///agents/knowledge/data/knowledge_structured.db
                    PostgreSQL 예:
                    postgresql+psycopg://user:password@host:5432/knowledge
  KNOWLEDGE_HOST    MCP 서버 호스트 (기본 127.0.0.1 — 공용 서버 규칙: 로컬만, 팀원은 SSH 터널. 노트북 직접 접속은 0.0.0.0)
  KNOWLEDGE_PORT    MCP 서버 포트 (기본 8104)
  DATA_DIR          증거 ID와 메시지 ID 번호를 저장할 위치
                    기본 agents/knowledge/data
  LOG_MCP_URL · METRIC_MCP_URL · TRACE_MCP_URL
                    장애 종료 후 정리 자료를 가져올 주소 (기본 127.0.0.1:8102 · 8101 · 8103 /mcp)
  KNOWLEDGE_PEER_TIMEOUT_S  위 호출 타임아웃 (기본 5, 상한 10)
  KNOWLEDGE_RETRIEVAL  auto(기본) · hybrid · structured. 하이브리드 검색 사용 여부 (hybrid.py)
  KNOWLEDGE_EMBED_MODEL · KNOWLEDGE_EMBED_CACHE  임베딩 모델과 모델 파일 위치 (embedding.py)

MCP 도구
  search_cases      RCA가 원인을 추론할 때 과거 유사 사례를 최대 3건 검색
  store_evaluation  장애 종료 후 RCA 평가 결과 저장.
                    같은 incident_id로 다시 호출하면 기존 결과 정정.
                    응답한 뒤 뒤에서 Log·Metric·Trace 정리 자료를 모은다 (peers.py)

잘못된 입력은 MCP 도구 오류가 아니라 RCA 명세 2절 거절 모양으로 답한다:
  {"accepted": false, "msg_id", "reply_to", "error": {"code", "field", "message"}}
  code: invalid_value(형식·값 목록 위반). 필수 인자 누락·타입 오류는 MCP 인자 검증이 먼저 막아 isError로 나간다

요청마다 로그 한 줄 (통합 테스트 기록용): 받은 시각·보낸 시각(UTC)·incident_id·받은 msg_id·응답 msg_id·결과
  [knowledge] search_cases 받음=…Z 보냄=…Z (12ms) ts-order-service INC-… msg_id=rca-… → knowledge-… structured 사례 3건 INC-…,INC-…
  하이브리드면 같은 요청의 정형 검색 상위 3건과 비교를 붙인다:
  … → knowledge-… hybrid 사례 3건 INC-a,INC-b,INC-c | 정형 INC-a,INC-x,INC-b 다름   (같음 · 순서만 다름 · 다름)
"""
from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any

from aiops_common.envelope import IdGen, now_utc, to_iso
from mcp.server.fastmcp import FastMCP

from .agent import KnowledgeAgent, Rejected
from .hybrid import build_retriever
from .peers import Collector, McpPeers
from .store import DEFAULT_DB, KnowledgeStore

log = logging.getLogger("knowledge.server")


def compare(found: list[str], structured: list[str]) -> str:
    """하이브리드 상위 3건과 정형 상위 3건이 같은가: 같음 · 순서만 다름 · 다름."""
    if found == structured:
        return "같음"
    return "순서만 다름" if set(found) == set(structured) else "다름"


def log_request(tool: str, received, started: float, service: str | None, incident_id: str | None,
                msg_id: str | None, result: dict, structured: list[str] | None = None) -> None:
    """통합 테스트 기록용 한 줄: 받은·보낸 시각과 결과. 거절은 warning.

    structured: 하이브리드로 답했을 때 같은 요청의 정형 검색 상위 3건 (#70 비교용). 정형으로 답했으면 None.
    """
    if result.get("accepted") is False:
        error = result.get("error") or {}
        outcome, level = f"거절 {error.get('field')}: {error.get('message')}", logging.WARNING
    elif tool == "search_cases":
        found = [item.get("data", {}).get("past_incident_id") for item in result.get("evidence") or []]
        retrieval = (result.get("context") or {}).get("retrieval", "-")
        outcome, level = f"{retrieval} 사례 {len(found)}건 {','.join(found)}".rstrip(), logging.INFO
        if structured is not None:
            outcome += f" | 정형 {','.join(structured) or '-'} {compare(found, structured)}"
    elif result.get("stored") is False:
        outcome, level = f"저장 안 함 {result.get('reason')}", logging.INFO
    else:
        outcome, level = f"저장 {result.get('knowledge_id')}", logging.INFO
    log.log(level, "[knowledge] %s 받음=%s 보냄=%s (%dms) %s %s msg_id=%s → %s %s",
            tool, to_iso(received), to_iso(now_utc()), round((time.perf_counter() - started) * 1000),
            service, incident_id, msg_id, result.get("msg_id") or "-", outcome)


def build_server(agent: KnowledgeAgent, collector: Collector | None = None) -> FastMCP:
    """collector 가 있으면 store_evaluation 저장 뒤 정리 자료 수집을 뒤에서 시작한다."""
    mcp = FastMCP(
        "knowledge",
        instructions="과거 유사 장애 사례 검색과 RCA 평가 결과 저장",
        stateless_http=True,
    )

    @mcp.tool(name="search_cases", description="과거 유사 사례 최대 3건을 EV-15로 반환. ev_codes(증거 코드 목록)를 주면 query 에서 짐작하지 않고 그것을 쓴다")
    async def search_cases(service: str, query: str, incident_id: str | None = None,
                           version: str | None = None, config_version: str | None = None,
                           msg_id: str | None = None, ev_codes: list[str] | None = None) -> dict:
        received, started = now_utc(), time.perf_counter()
        try:
            result = agent.search_cases(service, query, incident_id, version, config_version, msg_id, ev_codes)
        except Rejected as error:
            result = agent.reject(error, service, msg_id)
        structured = None
        if (result.get("context") or {}).get("retrieval") == "hybrid":  # 정형이었다면 무엇이 나왔을지 로그에만 (#70)
            structured = agent.structured_ids(service, query, version, config_version, ev_codes)
        log_request("search_cases", received, started, service, incident_id, msg_id, result, structured)
        return result

    @mcp.tool(name="store_evaluation", description="종료된 장애 평가 저장. 같은 incident_id는 정정. symptom(증상 문장)을 주면 검색에 쓰인다")
    async def store_evaluation(
        incident_id: str, service: str, opened_at: str, resolved_at: str,
        cause: str, action_id: str, outcome: int, confidence: float | None = None,
        executed: bool | None = None,
        recovery_s: float | None = None, refuted_causes: list[str] | None = None,
        actions: list[dict[str, Any]] | None = None,
        evidence_refs: list[dict[str, Any]] | None = None,
        version: str | None = None, config_version: str | None = None,
        ground_truth_cause: str | None = None, status: str = "resolved",
        symptom: str | None = None,
        msg_id: str | None = None,
    ) -> dict:
        payload = {k: v for k, v in locals().items() if k not in ("agent", "collector")}  # 바깥 변수는 빼고 인자만
        received, started = now_utc(), time.perf_counter()
        try:
            result = agent.store_evaluation(payload)
        except Rejected as error:  # 재시도해도 같은 결과라 isError 대신 어느 칸이 틀렸는지 돌려준다
            result = agent.reject(error, service, msg_id)
        else:
            if collector is not None and result.get("stored", True):
                collector.start(incident_id)
        log_request("store_evaluation", received, started, service, incident_id, msg_id, result)
        return result

    return mcp


def build_agent() -> KnowledgeAgent:
    database_url = os.environ.get("KNOWLEDGE_DB_URL", f"sqlite:///{DEFAULT_DB}")
    data_dir = Path(os.environ.get("DATA_DIR", Path(DEFAULT_DB).parent))
    store = KnowledgeStore(database_url)
    store.seed()
    # 하이브리드 검색 (KNOWLEDGE_RETRIEVAL, hybrid.py). 모델을 못 쓰면 None → 구조화 검색만
    return KnowledgeAgent(store, IdGen("knowledge", data_dir / "knowledge_ids.json"), build_retriever(store))


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    agent = build_agent()
    peers = McpPeers(timeout_s=float(os.environ.get("KNOWLEDGE_PEER_TIMEOUT_S", 5)))
    mcp = build_server(agent, Collector(agent.store, peers))
    mcp.settings.host = os.environ.get("KNOWLEDGE_HOST") or "127.0.0.1"
    mcp.settings.port = int(os.environ.get("KNOWLEDGE_PORT", 8104))
    await mcp.run_streamable_http_async()


if __name__ == "__main__":
    import anyio
    anyio.run(main)

