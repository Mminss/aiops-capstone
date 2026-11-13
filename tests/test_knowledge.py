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

