from __future__ import annotations

import pytest
from aiops_common.envelope import IdGen, validate_card
from knowledge_agent.agent import KnowledgeAgent
from knowledge_agent.models import Action, EnvironmentObservation, Incident, KnowledgeRecord, Resource, Service
from knowledge_agent.server import build_server
from knowledge_agent.store import KnowledgeStore
from mcp.shared.memory import create_connected_server_and_client_session as Client
from sqlalchemy import inspect, select


@pytest.fixture
def store(tmp_path):
    value = KnowledgeStore(f"sqlite:///{tmp_path / 'knowledge.db'}")
    value.seed()
    return value


@pytest.fixture
def agent(store, tmp_path):
    return KnowledgeAgent(store, IdGen("knowledge", tmp_path / "ids.json"))


def test_structured_db_has_six_spec_tables(store):
    assert set(inspect(store.engine).get_table_names()) == {
        "service", "resource", "incident", "environment_observation", "action", "knowledge_record",
    }


def test_search_cases_returns_ranked_ev15_card(agent):
    result = agent.search_cases(
        "ts-order-service", "connection pool exhausted p99 latency", "INC-20261113-001",
        version="v1.0.0", config_version="cfg-17", msg_id="rca-req-1",
    )
    assert validate_card(result) == []
    assert result["reply_to"] == "rca-req-1"
    assert result["context"]["retrieval"] == "structured"
    assert len(result["evidence"]) <= 3
    first = result["evidence"][0]
    assert first["ev_code"] == "EV-15"
    assert first["data"]["cause"] == "connection_pool_exhaustion"
    assert first["data"]["context_match"] == {"version": True, "config_version": True}


def test_store_evaluation_inserts_then_updates_same_incident(agent, store):
    payload = {
        "incident_id": "INC-20261113-001", "service": "ts-order-service",
        "opened_at": "2026-11-13T01:00:00.000Z", "resolved_at": "2026-11-13T01:02:00.000Z",
        "cause": "memory_leak", "action_id": "A3", "outcome": 1, "confidence": 0.9,
        "recovery_s": 120, "evidence_refs": [
            {"source": "log", "evidence_id": "log-ev-7", "usage": "selected", "template_id": "T0311"}
        ],
    }
    first = agent.store_evaluation(payload)
    second = agent.store_evaluation({**payload, "outcome": 0, "confidence": 0.7})
    assert first["knowledge_id"] == second["knowledge_id"]
    with store.sessions() as session:
        incident = session.get(Incident, payload["incident_id"])
        record = session.scalar(select(KnowledgeRecord).where(KnowledgeRecord.incident_id == incident.incident_id))
        assert len(incident.actions) == 1 and incident.actions[0].outcome == 0
        assert record.validation_status == "candidate"
        assert record.content["template_ids"] == ["T0311"]


@pytest.mark.parametrize("change", [
    {"incident_id": "INC-1"}, {"cause": "unknown"}, {"outcome": 2},
])
def test_store_evaluation_rejects_invalid_values(agent, change):
    payload = {
        "incident_id": "INC-20261113-001", "service": "ts-order-service",
        "opened_at": "2026-11-13T01:00:00.000Z", "resolved_at": "2026-11-13T01:02:00.000Z",
        "cause": "memory_leak", "action_id": "A3", "outcome": 1,
    }
    with pytest.raises(ValueError):
        agent.store_evaluation({**payload, **change})


async def test_mcp_contract(agent):
    async with Client(build_server(agent)) as client:
        assert {tool.name for tool in (await client.list_tools()).tools} == {"search_cases", "store_evaluation"}
        found = await client.call_tool("search_cases", {
            "service": "ts-order-service", "incident_id": "INC-20261113-001",
            "query": "memory rising OOMKilled", "msg_id": "rca-req-2",
        })
        assert not found.isError and '"source":"knowledge"' in found.content[0].text.replace(" ", "")
        saved = await client.call_tool("store_evaluation", {
            "incident_id": "INC-20261113-001", "service": "ts-order-service",
            "opened_at": "2026-11-13T01:00:00.000Z", "resolved_at": "2026-11-13T01:02:00.000Z",
            "cause": "memory_leak", "action_id": "A3", "outcome": 1,
        })
        assert not saved.isError and '"accepted":true' in saved.content[0].text.replace(" ", "")



BASE = {
    "incident_id": "INC-20261116-001", "service": "ts-order-service",
    "opened_at": "2026-11-16T01:00:00.000Z", "resolved_at": "2026-11-16T01:02:00.000Z",
    "cause": "connection_pool_exhaustion", "action_id": "A1", "outcome": 1, "confidence": 0.9,
}


def test_korean_query_ranks_matching_cause_first(agent):
    """리뷰 2: RCA query는 한국어 detail. 같은 서비스 사례가 동점이 되어 시드 순서로 나오면 안 된다."""
    # 영어 토큰(p99, OOMKilled)이 섞이면 예전 정규식으로도 우연히 맞으므로 한국어만으로 확인
    result = agent.search_cases("ts-order-service", "커넥션 풀 고갈 · 지연 급증", "INC-20261116-001")
    assert result["evidence"][0]["data"]["cause"] == "connection_pool_exhaustion"
    result = agent.search_cases("ts-order-service", "배포 직후 오류율 증가")
    assert result["evidence"][0]["data"]["cause"] == "deploy_regression"


async def test_store_evaluation_accepts_side_effect_list(agent, store):
    """리뷰 1: Metric 검증 결과의 side_effect는 영향받은 서비스 목록."""
    actions = [{"action_id": "A1", "t0": "2026-11-16T01:00:30.000Z", "outcome": 1, "reward": 0.8,
                "side_effect": ["ts-order-mysql"]}]
    async with Client(build_server(agent)) as client:
        saved = await client.call_tool("store_evaluation", {**BASE, "actions": actions})
        assert not saved.isError, saved.content[0].text
    agent.store_evaluation({**BASE, "actions": [{**actions[0], "side_effect": False}]})  # 명세 예시 bool도 그대로
    with store.sessions() as session:
        assert session.get(Incident, BASE["incident_id"]).actions[0].side_effect is False


async def test_stored_symptom_is_searchable(agent):
    """리뷰 3: RCA가 넘긴 증상 문장으로 저장한 사례가 증상 검색에 걸린다."""
    async with Client(build_server(agent)) as client:
        saved = await client.call_tool("store_evaluation", {
            **BASE, "cause": "downstream_dependency", "action_id": "A15",
            "symptom": "ts-payment-service 구간 타임아웃 급증",
        })
        assert not saved.isError
    result = agent.search_cases("ts-order-service", "ts-payment-service 구간 타임아웃")
    assert result["evidence"][0]["data"]["past_incident_id"] == BASE["incident_id"]
