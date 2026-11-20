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

MCP 도구
  search_cases      RCA가 원인을 추론할 때 과거 유사 사례를 최대 3건 검색
  store_evaluation  장애 종료 후 RCA 평가 결과 저장.
                    같은 incident_id로 다시 호출하면 기존 결과 정정
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from aiops_common.envelope import IdGen
from mcp.server.fastmcp import FastMCP

from .agent import KnowledgeAgent
from .store import DEFAULT_DB, KnowledgeStore


def build_server(agent: KnowledgeAgent) -> FastMCP:
    mcp = FastMCP(
        "knowledge",
        instructions="과거 유사 장애 사례 검색과 RCA 평가 결과 저장",
        stateless_http=True,
    )

    @mcp.tool(name="search_cases", description="과거 유사 사례 최대 3건을 EV-15로 반환")
    async def search_cases(service: str, query: str, incident_id: str | None = None,
                           version: str | None = None, config_version: str | None = None,
                           msg_id: str | None = None) -> dict:
        return agent.search_cases(service, query, incident_id, version, config_version, msg_id)

    @mcp.tool(name="store_evaluation", description="종료된 장애 평가 저장. 같은 incident_id는 정정. symptom(증상 문장)을 주면 검색에 쓰인다")
    async def store_evaluation(
        incident_id: str, service: str, opened_at: str, resolved_at: str,
        cause: str, action_id: str, outcome: int, confidence: float | None = None,
        recovery_s: float | None = None, refuted_causes: list[str] | None = None,
        actions: list[dict[str, Any]] | None = None,
        evidence_refs: list[dict[str, Any]] | None = None,
        version: str | None = None, config_version: str | None = None,
        ground_truth_cause: str | None = None, status: str = "resolved",
        symptom: str | None = None,
        msg_id: str | None = None,
    ) -> dict:
        return agent.store_evaluation(locals())

    return mcp


def build_agent() -> KnowledgeAgent:
    database_url = os.environ.get("KNOWLEDGE_DB_URL", f"sqlite:///{DEFAULT_DB}")
    data_dir = Path(os.environ.get("DATA_DIR", Path(DEFAULT_DB).parent))
    store = KnowledgeStore(database_url)
    store.seed()
    return KnowledgeAgent(store, IdGen("knowledge", data_dir / "knowledge_ids.json"))


async def main() -> None:
    mcp = build_server(build_agent())
    mcp.settings.host = os.environ.get("KNOWLEDGE_HOST") or "127.0.0.1"
    mcp.settings.port = int(os.environ.get("KNOWLEDGE_PORT", 8104))
    await mcp.run_streamable_http_async()


if __name__ == "__main__":
    import anyio
    anyio.run(main)

