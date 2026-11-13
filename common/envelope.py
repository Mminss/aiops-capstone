"""통합 연동 명세 v1 2절 봉투 v2. 모든 에이전트가 이 모델로 카드를 검증한다."""
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

MsgType = Literal["detection", "prediction", "evidence", "request", "none", "verification"]
Source = Literal["metric", "log", "trace", "knowledge", "rca"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Windows(_Strict):
    """번 레이트 배수. 창 이름이 숫자로 시작해서 별칭으로 받는다."""
    h1: float | None = Field(None, alias="1h")
    h6: float | None = Field(None, alias="6h")
    d3: float | None = Field(None, alias="3d")

    def as_dict(self) -> dict:
        return self.model_dump(by_alias=True, exclude_none=True)


class BurnRate(_Strict):
    availability: Windows
    latency: Windows | None = None

    def worst(self) -> dict:
        """창마다 availability·latency 중 큰 쪽 (SPEC 4절)."""
        out = self.availability.as_dict()
        if self.latency:
            for k, v in self.latency.as_dict().items():
                out[k] = max(out.get(k, v), v)
        return out


class Evidence(_Strict):
    id: str
    ev_code: str | None = Field(None, pattern=r"^EV-(0[1-9]|1[0-8])$")
    detail: str
    data: dict = Field(default_factory=dict)


class Envelope(_Strict):
    msg_id: str
    reply_to: str | None = None
    type: MsgType
    source: Source
    incident_id: str | None = Field(None, pattern=r"^INC-\d{8}-\d{3}$")
    service: str
    observed_at: str                      # 형식 검증은 통합 뒤에
    basis: Literal["trend", "pattern", "case"] | None = None
    horizon_min: int | None = None
    probability: float | None = Field(None, ge=0, le=1)
    burn_rate: BurnRate | None = None
    context: dict = Field(default_factory=dict)
    evidence: list[Evidence] = Field(default_factory=list)
    hypothesis: Any = None
    recommendation: Any = None


_last_sec = ""
_seq = 0


def new_res_id(now: datetime | None = None) -> str:
    """rca-res-YYYYMMDD-HHMMSS-N. N은 같은 초 안에서 1부터."""
    global _last_sec, _seq
    sec = (now or datetime.now(timezone.utc)).strftime("%Y%m%d-%H%M%S")
    _seq = _seq + 1 if sec == _last_sec else 1
    _last_sec = sec
    return f"rca-res-{sec}-{_seq}"


def reject(code: str, field: str | None, message: str, reply_to: str | None) -> dict:
    return {
        "accepted": False,
        "msg_id": new_res_id(),
        "reply_to": reply_to,
        "error": {"code": code, "field": field, "message": message},
    }


def parse_card(raw: Any) -> tuple[Envelope | None, dict | None]:
    """(봉투, None) 또는 (None, 거절 응답)."""
    reply_to = raw.get("msg_id") if isinstance(raw, dict) else None
    if not isinstance(reply_to, str):
        reply_to = None
    if not isinstance(raw, dict):
        return None, reject("invalid_envelope", None, "card must be an object", None)
    try:
        return Envelope.model_validate(raw), None
    except ValidationError as e:
        errors = e.errors()
        # 모르는 필드가 섞여 있으면 그것을 먼저 알려 준다
        err = next((x for x in errors if x["type"] == "extra_forbidden"), errors[0])
        field = ".".join(str(p) for p in err["loc"]) or None
        code = "unknown_field" if err["type"] == "extra_forbidden" else "invalid_envelope"
        return None, reject(code, field, err["msg"], reply_to)
