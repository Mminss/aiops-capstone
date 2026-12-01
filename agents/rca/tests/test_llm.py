"""LLM 자리 (rca/llm.py). httpx.MockTransport 로 anthropic·openai 응답을 흉내낸다 — 실제 네트워크 없음.
provider none(기본, conftest 가 RCA_LLM_* 를 지움)이면 transport 가 한 번도 불리지 않고 동작은 규칙만일 때와 같다."""
import asyncio
import json
import time
from datetime import timedelta

import httpx
import pytest

from rca import clients, llm, pipeline, server
from tests.cards import log_prediction, metric_prediction
from tests.test_evidence import NOW, fake_agents, incident, mock_tool
from tests.test_pipeline import downstream_incident, route_incident
from tests.test_server import _flow, verification_card

PICK = {"cause": "memory_leak", "reason": "EV-05 메모리 우상향에 EV-16 전조 패턴이 겹쳐 누수 쪽이 결정적"}
EXPLAIN = {"cause_reason": "EV-05 와 EV-16 이 memory_leak 의 필수·보강 증거와 맞았다. 트래픽 급증(EV-03)은 없어 자원 부족은 기각됐다.",
           "action_reason": "A11 은 schema_changed 를 몰라 승인 필요로 남고, A3 는 되돌릴 수 있어 auto 로 바로 나갔다."}
REPORT = "## 요약\nts-order-service L2 memory_leak → A3 → resolved\n\n## 타임라인\n…"


def anthropic_body(text, truncated=False):
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": "x",
            "stop_reason": "max_tokens" if truncated else "end_turn",
            "content": [{"type": "text", "text": text}]}


def openai_body(text, truncated=False):
    return {"id": "chatcmpl-1", "object": "chat.completion",
            "choices": [{"index": 0, "finish_reason": "length" if truncated else "stop",
                         "message": {"role": "assistant", "content": text}}]}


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
    """요청을 기록하고 기능별 answers 로 응답. fail 이 있으면 그 예외를 던진다 (타임아웃 흉내).
    delay={기능: 초} 면 그 기능 응답을 그만큼 늦춘다 (explain 이 느린 경우). truncated 면 stop_reason max_tokens / finish_reason length."""

    def __init__(self, provider, answers, fail=None, delay=None, truncated=False):
        self.provider, self.answers, self.fail = provider, answers, fail
        self.delay, self.truncated = delay or {}, truncated
        self.requests: list[tuple[httpx.Request, dict]] = []
        self.at: list[float] = []                           # 요청마다 time.monotonic()

    def features(self):
        return [feature_of(b) for _, b in self.requests]

    async def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append((request, body))
        self.at.append(time.monotonic())
        if self.fail is not None:
            raise self.fail
        feature = feature_of(body)
        if self.delay.get(feature):
            await asyncio.sleep(self.delay[feature])
        answer = self.answers[feature]
        text = answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
        body = anthropic_body(text, self.truncated) if self.provider == "anthropic" else openai_body(text, self.truncated)
        return httpx.Response(200, json=body)


def llm_on(monkeypatch, provider="anthropic", answers=None, fail=None, delay=None, truncated=False, **env) -> Fake:
    monkeypatch.setenv("RCA_LLM_PROVIDER", provider)
    monkeypatch.setenv("RCA_LLM_API_KEY", "test-key")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    fake = Fake(provider, answers or {"pick_cause": PICK, "explain": EXPLAIN, "report": REPORT}, fail, delay, truncated)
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
            res = await mock_tool(agent, tool, args)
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
        while pipeline._bg:                                   # 취소된 explain(새 실행이 덮음)은 예외 없이 넘긴다
            await asyncio.gather(*list(pipeline._bg), return_exceptions=True)
        return inc
    return asyncio.run(main())


# ---- 설정·ask ----
def test_default_settings_are_none_and_disabled():
    s = llm.settings()
    assert s.provider == "none" and s.api_key is None and s.model == "" and s.timeout_s == 30.0 and not s.enabled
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
    assert llm.settings().model == "gpt-4o" and llm.settings().timeout_s == 30.0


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
    assert body == {"model": "claude-sonnet-5-5", "max_tokens": llm.DEFAULT_MAX_TOKENS, "system": "SYS",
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
    """LLM 이 고른 원인은 cause 로 쓰되 자동 실행은 하지 않는다 (#45 리뷰) — auto 후보 A3 에서 승인 대기."""
    fake = llm_on(monkeypatch)
    quiet_agents(monkeypatch)
    inc = run(incident(tie_card()), decision=None)
    assert inc.cause == "memory_leak" and inc.confidence == 0.8 and inc.cause_reason == f"LLM 선택: {PICK['reason']}"
    assert inc.status == "awaiting_approval" and inc.actions == []                  # 게이트는 auto 를 줬지만 실행하지 않았다
    assert [(d["action_id"], d["result"]) for d in inc.gate_decisions] == [("A11", "require_approval"), ("A3", "auto")]
    pending = inc.pending_approval
    assert pending["kind"] == "waiting" and pending["action_id"] == "A3" and pending["reason"].startswith(pipeline.LLM_PICK_HOLD)
    assert "게이트 판정 auto" in pending["reason"]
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
    assert f"awaiting_approval: A3 @5 policy — {pipeline.LLM_PICK_HOLD}" in out
    assert inc.view()["llm"] == inc.llm and inc.view()["report"] is None


def test_llm_picked_cause_runs_only_after_human_approval(monkeypatch, capsys):
    llm_on(monkeypatch)
    quiet_agents(monkeypatch)
    inc = run(incident(tie_card()), decision="approve")
    assert inc.status == "verifying" and inc.actions[0]["action_id"] == "A3" and inc.pending_approval is None
    entry = next(d for d in inc.gate_decisions if d["action_id"] == "A3")
    assert entry["result"] == "auto" and entry["approved_by"] == "test"      # 게이트 결과는 그대로, 누가 승인했는지만 붙는다
    assert "A3 승인 (approver=test)" in capsys.readouterr().out


def test_llm_picked_cause_rejected_goes_to_human(monkeypatch):
    llm_on(monkeypatch)
    quiet_agents(monkeypatch)
    inc = run(incident(tie_card()))                                       # 기본 reject
    assert inc.status == "escalated" and inc.actions == [] and inc.cause == "memory_leak"


def test_llm_picked_cause_in_wait_mode_holds_each_candidate(monkeypatch, wait_mode):
    """wait 모드: 첫 후보 A11(require_approval)은 원래대로 대기, 거절하면 다음 auto 후보 A3 도 LLM 이 고른 원인이라 대기."""
    llm_on(monkeypatch)
    quiet_agents(monkeypatch)

    async def main():
        inc = incident(tie_card())
        await pipeline.run(inc, now=NOW)
        first = dict(inc.pending_approval)
        await pipeline.decide(inc, "reject", approver="test", now=NOW)
        second = dict(inc.pending_approval)
        await pipeline.decide(inc, "approve", approver="test", now=NOW)
        await asyncio.gather(*list(pipeline._bg), return_exceptions=True)
        return inc, first, second
    inc, first, second = asyncio.run(main())
    assert first["action_id"] == "A11" and not first["reason"].startswith(pipeline.LLM_PICK_HOLD)
    assert second["action_id"] == "A3" and second["reason"].startswith(pipeline.LLM_PICK_HOLD)
    assert inc.status == "verifying" and inc.actions[0]["action_id"] == "A3"


# ---- pick_cause 재사용 (#45 리뷰): 후보·증거가 직전과 같으면 재진단에서 다시 부르지 않는다 ----
def rerun(inc, seconds=120):
    async def main():
        await pipeline.run(inc, now=NOW + timedelta(seconds=seconds))
        await asyncio.gather(*list(pipeline._bg), return_exceptions=True)
    asyncio.run(main())
    return inc


def test_pick_cause_is_reused_when_candidates_and_evidence_are_same(monkeypatch, capsys):
    fake = llm_on(monkeypatch)
    quiet_agents(monkeypatch)
    inc = run(incident(tie_card()), decision=None)
    assert "reused" not in inc.llm
    rerun(inc)
    assert fake.features().count("pick_cause") == 1                      # 두 번째 run 은 LLM 을 부르지 않았다
    assert inc.cause == "memory_leak" and inc.llm["picked"] == "memory_leak" and inc.llm["reused"] is True
    assert inc.status == "awaiting_approval" and inc.pending_approval["action_id"] == "A3"
    assert "LLM 선택 재사용: memory_leak" in capsys.readouterr().out


def test_pick_cause_below_min_to_act_answer_is_also_reused(monkeypatch, capsys):
    fake = llm_on(monkeypatch)
    quiet_agents(monkeypatch, down=("trace",))                           # 0.7 동점 — 원인 불명으로 남아 재진단이 반복되는 자리
    inc = run(incident(tie_card()))
    rerun(inc)
    rerun(inc, 240)
    assert fake.features() == ["pick_cause"] and inc.cause is None and inc.llm is None
    assert capsys.readouterr().out.count("LLM 선택 재사용") == 2


def test_pick_cause_is_asked_again_when_evidence_changes(monkeypatch):
    fake = llm_on(monkeypatch)
    quiet_agents(monkeypatch)
    inc = run(incident(tie_card()), decision=None)
    extra = incident(log_prediction(msg_id="log-extra", evidence=[
        {"id": "e9", "ev_code": "EV-10", "detail": "Read timed out 5분 12회", "data": {}}])).cards[0]
    inc.cards.append(extra)                                              # 새 증거(EV-10) — 동점(0.8·0.8)은 그대로지만 LLM 이 볼 증거가 달라졌다
    rerun(inc)
    assert fake.features().count("pick_cause") == 2 and "reused" not in inc.llm and inc.cause == "memory_leak"


def test_pick_cause_failure_is_not_cached(monkeypatch):
    fake = llm_on(monkeypatch, fail=httpx.ReadTimeout("slow"))
    quiet_agents(monkeypatch)
    inc = run(incident(tie_card()))
    rerun(inc)
    assert len(fake.requests) == 2 and inc.cause is None and inc.llm is None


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
    assert "llm 확인 불가 (anthropic 30초 타임아웃)" in capsys.readouterr().out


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


def executed_a3(monkeypatch):
    """(11/30) 검증 카드로 닫히는(resolved) 경로는 실제 실행된 조치뿐 — 가짜 kubectl + RCA_EXECUTE=1. dry-run 은 열린 escalated 로 남아 타이머로 닫힌다."""
    from tests.test_actuator import fake_deployment
    fake_deployment(monkeypatch)
    monkeypatch.setenv("RCA_EXECUTE", "1")
    monkeypatch.setenv("RCA_KUBE_CONTEXT", "kind-aiops")


def test_report_after_close_goes_to_get_incident_only(monkeypatch, capsys):
    fake = llm_on(monkeypatch)
    executed_a3(monkeypatch)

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
    assert len(se) == 1 and "report" not in se[0] and "llm" not in se[0] and se[0]["executed"] is True
    assert fake.features().count("report") == 1
    _, body = fake.requests[-1]
    assert '"status": "resolved"' in body["messages"][0]["content"]      # 닫힌 뒤의 incident_view
    assert "LLM 보고서 붙임" in capsys.readouterr().out


def test_provider_none_never_calls_transport(monkeypatch, capsys):
    hits = transport_counter(monkeypatch)
    executed_a3(monkeypatch)

    async def then(inc_id):
        return server.report_verification(verification_card(inc_id, 1))

    res, ver_res, _ = _flow(monkeypatch, [log_prediction(), metric_prediction()], then)
    inc = server.get_incident(incident_id=res[0]["incident_id"])
    assert inc["status"] == "resolved" and inc["llm"] is None and inc["report"] is None
    assert hits == [] and pipeline._bg == set()
    assert "llm" not in capsys.readouterr().out.lower()


# ---- max_tokens 기능별 · 잘림 (실제 호출에서 explain 이 1024 에서 잘려 버려졌던 것) ----
def test_max_tokens_per_feature(monkeypatch):
    fake = llm_on(monkeypatch)
    asyncio.run(llm.pick_cause([{"cause": "memory_leak"}, {"cause": "deploy_regression"}], [], "svc"))
    asyncio.run(llm.explain({"incident_id": "INC-1"}))
    asyncio.run(llm.report({"incident_id": "INC-1"}))
    assert fake.features() == ["pick_cause", "explain", "report"]
    assert [b["max_tokens"] for _, b in fake.requests] == [512, 2048, 2048] == [llm.MAX_TOKENS[f] for f in fake.features()]
    fake = llm_on(monkeypatch, "openai")
    asyncio.run(llm.explain({"incident_id": "INC-1"}))
    assert fake.requests[0][1]["max_completion_tokens"] == 2048


def test_explain_prompt_limits_length():
    system, _ = llm.load_prompt("explain")
    assert "400자 이내" in system.template


def test_report_prompt_limits_length():
    system, _ = llm.load_prompt("report")
    assert "700자 이내" in system.template and "타임라인은 한 줄에 하나" in system.template
    assert llm.MAX_TOKENS["report"] == 2048                                  # 상한은 잘림 방지용으로 그대로
    assert "조치가 없는 장애(actions 가 비어 있음)" in system.template         # (11/29) 사람에게 넘긴 장애 — 조치가 안 나간 이유·사람이 확인할 것


def test_prompts_explain_how_to_read_fields():
    """(11/29) 실제 호출에서 나온 사실 오류 2개 — executed null 인 A3 를 "실행됐다", recommend 모드의 A11 추천을 "승인 대기" 라고 쓴 것.
    두 프롬프트 모두 '칸 읽는 법' 에 executed null → dry-run 까지 · pending_approval.kind recommendation → 추천만(승인 대기 아님) 이 있어야 한다."""
    for name in ("explain", "report"):
        system, _ = llm.load_prompt(name)
        t = system.template
        assert "칸 읽는 법" in t, name
        assert "executed" in t and "null" in t and "dry-run 까지" in t and "실제 적용은 안 됨" in t, name
        assert "executed.ok" in t and "true" in t, name                                        # 적용됐다 는 ok true 일 때만
        assert '"recommendation"' in t and "추천" in t and '"waiting"' in t, name
        assert "승인 대기" in t, name                                                           # recommendation 을 승인 대기라 쓰지 말라는 줄
        assert "dry_run.ok" in t and "gate_decisions[].result" in t and "(가정값)" in t, name
        for status in ("verifying", "resolved", "escalated", "rolled_back", "expired"):
            assert status in t, (name, status)
        # (11/30) dry-run 까지만인 장애의 검증 결과는 참고값 — "해결됐다" 금지 · reward null · evaluation.stored false · 이어받은 증거
        assert '"dry-run 까지만 — …"' in t and "참고값" in t and "actions[].reward 가 없고" in t and "evaluation 은 null" in t, name
        assert "inherited_evidence" in t, name


@pytest.mark.parametrize("provider", ["anthropic", "openai"])
def test_explain_truncated_json_is_none_and_logged(monkeypatch, capsys, provider):
    cut = '{"cause_reason": "memory_leak 의 필수 증거 EV-05 가 확인됐습니다. mem_mib 가 20분간 412MiB 에서 810MiB 로'
    llm_on(monkeypatch, provider, answers={"explain": cut}, truncated=True)
    assert asyncio.run(llm.explain({"incident_id": "INC-1"})) is None
    out = capsys.readouterr().out
    assert "llm 응답 잘림(max_tokens 2048)" in out                       # ask 단계: stop_reason max_tokens / finish_reason length
    assert "explain 응답 잘림(max_tokens)으로 JSON 객체가 아님" in out    # parse 단계: 길이와 끝 40자
    assert f"{len(cut)}자" in out and repr(cut[-40:]) in out


def test_not_truncated_bad_json_logs_tail_without_cut_word(monkeypatch, capsys):
    llm_on(monkeypatch, answers={"explain": "원인은 memory_leak 입니다 " * 5})
    assert asyncio.run(llm.explain({})) is None
    out = capsys.readouterr().out
    assert "explain 응답이 JSON 객체가 아님" in out and "잘림" not in out and "자, 끝 " in out


def test_truncated_report_is_kept_with_log(monkeypatch, capsys):
    llm_on(monkeypatch, answers={"report": REPORT[:30]}, truncated=True)
    assert asyncio.run(llm.report({"incident_id": "INC-1"})) == REPORT[:30].strip()
    assert "llm 응답 잘림(max_tokens 2048)" in capsys.readouterr().out


# ---- 보고서는 설명 뒤에 (실제 호출에서 report 가 explain 과 동시에 돌아 "cause_reason은 null" 이라고 썼던 것) ----
def test_report_waits_for_slow_explain(monkeypatch, capsys):
    fake = llm_on(monkeypatch, delay={"explain": 3.0})
    executed_a3(monkeypatch)

    async def then(inc_id):
        assert server.store.incidents[inc_id].llm is None and not server.store.incidents[inc_id].llm_task.done()
        return server.report_verification(verification_card(inc_id, 1))     # explain 이 아직 도는 중에 검증 카드

    res, ver_res, _ = _flow(monkeypatch, [log_prediction(), metric_prediction()], then)
    inc = server.get_incident(incident_id=res[0]["incident_id"])
    assert ver_res["accepted"] is True and inc["status"] == "resolved"
    assert fake.features() == ["explain", "report"]
    assert fake.at[1] - fake.at[0] >= 2.9                                  # report 요청은 explain 응답(3초) 뒤
    _, report_body = fake.requests[1]
    assert EXPLAIN["cause_reason"] in report_body["messages"][0]["content"]   # 보고서 입력(incident.llm)에 설명이 담겼다
    assert inc["llm"]["cause_reason"] == EXPLAIN["cause_reason"] and inc["report"] == REPORT
    assert "llm_task" not in inc
    assert "안 끝남" not in capsys.readouterr().out


def test_report_goes_on_without_explain_after_wait(monkeypatch, capsys):
    monkeypatch.setattr(pipeline, "REPORT_WAIT_EXPLAIN_S", 0.2)
    fake = llm_on(monkeypatch, delay={"explain": 1.0})
    executed_a3(monkeypatch)

    async def then(inc_id):
        res = server.report_verification(verification_card(inc_id, 1))
        while server._tasks:                                                 # _finish (보고서) 가 explain 보다 먼저 끝난다
            await asyncio.gather(*list(server._tasks))
        assert server.store.incidents[inc_id].report == REPORT and server.store.incidents[inc_id].llm is None
        while pipeline._bg:                                                  # shield — explain 은 취소되지 않고 뒤에 붙는다
            await asyncio.gather(*list(pipeline._bg))
        return res

    res, _, _ = _flow(monkeypatch, [log_prediction(), metric_prediction()], then)
    inc = server.get_incident(incident_id=res[0]["incident_id"])
    assert fake.features() == ["explain", "report"] and fake.at[1] - fake.at[0] < 0.9
    assert '"llm": null' in fake.requests[1][1]["messages"][0]["content"]
    assert inc["report"] == REPORT and inc["llm"]["cause_reason"] == EXPLAIN["cause_reason"]
    assert "LLM 설명이 0.2초 안에 안 끝남 — 보고서는 설명 없이" in capsys.readouterr().out


def test_wait_explain_without_task_or_done_returns_at_once():
    from rca.incidents import Incident

    async def main():
        inc = Incident("INC-x", "s", 1, NOW)
        t0 = time.monotonic()
        await pipeline._wait_explain(inc)                                      # llm_task None
        inc.llm_task = asyncio.get_running_loop().create_task(asyncio.sleep(0))
        await inc.llm_task
        await pipeline._wait_explain(inc)                                      # 이미 끝난 task
        return time.monotonic() - t0
    assert asyncio.run(main()) < 0.5


# ---- (11/29) 사람에게 넘기는 escalated(원인 있음)에도 설명을 붙이고, escalated_close_s 로 닫힐 때 보고서를 쓴다 ----
@pytest.mark.parametrize("make, cause_name, why", [
    (downstream_incident, "downstream_dependency", "미구현 A15, A17, A16"),       # 조치가 전부 미구현
    (route_incident, "network_delay", "정의된 조치 없음"),                         # (11/29) 조치가 정의되지 않은 원인
])
def test_escalated_with_cause_gets_explain_then_report_on_close(monkeypatch, capsys, make, cause_name, why):
    """원인은 나왔는데 낼 조치가 없어 escalated. 사람이 볼 장애라 explain → llm.cause_reason, 타이머로 닫힐 때 report."""
    fake = llm_on(monkeypatch)
    quiet_agents(monkeypatch)
    real = pipeline.load_policy
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real(), "escalated_close_s": 0.3})

    async def main():
        inc = await pipeline.run(make(2), now=NOW)
        assert inc.status == "escalated" and inc.is_open and inc.actions == [] and inc.cause == cause_name
        timer = inc.escalate_timer
        while pipeline._bg:
            await asyncio.gather(*list(pipeline._bg))
        assert fake.features() == ["explain"] and inc.llm["cause_reason"] == EXPLAIN["cause_reason"] and inc.report is None
        await timer                                                          # 마지막 카드 + 0.3초 → 닫힘 → 보고서
        return inc

    inc = asyncio.run(main())
    assert inc.closed_at is not None and inc.status == "escalated"
    assert inc.note == f"원인 {cause_name} — 자동 조치 없음({why}), 사람 확인 필요"
    assert inc.report == REPORT and fake.features() == ["explain", "report"]
    user = fake.requests[1][1]["messages"][0]["content"]                     # 보고서 입력은 닫힌 뒤의 incident_view + 설명
    assert '"status": "escalated"' in user and '"actions": []' in user and '"closed_at": "' in user
    assert EXPLAIN["cause_reason"] in user and why in user
    out = capsys.readouterr().out
    assert f"escalated: 원인 {cause_name}" in out and "LLM 설명 붙임" in out and "LLM 보고서 붙임" in out
    assert inc.view()["llm"]["action_reason"] == EXPLAIN["action_reason"] and inc.view()["report"] == REPORT


def test_escalated_without_cause_and_expired_make_no_llm_calls(monkeypatch, capsys):
    """원인이 없는 escalated(L2 원인 없음)와 expired(L1 diagnosing 만료)는 설명·보고서를 쓰지 않는다 — 쓸 내용이 없고 호출 비용만 든다."""
    fake = llm_on(monkeypatch)
    quiet_agents(monkeypatch)
    real = pipeline.load_policy
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real(), "escalated_close_s": 0.1, "diagnosing_close_s": 0.1})
    ev17_only = [e for e in metric_prediction()["evidence"] if e["ev_code"] == "EV-17"]

    async def main():
        a = await pipeline.run(incident(metric_prediction(evidence=ev17_only)), now=NOW)      # L2 원인 없음 → escalated
        assert a.status == "escalated" and a.cause is None and a.llm_task is None
        b = incident(metric_prediction(evidence=ev17_only))
        b.level = 1
        await pipeline.run(b, now=NOW)                                                        # L1 원인 불명 → diagnosing → expired
        assert b.status == "diagnosing" and b.cause is None
        timers = (a.escalate_timer, b.diagnosing_timer)                   # 둘 다 0.1초 뒤 — 끝나면 필드가 None 이 되니 먼저 잡아둔다
        await asyncio.gather(*timers)
        return a, b

    a, b = asyncio.run(main())
    assert a.closed_at is not None and a.status == "escalated" and b.status == "expired"
    assert fake.requests == [] and pipeline._bg == set()
    assert a.llm is None and a.report is None and b.llm is None and b.report is None
    assert "llm" not in capsys.readouterr().out.lower()


def test_explain_later_replaces_running_explain(monkeypatch):
    """explain 이 아직 도는데 다시 부르면(재진단·승인 뒤 escalated) 앞 것은 취소되고 새 것이 llm_task — 보고서는 새 것을 기다린다."""
    from rca.incidents import Incident
    fake = llm_on(monkeypatch, delay={"explain": 0.6})

    async def main():
        inc = Incident("INC-x", "s", 2, NOW)
        inc.cause = "memory_leak"
        pipeline._explain_later(inc)
        first = inc.llm_task
        await asyncio.sleep(0.1)                                             # explain 이 끝나기(0.6) 0.5 전에 다시 부른다
        pipeline._explain_later(inc)
        second = inc.llm_task
        assert first is not second
        with pytest.raises(asyncio.CancelledError):
            await first
        await second
        return inc

    inc = asyncio.run(main())
    assert inc.llm["cause_reason"] == EXPLAIN["cause_reason"] and len(fake.requests) == 2 and pipeline._bg == set()


def test_rerun_cancels_previous_explain(monkeypatch):
    """재진단으로 run 이 다시 돌면 inc.llm 이 리셋되고 앞 실행의 explain 은 취소된다 — 옛 설명이 새 결과 위에 덮이지 않게."""
    fake = llm_on(monkeypatch, delay={"explain": 0.6})
    quiet_agents(monkeypatch)
    real = pipeline.load_policy
    monkeypatch.setattr(pipeline, "load_policy", lambda: {**real(), "escalated_close_s": 600})

    async def main():
        inc = await pipeline.run(route_incident(2), now=NOW)
        first = inc.llm_task
        await asyncio.sleep(0.1)                                             # explain 이 끝나기(0.6) 0.5 전에 재진단
        await pipeline.run(inc, now=NOW)                                     # 재진단 — 앞 explain 취소, 새 explain
        assert first.cancelled() or first.cancelling() and inc.llm_task is not first
        while pipeline._bg:
            await asyncio.gather(*list(pipeline._bg), return_exceptions=True)
        pipeline._cancel_timer(inc, "escalate_timer")
        return inc, first

    inc, first = asyncio.run(main())
    assert first.cancelled() and inc.llm["cause_reason"] == EXPLAIN["cause_reason"]
    assert fake.features() == ["explain", "explain"] and inc.status == "escalated"
