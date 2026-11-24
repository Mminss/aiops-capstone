"""LLM 자리. 규칙(cause.py·gate.py)이 결정하고, LLM 은 ① 규칙이 못 가른 후보 안에서 하나 고르기 ② 원인·조치 설명 ③ 사람용 보고서만.
키가 없으면(provider none) 호출 자체가 없고 동작은 규칙만일 때와 같다. 예외는 밖으로 나가지 않는다 — 실패하면 None 과 로그 한 줄.

    설정 (환경변수, .env.example):
      RCA_LLM_PROVIDER   anthropic | openai | none (기본 none)
      RCA_LLM_API_KEY    키. 없으면 provider 가 있어도 "확인 불가"
      RCA_LLM_MODEL      기본 anthropic=claude-sonnet-5-5, openai=gpt-4o-mini
      RCA_LLM_TIMEOUT_S  기본 30 (report 가 12~15초 걸린 적 있어 15 에서 올림)

    text = await llm.ask(system, user)                      # str | None. 새 라이브러리 없이 httpx 로 messages API 직접 호출
                                                            #   (max_tokens= 로 상한, 기본 DEFAULT_MAX_TOKENS. 기능 셋은 MAX_TOKENS[기능])
    pick = await llm.pick_cause(candidates, evidence, svc)  # {cause, reason} | None — 후보 목록 안의 이름만 (밖이면 None)
    exp  = await llm.explain(inc.view())                    # {cause_reason, action_reason} | None
    md   = await llm.report(inc.view())                     # str | None — markdown 보고서

프롬프트는 rca/prompts/<기능>.md — `## system` · `## user` 두 절, user 절은 string.Template ($service 등).
테스트는 `llm._transport` 에 httpx.MockTransport 를 끼운다 (provider none 이면 transport 가 불리지 않는다).
"""
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from string import Template

import httpx
import yaml

from rca.cause import RULES_PATH
from rca.logline import say

PROVIDERS = ("anthropic", "openai", "none")
DEFAULT_MODEL = {"anthropic": "claude-sonnet-5-5", "openai": "gpt-4o-mini"}
DEFAULT_TIMEOUT_S = 30.0
MAX_TOKENS = {"pick_cause": 512, "explain": 2048, "report": 2048}     # 기능별 응답 상한 (explain 이 1024 에서 잘린 적 있음)
DEFAULT_MAX_TOKENS = 1024                                                 # ask 를 직접 부를 때
TAIL = 40                                                                 # 잘림 로그에 남기는 끝 글자 수
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
OPENAI_URL = "https://api.openai.com/v1/chat/completions"
PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"

_transport: httpx.AsyncBaseTransport | None = None      # 테스트용: httpx.MockTransport


@dataclass(frozen=True)
class Settings:
    provider: str
    api_key: str | None
    model: str
    timeout_s: float

    @property
    def enabled(self) -> bool:
        return self.provider in DEFAULT_MODEL and bool(self.api_key)

    def view(self) -> dict:
        return {"provider": self.provider, "model": self.model}


def settings() -> Settings:
    """환경변수 → Settings. 값이 이상해도 예외 없이 담기만 한다 (판단은 ask 에서 로그로)."""
    provider = (os.environ.get("RCA_LLM_PROVIDER") or "none").strip().lower()
    model = os.environ.get("RCA_LLM_MODEL") or DEFAULT_MODEL.get(provider, "")
    raw = os.environ.get("RCA_LLM_TIMEOUT_S") or ""
    try:
        timeout_s = float(raw) if raw.strip() else DEFAULT_TIMEOUT_S
    except ValueError:
        timeout_s = DEFAULT_TIMEOUT_S
    return Settings(provider, os.environ.get("RCA_LLM_API_KEY") or None, model, timeout_s)


def enabled() -> bool:
    return settings().enabled


# ---- 호출 ----
def tail(text: str) -> str:
    """로그용: 길이와 끝 TAIL 글자 — 잘린 응답인지 한눈에."""
    return f"{len(text)}자, 끝 {text[-TAIL:]!r}"


async def ask(system: str, user: str, s: Settings | None = None, max_tokens: int = DEFAULT_MAX_TOKENS) -> str | None:
    """provider 에 맞춰 messages API 를 한 번 부르고 본문 텍스트를 돌려준다. 실패·타임아웃·provider none → None + "llm 확인 불가" 한 줄.
    max_tokens 에 걸려 잘린 응답은 "llm 응답 잘림(max_tokens)" 로그를 남기고 그대로 돌려준다 (JSON 인지는 부른 쪽이 판단)."""
    text, _ = await _call(system, user, s or settings(), max_tokens)
    return text


async def _call(system: str, user: str, s: Settings, max_tokens: int) -> tuple[str | None, bool]:
    """(본문 텍스트 | None, 잘림 여부). anthropic stop_reason == max_tokens · openai finish_reason == length 면 잘림."""
    if s.provider == "none":
        say("llm 확인 불가 (provider none)")
        return None, False
    if s.provider not in DEFAULT_MODEL:
        say(f"llm 확인 불가 (모르는 provider {s.provider!r} — {PROVIDERS} 중 하나)")
        return None, False
    if not s.api_key:
        say("llm 확인 불가 (RCA_LLM_API_KEY 없음)")
        return None, False
    try:
        async with httpx.AsyncClient(timeout=s.timeout_s, transport=_transport) as client:
            if s.provider == "anthropic":
                r = await client.post(ANTHROPIC_URL,
                                      headers={"x-api-key": s.api_key, "anthropic-version": ANTHROPIC_VERSION},
                                      json={"model": s.model, "max_tokens": max_tokens, "system": system,
                                            "messages": [{"role": "user", "content": user}]})
                r.raise_for_status()
                body = r.json()
                text = "".join(b.get("text", "") for b in body.get("content") or [] if b.get("type") == "text")
                truncated = body.get("stop_reason") == "max_tokens"
            else:
                r = await client.post(OPENAI_URL,
                                      headers={"authorization": f"Bearer {s.api_key}"},
                                      json={"model": s.model, "max_completion_tokens": max_tokens,
                                            "messages": [{"role": "system", "content": system},
                                                         {"role": "user", "content": user}]})
                r.raise_for_status()
                body = r.json()
                text = body["choices"][0]["message"]["content"]
                truncated = body["choices"][0].get("finish_reason") == "length"
    except httpx.TimeoutException:
        say(f"llm 확인 불가 ({s.provider} {s.timeout_s:g}초 타임아웃)")
        return None, False
    except httpx.HTTPStatusError as e:
        say(f"llm 확인 불가 ({s.provider} HTTP {e.response.status_code}: {e.response.text[:120]})")
        return None, False
    except Exception as e:                   # 네트워크·JSON 모양 등 무엇이든 — RCA 는 죽지 않는다
        say(f"llm 확인 불가 ({s.provider} {type(e).__name__}: {e})")
        return None, False
    text = (text or "").strip() if isinstance(text, str) else ""
    if not text:
        say(f"llm 확인 불가 ({s.provider} 빈 응답)")
        return None, False
    if truncated:
        say(f"llm 응답 잘림(max_tokens {max_tokens}) — {tail(text)}")
    return text, truncated


# ---- 프롬프트 ----
def load_prompt(name: str) -> tuple[Template, Template]:
    """rca/prompts/<name>.md → (system, user) Template 둘. `## system` · `## user` 절로 나눈다 ($glossary 등은 두 절 모두에서 치환)."""
    text = (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")
    parts = re.split(r"^## (system|user)\s*$", text, flags=re.MULTILINE)
    sections = {parts[i]: parts[i + 1].strip() for i in range(1, len(parts) - 1, 2)}
    if "system" not in sections or "user" not in sections:
        raise ValueError(f"{name}.md 에 '## system' 과 '## user' 절이 있어야 함")
    return Template(sections["system"]), Template(sections["user"])


def render(name: str, vars: dict) -> tuple[str, str]:
    system, user = load_prompt(name)
    return system.safe_substitute(vars), user.safe_substitute(vars)


def rules_glossary(rules: dict | None = None) -> str:
    """cause_rules.yaml 의 ev_codes·causes 한글 설명 — 프롬프트가 EV 코드와 원인 이름을 읽게."""
    rules = rules or yaml.safe_load(RULES_PATH.read_text(encoding="utf-8"))
    codes = [f"- {code}: {spec.get('ko')} (출처 {', '.join(spec.get('from') or [])})"
             for code, spec in (rules.get("ev_codes") or {}).items()]
    causes = [f"- {name}: {spec.get('ko')} — 필수 {spec.get('required')} · 보강 {spec.get('supporting')} · 반증 {spec.get('refuting')}"
              for name, spec in (rules.get("causes") or {}).items()]
    return "증거 코드:\n" + "\n".join(codes) + "\n\n원인 규칙:\n" + "\n".join(causes)


def _dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=1, default=str)


def parse_json(text: str) -> dict | None:
    """응답에서 JSON 객체 하나. ```json 울타리·앞뒤 말은 걷어낸다. 객체가 아니면 None."""
    body = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.MULTILINE)
    start, end = body.find("{"), body.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        out = json.loads(body[start:end + 1])
    except json.JSONDecodeError:
        return None
    return out if isinstance(out, dict) else None


async def _ask_json(name: str, vars: dict, s: Settings) -> dict | None:
    text, truncated = await _call(*render(name, vars), s, MAX_TOKENS[name])
    if text is None:
        return None
    out = parse_json(text)
    if out is None:
        why = "응답 잘림(max_tokens)으로 JSON 객체가 아님" if truncated else "응답이 JSON 객체가 아님"
        say(f"llm 확인 불가 ({name} {why}: {tail(text)})")
    return out


# ---- 기능 세 가지 ----
async def pick_cause(candidates: list[dict], evidence: list[dict], service: str, s: Settings | None = None) -> dict | None:
    """규칙이 가르지 못한 후보들(cause.infer 의 candidates, 2개 이상) 중 하나. 후보 밖 이름이면 None.
    candidates: [{cause, confidence, matched, missing}], evidence: [{source, ev_code, detail}]."""
    s = s or settings()
    if not s.enabled:
        return None
    names = [c.get("cause") for c in candidates]
    out = await _ask_json("pick_cause", {"service": service, "candidates": _dumps(candidates),
                                         "evidence": _dumps(evidence), "glossary": rules_glossary()}, s)
    if out is None:
        return None
    cause = out.get("cause")
    if cause not in names:
        say(f"llm 확인 불가 (pick_cause 가 후보 밖 {cause!r} 를 골라 무시 — 후보 {names})")
        return None
    reason = out.get("reason")
    return {"cause": cause, "reason": reason if isinstance(reason, str) and reason.strip() else "(이유 없음)"}


async def explain(incident_view: dict, s: Settings | None = None) -> dict | None:
    """{cause_reason, action_reason} — 어떤 증거가 결정적이었는지 · 조치 순서의 이유, 각 2~3문장 한국어."""
    s = s or settings()
    if not s.enabled:
        return None
    out = await _ask_json("explain", {"incident": _dumps(incident_view), "glossary": rules_glossary()}, s)
    if out is None:
        return None
    cr, ar = out.get("cause_reason"), out.get("action_reason")
    if not (isinstance(cr, str) and cr.strip() and isinstance(ar, str) and ar.strip()):
        say("llm 확인 불가 (explain 응답에 cause_reason·action_reason 문자열이 없음)")
        return None
    return {"cause_reason": cr.strip(), "action_reason": ar.strip()}


async def report(incident_view: dict, s: Settings | None = None) -> str | None:
    """사람용 markdown 보고서 (요약 / 타임라인 / 원인과 증거 / 조치와 게이트 / 결과 / 다음에 할 것), 500자 안팎."""
    s = s or settings()
    if not s.enabled:
        return None
    text = await ask(*render("report", {"incident": _dumps(incident_view), "glossary": rules_glossary()}), s, MAX_TOKENS["report"])
    if text is None:
        return None
    return re.sub(r"^```(?:markdown|md)?\s*|\s*```$", "", text, flags=re.MULTILINE).strip() or None
