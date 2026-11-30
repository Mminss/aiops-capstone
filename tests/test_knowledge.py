from __future__ import annotations

import json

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
        "executed": True,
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
    {"incident_id": "INC-1"}, {"cause": "unknown"}, {"outcome": 2}, {"executed": "yes"},
])
def test_store_evaluation_rejects_invalid_values(agent, change):
    payload = {
        "incident_id": "INC-20261113-001", "service": "ts-order-service",
        "opened_at": "2026-11-13T01:00:00.000Z", "resolved_at": "2026-11-13T01:02:00.000Z",
        "cause": "memory_leak", "action_id": "A3", "outcome": 1,
        "executed": True,
    }
    with pytest.raises(ValueError):
        agent.store_evaluation({**payload, **change})


@pytest.mark.parametrize(("change", "code", "field"), [
    ({"incident_id": "INC-1"}, "invalid_value", "incident_id"),
    ({"cause": "oom"}, "invalid_value", "cause"),
    ({"outcome": 2}, "invalid_value", "outcome"),
    ({"opened_at": "어제"}, "invalid_value", "opened_at"),                     # 예전엔 store 파싱에서 isError
    ({"resolved_at": "2026-11-16T00:59:00.000Z"}, "invalid_value", "resolved_at"),  # opened_at보다 이름
    ({"service": " "}, "invalid_value", "service"),
    ({"confidence": 3}, "invalid_value", "confidence"),
    ({"refuted_causes": ["resource_shortage", "oom"]}, "invalid_value", "refuted_causes"),
    ({"actions": [{"action_id": "A3", "outcome": 5}]}, "invalid_value", "actions[0].outcome"),
    ({"actions": [{"action_id": "A3", "outcome": True}]}, "invalid_value", "actions[0].outcome"),  # dict 안은 MCP가 int로 안 바꿈
    ({"actions": [{"action_id": "A3", "t0": "nope"}]}, "invalid_value", "actions[0].t0"),
])
async def test_store_evaluation_rejects_with_accepted_false(agent, store, change, code, field):
    """잘못된 입력은 isError가 아니라 거절 모양. RCA clients.py가 isError면 헛되이 재시도하고 이유를 잃는다."""
    collector = Collector(store, FakePeers())
    async with Client(build_server(agent, collector)) as client:
        res = await client.call_tool("store_evaluation", {**BASE, **change, "msg_id": "rca-req-9"})
        await collector.wait()
    assert not res.isError
    body = json.loads(res.content[0].text)
    assert body["accepted"] is False and body["reply_to"] == "rca-req-9" and body["msg_id"]
    assert body["error"]["code"] == code and body["error"]["field"] == field
    with store.sessions() as session:
        assert session.get(Incident, BASE["incident_id"]) is None  # 저장 안 됨
    assert store.observations(BASE["incident_id"]) == {}  # 정리 자료 수집도 시작 안 함


async def test_search_cases_rejects_bad_incident_id_with_accepted_false(agent):
    async with Client(build_server(agent)) as client:
        res = await client.call_tool("search_cases", {
            "service": "ts-order-service", "query": "memory", "incident_id": "INC-1", "msg_id": "rca-req-3",
        })
    assert not res.isError
    body = json.loads(res.content[0].text)
    assert body["accepted"] is False and body["error"] == {
        "code": "invalid_value", "field": "incident_id", "message": "incident_id must match INC-YYYYMMDD-NNN",
    }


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
            "executed": True,
        })
        assert not saved.isError and '"accepted":true' in saved.content[0].text.replace(" ", "")



async def test_each_request_logs_received_and_sent_times(agent, caplog):
    """통합 테스트 기록용: 요청마다 받은·보낸 시각, msg_id, 결과 한 줄."""
    caplog.set_level("INFO", logger="knowledge.server")
    async with Client(build_server(agent)) as client:
        await client.call_tool("search_cases", {
            "service": "ts-order-service", "incident_id": "INC-20261113-001",
            "query": "memory rising OOMKilled", "msg_id": "rca-req-9",
        })
        await client.call_tool("store_evaluation", {
            "incident_id": "INC-20261113-001", "service": "ts-order-service",
            "opened_at": "2026-11-13T01:00:00.000Z", "resolved_at": "2026-11-13T01:02:00.000Z",
            "cause": "memory_leak", "action_id": "A3", "outcome": 1, "msg_id": "rca-req-10",
            "executed": True,
        })
        await client.call_tool("store_evaluation", {
            "incident_id": "INC-20261113-001", "service": "ts-order-service",
            "opened_at": "2026-11-13T01:00:00.000Z", "resolved_at": "2026-11-13T01:02:00.000Z",
            "cause": "oom", "action_id": "A3", "outcome": 1, "msg_id": "rca-req-11",
            "executed": True,
        })
    search, store, rejected = [r for r in caplog.records if r.name == "knowledge.server"]
    text = search.getMessage()
    assert text.startswith("[knowledge] search_cases 받음=2") and " 보냄=2" in text
    assert "ts-order-service INC-20261113-001 msg_id=rca-req-9 → kn-" in text and "사례 3건 INC-" in text
    assert "msg_id=rca-req-10 → - 저장 " in store.getMessage()
    assert rejected.levelname == "WARNING" and "거절 cause: unsupported cause: oom" in rejected.getMessage()


BASE = {
    "incident_id": "INC-20261116-001", "service": "ts-order-service",
    "opened_at": "2026-11-16T01:00:00.000Z", "resolved_at": "2026-11-16T01:02:00.000Z",
    "cause": "connection_pool_exhaustion", "action_id": "A1", "outcome": 1, "confidence": 0.9,
    "executed": True,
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


def test_store_evaluation_accepts_rca_only_cause_names(agent):
    """(11/29) RCA 9번째 원인 network_delay — 런북은 아직 없지만 RCA 가 refuted_causes(기각한 원인)로 늘 보내므로 받아야 한다."""
    from knowledge_agent.agent import CAUSES, REPORTABLE_CAUSES
    assert "network_delay" in REPORTABLE_CAUSES and "network_delay" not in CAUSES and CAUSES < REPORTABLE_CAUSES
    saved = agent.store_evaluation({**BASE, "refuted_causes": ["resource_shortage", "network_delay"]})
    assert saved["knowledge_id"]
    with pytest.raises(ValueError):
        agent.store_evaluation({**BASE, "refuted_causes": ["network_delay", "oom"]})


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


# ---------------------------------------------------------------- 장애 종료 후 정리 자료 수집 (peers.py)
from knowledge_agent.peers import Collector, McpPeers  # noqa: E402

CLOSED = {**BASE, "incident_id": "INC-20261117-001", "cause": "memory_leak", "action_id": "A3",
          "opened_at": "2026-11-17T05:00:00.000Z", "resolved_at": "2026-11-17T05:05:00.000Z",
          "evidence_refs": [{"source": "log", "evidence_id": "log-ev-7", "usage": "selected", "template_id": "T0311"}]}


class FakePeers:
    """Log · Metric · Trace 대신. down 에 넣은 도구는 확인 불가(None)."""

    def __init__(self, down: set[str] = frozenset()):
        self.down, self.calls = down, []

    async def __call__(self, agent, tool, args):
        self.calls.append((agent, tool, args))
        if f"{agent}.{tool}" in self.down:
            return None
        if tool == "get_templates":
            return {tid: f"text of {tid}" for tid in args["template_ids"]}
        return {"msg_id": "x", "reply_to": None, "type": "none", "source": agent, "context": {"tool": tool}}


async def test_collect_saves_four_observations_with_spec_windows(agent, store):
    agent.store_evaluation(CLOSED)
    peers = FakePeers()
    status = await Collector(store, peers).collect(CLOSED["incident_id"])
    assert status == {"log_templates": "ok", "log_weak_precursors": "ok", "metric_baseline": "ok", "trace_summary": "ok"}
    args = {f"{a}.{t}": x for a, t, x in peers.calls}
    assert args["log.get_templates"] == {"template_ids": ["T0311"]}
    assert args["log.get_weak_precursors"]["from"] == "2026-11-17T04:45:00.000Z"   # 명세 5절: opened_at − 15분
    assert args["log.get_weak_precursors"]["to"] == "2026-11-17T05:05:00.000Z"     # resolved_at
    assert args["metric.get_baseline"]["at"] == "2026-11-17T05:00:00.000Z"
    assert (args["trace.get_incident_summary"]["from"], args["trace.get_incident_summary"]["to"]) == (
        "2026-11-17T05:00:00.000Z", "2026-11-17T05:05:00.000Z")
    saved = store.observations(CLOSED["incident_id"])
    assert saved["log_templates"]["result"] == {"T0311": "text of T0311"}
    assert saved["metric_baseline"]["result"] == {"tool": "get_baseline"}            # 봉투는 context 만


async def test_collect_records_unavailable_and_skipped_then_continues(agent, store):
    agent.store_evaluation({**CLOSED, "evidence_refs": []})                          # template_id 없음
    status = await Collector(store, FakePeers(down={"trace.get_incident_summary"})).collect(CLOSED["incident_id"])
    assert status == {"log_templates": "skipped", "log_weak_precursors": "ok",
                      "metric_baseline": "ok", "trace_summary": "unavailable"}


async def test_recollect_replaces_previous_observations(agent, store):
    agent.store_evaluation(CLOSED)
    await Collector(store, FakePeers(down={"metric.get_baseline"})).collect(CLOSED["incident_id"])
    await Collector(store, FakePeers()).collect(CLOSED["incident_id"])                # 정정 후 다시 모음
    saved = store.observations(CLOSED["incident_id"])
    assert len(saved) == 4 and saved["metric_baseline"]["status"] == "ok"


async def test_store_evaluation_answers_first_then_collects_in_background(agent, store):
    collector = Collector(store, FakePeers())
    async with Client(build_server(agent, collector)) as client:
        saved = await client.call_tool("store_evaluation", CLOSED)
        assert not saved.isError and '"accepted":true' in saved.content[0].text.replace(" ", "")
        await collector.wait()
    assert len(store.observations(CLOSED["incident_id"])) == 4


@pytest.mark.parametrize("executed", [False, None])
async def test_unexecuted_action_is_not_stored_or_collected(agent, store, executed):
    peers = FakePeers()
    collector = Collector(store, peers)
    request = {**CLOSED, "incident_id": "INC-20261117-002", "executed": executed}
    async with Client(build_server(agent, collector)) as client:
        response = await client.call_tool("store_evaluation", request)
        await collector.wait()
    body = json.loads(response.content[0].text)
    assert body == {
        "accepted": True, "stored": False, "reason": "action_not_executed",
        "incident_id": request["incident_id"], "reply_to": None,
    }
    with store.sessions() as session:
        assert session.get(Incident, request["incident_id"]) is None
    assert peers.calls == []


async def test_missing_executed_is_not_stored(agent, store):
    request = {key: value for key, value in CLOSED.items() if key != "executed"}
    async with Client(build_server(agent)) as client:
        response = await client.call_tool("store_evaluation", request)
    body = json.loads(response.content[0].text)
    assert body["accepted"] is True and body["stored"] is False
    with store.sessions() as session:
        assert session.get(Incident, request["incident_id"]) is None


async def test_mcp_peers_gives_none_when_agent_is_down():
    peers = McpPeers({"log": "http://127.0.0.1:9/mcp"}, timeout_s=1)                 # 아무도 없는 포트
    assert await peers("log", "get_templates", {"template_ids": ["T1"]}) is None
    assert await peers("metric", "get_baseline", {}) is None                          # 주소 없음


async def test_collected_observations_feed_next_search(agent, store):
    """11단계: 정리 자료(템플릿·전조 원문, Trace 호출 관계)가 knowledge_record 에 합쳐지고, 다음 장애의 로그 문장 검색에 걸린다."""
    case = {**CLOSED, "incident_id": "INC-20261120-001", "service": "ts-payment-service",
            "cause": "downstream_dependency", "action_id": "A1", "confidence": 0.9, "symptom": "결제 지연"}

    async def peers(agent_name, tool, args):
        if tool == "get_templates":
            return {"T0311": "Payment gateway handshake refused <*>"}
        if tool == "get_weak_precursors":
            return {"type": "none", "context": {"precursors": [
                {"template_id": "T0400", "text": "Retrying upstream settlement call <*>", "count": 9,
                 "baseline": 1.0, "first_seen_at": "2026-11-17T04:52:00.000Z"}]}}
        if tool == "get_incident_summary":
            return {"type": "none", "context": {"status": "ok", "data": {
                "association_status": "unconfirmed",
                "dependency": [{"caller": "ts-payment-service", "callee": "ts-inside-payment-service",
                                "call_count": 15, "trace_count": 15, "error_span_count": 4}],
                "request_path": [{"services": ["ts-payment-service", "ts-inside-payment-service"]}],
                "representative_trace_ids": [f"t{i}" for i in range(30)]}}}
        return {"type": "none", "context": {"metrics": []}}

    agent.store_evaluation(case)
    await Collector(store, peers).collect(case["incident_id"])

    with store.sessions() as session:
        content = session.scalar(select(KnowledgeRecord).where(KnowledgeRecord.incident_id == case["incident_id"])).content
    assert content["templates"] == {"T0311": "Payment gateway handshake refused <*>"}
    assert content["precursors"] == [{"template_id": "T0400", "text": "Retrying upstream settlement call <*>",
                                      "first_seen_at": "2026-11-17T04:52:00.000Z"}]
    assert content["trace_summary"]["dependency"][0]["callee"] == "ts-inside-payment-service"
    assert len(content["trace_summary"]["representative_trace_ids"]) == 5            # 원본은 observation 에, 레코드엔 핵심만
    assert content["symptom"] == "결제 지연" and content["template_ids"] == ["T0311"]

    # 증상 문장엔 없는 로그 문장으로만 물어도 이 사례가 1위
    found = agent.search_cases("ts-order-service", "gateway handshake refused 증가")
    assert found["evidence"][0]["data"]["past_incident_id"] == case["incident_id"]
    assert found["evidence"][0]["data"]["validation_status"] == "validated"


async def test_unavailable_observations_leave_empty_digest(agent, store):
    agent.store_evaluation({**CLOSED, "evidence_refs": []})
    await Collector(store, FakePeers(down={"log.get_weak_precursors", "trace.get_incident_summary"})).collect(
        CLOSED["incident_id"])
    with store.sessions() as session:
        content = session.scalar(select(KnowledgeRecord).where(KnowledgeRecord.incident_id == CLOSED["incident_id"])).content
    assert content["templates"] == {} and content["precursors"] == [] and content["trace_summary"] is None
