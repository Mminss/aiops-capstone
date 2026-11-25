"""다른 에이전트 응답 읽기. 카드(envelope.py)와 달리 너그럽게: 모르는 필드는 버린다(extra="ignore").

에이전트마다 증거의 구조화 값 위치가 다르다 (docs/DEVLOG.md 11/6 참고).
- 봉투 규격(SPEC 1절): evidence[].data
- Knowledge: evidence[].case
- Log get_evidence: evidence[] 최상위에 template_id·text·count·baseline
"""
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from rca.logline import say

LOG_TOP_KEYS = ("template_id", "text", "count", "baseline")


class _Lenient(BaseModel):
    model_config = ConfigDict(extra="ignore")


class ResponseEvidence(_Lenient):
    id: str | None = None
    ev_code: str | None = None
    detail: str | None = None
    data: dict | None = None
    case: dict | None = None
    template_id: str | None = None
    text: str | None = None
    count: int | float | None = None
    baseline: int | float | None = None


class Response(_Lenient):
    msg_id: str | None = None
    reply_to: str | None = None
    type: str | None = None
    source: str | None = None
    incident_id: str | None = None
    service: str | None = None
    observed_at: str | None = None
    basis: str | None = None
    context: dict = Field(default_factory=dict)
    evidence: list[ResponseEvidence] = Field(default_factory=list)


def parse_response(raw: Any) -> Response | None:
    """clients.call 결과를 Response로. 모양이 아예 틀리면 None ("확인 불가"와 같은 취급)."""
    if not isinstance(raw, dict):
        return None
    try:
        return Response.model_validate(raw)
    except ValidationError as e:
        say(f"응답 형식 이상 ({e.errors()[0]['loc']}: {e.errors()[0]['msg']})")
        return None


def evidence_data(item: dict | ResponseEvidence) -> dict:
    """증거 항목의 구조화 값. data → case → Log 최상위 키 순서로 찾는다."""
    ev = item if isinstance(item, ResponseEvidence) else ResponseEvidence.model_validate(item)
    if ev.data is not None:
        return ev.data
    if ev.case is not None:
        return ev.case
    return {k: v for k in LOG_TOP_KEYS if (v := getattr(ev, k)) is not None}
