"""분석 코드가 공통으로 사용하는 Span. Backend 변환은 Adapter가 담당한다."""

from datetime import datetime, timezone
from typing import Any, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)


class CommonSpan(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    trace_id: str = Field(min_length=1)
    span_id: str = Field(min_length=1)
    parent_span_id: str | None = Field(default=None, min_length=1)
    service: str = Field(min_length=1)
    operation: str = Field(min_length=1)
    start_ts: AwareDatetime
    duration_ms: float = Field(ge=0, allow_inf_nan=False, strict=True)
    status: Literal["OK", "ERROR", "UNSET"] = "UNSET"
    attributes: dict[str, Any] = Field(default_factory=dict)

    @field_validator("start_ts", mode="before")
    @classmethod
    def require_explicit_timestamp(cls, value: Any) -> Any:
        if not isinstance(value, (str, datetime)):
            raise ValueError(
                "start_ts는 시간대가 있는 ISO 8601 문자열 또는 datetime이어야 합니다"
            )
        return value

    @field_validator("start_ts")
    @classmethod
    def normalize_start_ts(cls, value: datetime) -> datetime:
        return value.astimezone(timezone.utc)

    @model_validator(mode="after")
    def reject_self_parent(self) -> Self:
        if self.parent_span_id == self.span_id:
            raise ValueError(
                "parent_span_id는 자신의 span_id와 같을 수 없습니다"
            )
        return self