"""Knowledge 하이브리드 검색 (구현 8단계).

기본은 모델 없이(HashEmbedder) SQLite. KNOWLEDGE_TEST_EMBED=1 이면 실제 다국어 모델로 품질 확인.
"""
import json
import os

import pytest
from aiops_common.envelope import IdGen, validate_card
from mcp.shared.memory import create_connected_server_and_client_session as Client

from knowledge_agent import hybrid
from knowledge_agent.agent import KnowledgeAgent
from knowledge_agent.embedding import HashEmbedder, build_embedder
from knowledge_agent.hybrid import HybridRetriever, build_retriever, query_actions
from knowledge_agent.server import build_server
from knowledge_agent.store import KnowledgeStore
from knowledge_agent.vectors import DocIndex

MEMORY = "메모리 사용량 우상향 · OOMKilled 재시작 증가"


@pytest.fixture
def store(tmp_path):
    store = KnowledgeStore(f"sqlite:///{tmp_path / 'k.db'}")
    store.seed()
    return store


def make_agent(store, tmp_path, embedder=None):
    retriever = HybridRetriever(DocIndex(store.engine, embedder or HashEmbedder()))
    retriever.warm_up(store)
    return KnowledgeAgent(store, IdGen("knowledge", tmp_path / "ids.json"), retriever)


RUNBOOK_KEYS = {"chunk_id", "doc_id", "doc_type", "title", "section", "text", "causes", "actions",
                "score", "similarity", "keyword"}


def runbooks(card):
    return card["context"]["runbooks"]


def test_hybrid_card_puts_runbooks_in_context_not_evidence(store, tmp_path):
    card = make_agent(store, tmp_path).search_cases("ts-order-service", MEMORY, "INC-20261125-001", msg_id="rca-1")
    assert validate_card(card) == []
    assert card["context"]["retrieval"] == "hybrid"
    found = runbooks(card)
    assert 1 <= len(found) <= 2
    for item in found:
        assert set(item) == RUNBOOK_KEYS                     # ev_code · evidence id · validation_status 없음
    assert len({item["doc_id"] for item in found}) == len(found)  # 문서마다 하나


@pytest.mark.parametrize("query", [MEMORY, "롤백해도 되는 조건", "connection pool active equals max"])
def test_evidence_stays_ev15_cases_only(store, tmp_path, query):
    """명세 계약: evidence 는 EV-15 사례 최대 3건. 런북이 붙어도 바뀌지 않는다."""
    card = make_agent(store, tmp_path).search_cases("ts-order-service", query)
    assert len(card["evidence"]) <= 3 and card["context"]["matched"] == len(card["evidence"])
    for item in card["evidence"]:
        assert item["ev_code"] == "EV-15" and "validation_status" in item["data"]


def test_memory_leak_scenario_keeps_a3_case_first(store, tmp_path):
    """통합 대본: ts-order-service 메모리 누수 → A3 사례 1위는 하이브리드에서도 그대로."""
    card = make_agent(store, tmp_path).search_cases("ts-order-service", MEMORY)
    first = card["evidence"][0]["data"]
    assert (first["cause"], first["action_id"]) == ("memory_leak", "A3")


def test_rollback_question_reaches_a11_runbook(store, tmp_path):
    """7단계 약점: '롤백해도 되는 조건'을 벡터만으로는 못 찾았다 → 조치 가점·단어 일치로 A11 문서에 닿는다."""
    assert query_actions("롤백해도 되는 조건") == {"A11"}
    card = make_agent(store, tmp_path).search_cases("ts-order-service", "롤백해도 되는 조건")
    assert any("A11" in item["actions"] for item in runbooks(card))


def test_new_case_is_embedded_on_next_search(store, tmp_path):
    agent = make_agent(store, tmp_path)
    agent.store_evaluation({
        "incident_id": "INC-20261125-009", "service": "ts-route-service",
        "opened_at": "2026-11-25T10:00:00.000Z", "resolved_at": "2026-11-25T10:02:00.000Z",
        "cause": "resource_shortage", "action_id": "A1", "outcome": 1, "confidence": 0.9,
        "symptom": "경로 계산 요청 폭증으로 스레드 포화",
    })
    vector = agent.retriever.embed_query("경로 계산 스레드 포화")
    assert "INC-20261125-009" in agent.retriever.case_similarity(store, vector)


class Broken(HashEmbedder):
    def embed_query(self, text):
        raise RuntimeError("model gone")


def test_vector_failure_falls_back_to_structured(store, tmp_path):
    card = make_agent(store, tmp_path, Broken()).search_cases("ts-order-service", MEMORY)
    assert card["context"]["retrieval"] == "structured" and runbooks(card) == []
    no_retriever = KnowledgeAgent(store, IdGen("knowledge", tmp_path / "ids3.json"))
    assert no_retriever.search_cases("ts-order-service", MEMORY)["context"]["runbooks"] == []
    plain = KnowledgeAgent(store, IdGen("knowledge", tmp_path / "ids2.json")).search_cases("ts-order-service", MEMORY)
    assert [e["data"]["past_incident_id"] for e in card["evidence"]] == \
           [e["data"]["past_incident_id"] for e in plain["evidence"]]


def test_build_retriever_modes(store, monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_RETRIEVAL", "structured")
    assert build_retriever(store) is None
    monkeypatch.setenv("KNOWLEDGE_RETRIEVAL", "auto")
    monkeypatch.setattr(hybrid, "build_embedder", lambda: (_ for _ in ()).throw(ImportError("no fastembed")))
    assert build_retriever(store) is None                     # auto: 못 쓰면 구조화 검색만
    monkeypatch.setenv("KNOWLEDGE_RETRIEVAL", "hybrid")
    with pytest.raises(ImportError):
        build_retriever(store)                                # hybrid: 못 쓰면 시작 실패
    monkeypatch.setattr(hybrid, "build_embedder", lambda: HashEmbedder())
    retriever = build_retriever(store)
    assert retriever is not None and retriever.index.embedder.name == "hash-256"


async def test_mcp_search_cases_returns_runbooks(store, tmp_path):
    async with Client(build_server(make_agent(store, tmp_path))) as client:
        res = await client.call_tool("search_cases", {"service": "ts-order-service", "query": MEMORY})
    assert not res.isError
    body = json.loads(res.content[0].text)
    assert body["context"]["retrieval"] == "hybrid" and runbooks(body)


@pytest.mark.skipif(not os.environ.get("KNOWLEDGE_TEST_EMBED"), reason="KNOWLEDGE_TEST_EMBED 없음 (모델 내려받음)")
@pytest.mark.parametrize("service, query, doc_id", [
    ("ts-order-service", MEMORY, "RB-CAUSE-memory_leak"),
    ("ts-order-service", "memory keeps growing until the container is killed", "RB-CAUSE-memory_leak"),
    ("ts-auth-service", "p99 지연 급증 · 해당 서비스 구간 병목 · CPU 스로틀링", "RB-CAUSE-resource_shortage"),
])
def test_real_model_first_runbook(store, tmp_path, service, query, doc_id):
    card = make_agent(store, tmp_path, build_embedder()).search_cases(service, query)
    assert runbooks(card)[0]["doc_id"] == doc_id


@pytest.mark.skipif(not os.environ.get("KNOWLEDGE_TEST_EMBED"), reason="KNOWLEDGE_TEST_EMBED 없음 (모델 내려받음)")
def test_real_model_rollback_question_finds_a11(store, tmp_path):
    card = make_agent(store, tmp_path, build_embedder()).search_cases("ts-order-service", "롤백해도 되는 조건")
    assert "RB-ACTION-A11" in [item["doc_id"] for item in runbooks(card)]
