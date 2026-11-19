"""Static baseline 설정을 읽고 지연 이상 후보를 판정한다."""

from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from typing import Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .aggregation import EdgeStats


class _ConfigModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True,
        str_strip_whitespace=True, allow_inf_nan=False,
    )


class DetectionPolicy(_ConfigModel):
    min_sample_count: int = Field(gt=0)
    p95_ratio_threshold: float = Field(gt=1)
    persistence_windows: int = Field(gt=0)


class EdgeBaseline(_ConfigModel):
    caller: str = Field(min_length=1)
    callee: str = Field(min_length=1)
    latency_source: Literal["callee_span"] = "callee_span"
    baseline_ready: bool = False
    source: Literal["static_config"] = "static_config"
    p95_ms: float = Field(gt=0)
    p99_ms: float = Field(ge=0)
    median_ms: float = Field(ge=0)
    mad_ms: float = Field(ge=0)

    @model_validator(mode="after")
    def validate_percentiles(self) -> Self:
        if not self.median_ms <= self.p95_ms <= self.p99_ms:
            raise ValueError("baseline은 median_ms <= p95_ms <= p99_ms여야 합니다")
        return self


class BaselineSettings(_ConfigModel):
    version: str = Field(min_length=1)
    policy: DetectionPolicy
    baselines: list[EdgeBaseline]

    @model_validator(mode="after")
    def reject_duplicate_edges(self) -> Self:
        keys = [(b.caller, b.callee, b.latency_source) for b in self.baselines]
        if len(keys) != len(set(keys)):
            raise ValueError("동일 Edge의 baseline이 중복되었습니다")
        return self


@dataclass(frozen=True)
class BaselineAssessment:
    stats: EdgeStats
    config_version: str
    baseline: EdgeBaseline | None
    status: Literal[
        "baseline_missing", "baseline_not_ready", "insufficient_samples",
        "within_baseline", "latency_candidate",
    ]
    p95_ratio: float | None = None


def load_baseline_settings(path: str | Path) -> BaselineSettings:
    payload = yaml.safe_load(Path(path).read_text(encoding="utf-8-sig"))
    return BaselineSettings.model_validate(payload)


def compare_baseline(stats: EdgeStats, settings: BaselineSettings) -> BaselineAssessment:
    baseline = next((b for b in settings.baselines if (
        b.caller, b.callee, b.latency_source,
    ) == (stats.caller, stats.callee, stats.latency_source)), None)

    if baseline is None:
        return BaselineAssessment(stats, settings.version, None, "baseline_missing")
    if not baseline.baseline_ready:
        return BaselineAssessment(stats, settings.version, baseline, "baseline_not_ready")
    if stats.sample_count < settings.policy.min_sample_count:
        return BaselineAssessment(stats, settings.version, baseline, "insufficient_samples")

    ratio = stats.p95_ms / baseline.p95_ms
    if not isfinite(ratio):
        raise ValueError("p95 비율을 유한한 값으로 계산할 수 없습니다")
    status = "latency_candidate" if ratio >= settings.policy.p95_ratio_threshold else "within_baseline"
    return BaselineAssessment(stats, settings.version, baseline, status, ratio)