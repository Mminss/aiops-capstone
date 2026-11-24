"""LLM 자리 (rca/llm.py). httpx.MockTransport 로 anthropic·openai 응답을 흉내낸다 — 실제 네트워크 없음.
provider none(기본, conftest 가 RCA_LLM_* 를 지움)이면 transport 가 한 번도 불리지 않고 동작은 규칙만일 때와 같다."""
import asyncio
import json

import httpx
import pytest

from rca import clients, llm, pipeline, server
from tests.cards import log_prediction, metric_prediction
from tests.test_evidence import NOW, fake_agents, incident
from tests.test_server import _flow, verification_card

PICK = {"cause": "memory_leak", "reason": "EV-05 메모리 우상향에 EV-16 전조 패턴이 겹쳐 누수 쪽이 결정적"}
EXPLAIN = {"cause_reason": "EV-05 와 EV-16 이 memory_leak 의 필수·보강 증거와 맞았다. 트래픽 급증(EV-03)은 없어 자원 부족은 기각됐다.",
           "action_reason": "A11 은 schema_changed 를 몰라 승인 필요로 남고, A3 는 되돌릴 수 있어 auto 로 바로 나갔다."}
REPORT = "## 요약\nts-order-service L2 memory_leak → A3 → resolved\n\n## 타임라인\n…"


def anthropic_body(text):
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": "x", "stop_reason": "end_turn",
            "content": [{"type": "text", "text": text}]}


def openai_body(text):
    return {"id": "chatcmpl-1", "object": "chat.completion",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": text}}]}


def feature_of(body: dict) -> str:
    """요청 본문의 user 메시지 끝 문장으로 어느 프롬프트인지 (rca/prompts/*.md 의 마지막 줄)."""
    user = body["messages"][-1]["content"]
    if "후보 중 하나를 골라" in user:
        return "pick_cause"
    if "원인 근거와 조치 순서 이유" in user:
        return "explain"
    if "보고서를 markdown" in user:
        return "report"
    raise AssertionError(user[-200:])


class Fake:
    """요청을 기록하고 기능별 answers 로 응답. fail 이 있으면 그 예외를 던진다 (타임아웃 흉내)."""

    def __init__(self, provider, answers, fail=None):
        self.provider, self.answers, self.fail = provider, answers, fail
        self.requests: list[tuple[httpx.Request, dict]] = []

    def features(self):
        return [feature_of(b) for _, b in self.requests]

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append((request, body))
        if self.fail is not None:
            raise self.fail
        answer = self.answers[feature_of(body)]
        text = answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
        return httpx.Response(200, json=anthropic_body(text) if self.provider == "anthropic" else openai_body(text))


def llm_on(monkeypatch, provider="anthropic", answers=None, fail=None, **env) -> Fake:
    monkeypatch.setenv("RCA_LLM_PROVIDER", provider)
    monkeypatch.setenv("RCA_LLM_API_KEY", "test-key")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    fake = Fake(provider, answers or {"pick_cause": PICK, "explain": EXPLAIN, "report": REPORT}, fail)
    monkeypatch.setattr(llm, "_transport", httpx.MockTransport(fake.handler))
    return fake


def transport_counter(monkeypatch) -> list:
    """provider 설정 없이 transport 만 끼운다 — 불리면 안 된다."""
    hits = []

    def handler(request):
        hits.append(request)
        return httpx.Response(200, json=anthropic_body("{}"))

    monkeypatch.setattr(llm, "_transport", httpx.MockTransport(handler))
    return hits


def quiet_agents(monkeypatch, down=()):
    """에이전트 4개가 응답은 하되(silent 아님 → 감점 없음) 증거는 없음 — 카드 증거만으로 동점을 만들기 위해.
    get_series 는 fixture 의 시계열(게이트 2 가 cpu_ratio 를 내게)에서 증거만 뺀다. down 에 든 에이전트는 None(확인 불가, −0.1)."""
    from common.mocks.mock_server import MockServer

    async def acall(agent, tool, timeout_s=5, **args):
        if agent in down:
            return None
        if tool in ("start_verification", "store_evaluation", "get_series"):
            res = await MockServer(agent, 0).call_tool(tool, args)
            return {**res, "evidence": []} if tool == "get_series" else res
        return {"type": "none", "source": agent, "context": {}, "evidence": []}
    monkeypatch.setattr(clients, "acall", acall)


def tie_card():
    """memory_leak(필수 EV-05 + 보강 EV-14·EV-16) 과 deploy_regression(필수 EV-14 + 보강 EV-09·EV-16) 이 둘 다 0.8 → 규칙은 "원인 불명"."""
    ev = [{"id": "e1", "ev_code": "EV-05", "detail": "mem_mib 412MiB → 810MiB, 20분간 우상향", "data": {"metric": "mem_mib"}},
          {"id": "e2", "ev_code": "EV-14", "detail": "ts-order-service v2.3.1 배포", "data": {"deployed_at": "2026-11-09T05:20:00Z"}},
          {"id": "e3", "ev_code": "EV-16", "detail": "OutOfMemory 경고 증가 (전조 패턴)", "data": {"template_id": "T0042"}},
          {"id": "e4", "ev_code": "EV-09", "detail": "처음 보는 에러 로그 NullPointerException", "data": {"template_id": "T0099"}}]
    return metric_prediction(evidence=ev)


@pytest.fixture(autouse=True)
def clean_server():
    server.reset()


def run(inc, decision="reject"):
    """pipeline.run + 승인 대기는 decision 으로 + 뒤에서 도는 llm.explain(pipeline._bg)까지 기다린다."""
    async def main():
        await pipeline.run(inc, now=NOW)
        while decision and inc.status == "awaiting_approval":
            await pipeline.decide(inc, decision, approver="test", now=NOW)
        while pipeline._bg:
            await asyncio.gather(*list(pipeline._bg))
        return inc
    return asyncio.run(main())


# ---- 설정·ask ----
def test_default_settings_are_none_and_disabled():
    s = llm.settings()
    assert s.provider == "none" and s.api_key is None and s.model == "" and s.timeout_s == 15.0 and not s.enabled
    assert not llm.enabled()


def test_settings_defaults_per_provider(monkeypatch):
    monkeypatch.setenv("RCA_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("RCA_LLM_API_KEY", "k")
    assert llm.settings().model == "claude-sonnet-5-5" and llm.settings().enabled
    monkeypatch.setenv("RCA_LLM_PROVIDER", "openai")
    monkeypatch.setenv("RCA_LLM_TIMEOUT_S", "3.5")
    assert llm.settings().model == "gpt-4o-mini" and llm.settings().timeout_s == 3.5
    monkeypatch.setenv("RCA_LLM_MODEL", "gpt-4o")
    monkeypatch.setenv("RCA_LLM_TIMEOUT_S", "abc")
    assert llm.settings().model == "gpt-4o" and llm.settings().timeout_s == 15.0


def test_ask_without_provider_or_key_returns_none_without_calling(monkeypatch, capsys):
    hits = transport_counter(monkeypatch)
    assert asyncio.run(llm.ask("s", "u")) is None
    monkeypatch.setenv("RCA_LLM_PROVIDER", "anthropic")                 # 키 없음
    assert asyncio.run(llm.ask("s", "u")) is None
    monkeypatch.setenv("RCA_LLM_PROVIDER", "gemini")                    # 모르는 provider
    monkeypatch.setenv("RCA_LLM_API_KEY", "k")
    assert asyncio.run(llm.ask("s", "u")) is None
    out = capsys.readouterr().out
    assert "llm 확인 불가 (provider none)" in out and "RCA_LLM_API_KEY 없음" in out and "모르는 provider 'gemini'" in out
    assert hits == []


def test_ask_anthropic_request_shape(monkeypatch):
    fake = llm_on(monkeypatch, "anthropic", answers={"pick_cause": PICK})
    text = asyncio.run(llm.ask("SYS", "후보 중 하나를 골라"))
    assert json.loads(text) == PICK
    req, body = fake.requests[0]
    assert str(req.url) == llm.ANTHROPIC_URL and req.headers["x-api-key"] == "test-key" and req.headers["anthropic-version"]
    assert body == {"model": "claude-sonnet-5-5", "max_tokens": llm.MAX_TOKENS, "system": "SYS",
                    "messages": [{"role": "user", "content": "후보 중 하나를 골라"}]}


def test_ask_openai_request_shape(monkeypatch):
    fake = llm_on(monkeypatch, "openai", answers={"pick_cause": PICK}, RCA_LLM_MODEL="gpt-4o")
    assert json.loads(asyncio.run(llm.ask("SYS", "후보 중 하나를 골라"))) == PICK
    req, body = fake.requests[0]
    assert str(req.url) == llm.OPENAI_URL and req.headers["authorization"] == "Bearer test-key"
    assert body["model"] == "gpt-4o" and body["messages"][0] == {"role": "system", "content": "SYS"}
    assert body["messages"][1] == {"role": "user", "content": "후보 중 하나를 골라"}


@pytest.mark.parametrize("fail, word", [(httpx.ReadTimeout("slow"), "타임아웃"), (httpx.ConnectError("refused"), "ConnectError")])
def test_ask_failure_returns_none_and_logs(monkeypatch, capsys, fail, word):
    llm_on(monkeypatch, fail=fail)
    assert asyncio.run(llm.ask("s", "u")) is None
    out = capsys.readouterr().out
    assert "llm 확인 불가 (anthropic" in out and word in out and out.count("llm 확인 불가") == 1


def test_ask_http_error_and_empty_body(monkeypatch, capsys):
    monkeypatch.setenv("RCA_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("RCA_LLM_API_KEY", "k")
    monkeypatch.setattr(llm, "_transport", httpx.MockTransport(lambda r: httpx.Response(429, json={"error": "rate"})))
    assert asyncio.run(llm.ask("s", "u")) is None
    monkeypatch.setattr(llm, "_transport", httpx.MockTransport(lambda r: httpx.Response(200, json=anthropic_body(""))))
    assert asyncio.run(llm.ask("s", "u")) is None
    out = capsys.readouterr().out
    assert "HTTP 429" in out and "빈 응답" in out


def test_parse_json_strips_fences_and_prose():
    assert llm.parse_json('```json\n{"cause": "memory_leak", "reason": "r"}\n```') == {"cause": "memory_leak", "reason": "r"}
    assert llm.parse_json('고르면: {"cause": null, "reason": "모름"} 입니다') == {"cause": None, "reason": "모름"}
    assert llm.parse_json("[1, 2]") is None and llm.parse_json("원인은 memory_leak") is None


def test_prompts_have_two_sections_and_glossary():
    for name in ("pick_cause", "explain", "report"):
        system, user = llm.render(name, {"service": "s", "candidates": "[]", "evidence": "[]", "incident": "{}",
                                         "glossary": llm.rules_glossary()})
        assert "EV-05: 메모리 우상향" in system and "memory_leak: 메모리 누수" in system and "$" not in system + user


# ---- pick_cause → 파이프라인 ----
def test_rules_alone_leave_tie_escalated(monkeypatch, capsys):
    hits = transport_counter(monkeypatch)
    quiet_agents(monkeypatch)
    inc = run(incident(tie_card()))
    assert inc.status == "escalated" and inc.cause is None and inc.note == "원인 없음 (원인 불명)"
    assert inc.llm is None and inc.report is None and hits == []


def test_pick_cause_fills_cause_and_llm_record(monkeypatch, capsys):
    fake = llm_on(monkeypatch)
    quiet_agents(monkeypatch)
    inc = run(incident(tie_card()))
    assert inc.cause == "memory_leak" and inc.confidence == 0.8 and inc.cause_reason == f"LLM 선택: {PICK['reason']}"
    assert inc.status == "verifying" and inc.actions[0]["action_id"] == "A3"
    assert inc.llm == {"provider": "anthropic", "model": "claude-sonnet-5-5", "picked": "memory_leak", "reason": PICK["reason"],
                       **EXPLAIN}
    assert fake.features() == ["pick_cause", "explain"]
    _, body = fake.requests[0]
    assert "EV-05: 메모리 우상향" in body["system"] and "후보 목록 안에서만" in body["system"]
    user = body["messages"][0]["content"]
    assert "ts-order-service" in user and '"cause": "memory_leak"' in user and '"cause": "deploy_regression"' in user
    assert '"EV-09"' in user and "mem_mib 412MiB" in user
    _, body2 = fake.requests[1]
    assert '"action_id": "A3"' in body2["messages"][0]["content"]       # explain 은 게이트 뒤 incident_view 를 받는다
    out = capsys.readouterr().out
    assert "LLM 선택: memory_leak" in out and "LLM 설명 붙임" in out
    assert inc.view()["llm"] == inc.llm and inc.view()["report"] is None


def test_pick_cause_outside_candidates_is_ignored(monkeypatch, capsys):
    fake = llm_on(monkeypatch, answers={"pick_cause": {"cause": "node_issue", "reason": "노드"}, "explain": EXPLAIN})
    quiet_agents(monkeypatch)
    inc = run(incident(tie_card()))
    assert inc.status == "escalated" and inc.cause is None and inc.note == "원인 없음 (원인 불명)" and inc.llm is None
    assert fake.features() == ["pick_cause"]                             # escalated 라 explain 은 없음
    assert "후보 밖 'node_issue'" in capsys.readouterr().out


def test_pick_cause_timeout_keeps_rules_result(monkeypatch, capsys):
    fake = llm_on(monkeypatch, fail=httpx.ReadTimeout("slow"))
    quiet_agents(monkeypatch)
    inc = run(incident(tie_card()))
    assert inc.status == "escalated" and inc.cause is None and inc.note == "원인 없음 (원인 불명)" and inc.llm is None
    assert len(fake.requests) == 1
    assert "llm 확인 불가 (anthropic 15초 타임아웃)" in capsys.readouterr().out


def test_pick_cause_below_min_to_act_is_not_used(monkeypatch, capsys):
    llm_on(monkeypatch)
    quiet_agents(monkeypatch, down=("trace",))                           # 둘 다 0.8 − 0.1(확인 불가 1) = 0.7 동점
    inc = run(incident(tie_card()))
    assert inc.status == "escalated" and inc.cause is None and inc.llm is None and inc.silent_agents == ["trace"]
    assert "LLM 선택 memory_leak 는 신뢰도 0.7 < min_to_act 0.8 — 쓰지 않음" in capsys.readouterr().out


def test_pick_cause_not_called_when_rules_decide(monkeypatch):
    fake = llm_on(monkeypatch)
    fake_agents(monkeypatch)
    inc = run(incident(log_prediction(), metric_prediction()))           # 규칙만으로 memory_leak
    assert inc.cause == "memory_leak" and inc.cause_reason is None
    assert fake.features() == ["explain"] and inc.llm == {"provider": "anthropic", "model": "claude-sonnet-5-5", **EXPLAIN}


def test_explain_in_wait_mode_runs_at_approval_and_after(monkeypatch, wait_mode):
    fake = llm_on(monkeypatch)
    fake_agents(monkeypatch)
    inc = run(incident(log_prediction(), metric_prediction()), decision=None)
    assert inc.status == "awaiting_approval" and fake.features() == ["explain"]
    assert inc.llm["action_reason"] == EXPLAIN["action_reason"]


# ---- explain · report 단독 ----
def test_explain_openai(monkeypatch):
    fake = llm_on(monkeypatch, "openai")
    out = asyncio.run(llm.explain({"incident_id": "INC-1", "cause": "memory_leak"}))
    assert out == EXPLAIN and fake.features() == ["explain"]
    _, body = fake.requests[0]
    assert '"incident_id": "INC-1"' in body["messages"][1]["content"] and "cause_reason" in body["messages"][0]["content"]


def test_explain_rejects_incomplete_json(monkeypatch, capsys):
    llm_on(monkeypatch, answers={"explain": {"cause_reason": "only"}})
    assert asyncio.run(llm.explain({})) is None
    assert "cause_reason·action_reason" in capsys.readouterr().out


def test_report_strips_markdown_fence(monkeypatch):
    llm_on(monkeypatch, answers={"report": f"```markdown\n{REPORT}\n```"})
    assert asyncio.run(llm.report({"incident_id": "INC-1"})) == REPORT


def test_report_after_close_goes_to_get_incident_only(monkeypatch, capsys):
    fake = llm_on(monkeypatch)

    async def then(inc_id):
        res = server.report_verification(verification_card(inc_id, 1))
        while pipeline._bg:
            await asyncio.gather(*list(pipeline._bg))
        return res

    res, ver_res, calls = _flow(monkeypatch, [log_prediction(), metric_prediction()], then)
    inc = server.get_incident(incident_id=res[0]["incident_id"])
    assert ver_res["accepted"] is True and inc["status"] == "resolved"
    assert inc["report"] == REPORT and inc["llm"]["cause_reason"] == EXPLAIN["cause_reason"]
    assert inc["evaluation"] == {"accepted": True, "knowledge_id": "KN-0032"}
    se = [a for ag, t, a in calls if (ag, t) == ("knowledge", "store_evaluation")]
    assert len(se) == 1 and "report" not in se[0] and "llm" not in se[0]
    assert fake.features().count("report") == 1
    _, body = fake.requests[-1]
    assert '"status": "resolved"' in body["messages"][0]["content"]      # 닫힌 뒤의 incident_view
    assert "LLM 보고서 붙임" in capsys.readouterr().out


def test_provider_none_never_calls_transport(monkeypatch, capsys):
    hits = transport_counter(monkeypatch)

    async def then(inc_id):
        return server.report_verification(verification_card(inc_id, 1))

    res, ver_res, _ = _flow(monkeypatch, [log_prediction(), metric_prediction()], then)
    inc = server.get_incident(incident_id=res[0]["incident_id"])
    assert inc["status"] == "resolved" and inc["llm"] is None and inc["report"] is None
    assert hits == [] and pipeline._bg == set()
    assert "llm" not in capsys.readouterr().out.lower()
