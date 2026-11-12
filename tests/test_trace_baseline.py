from datetime import datetime, timedelta, timezone

import pytest
import yaml
from pydantic import ValidationError

from trace_agent.aggregation import EdgeStats
from trace_agent.baseline import (
    BaselineSettings, compare_baseline, load_baseline_settings,
)


def config_data():
    return {
        "version": "test-v1",
        "policy": {
            "min_sample_count": 5,
            "p95_ratio_threshold": 2.0,
            "persistence_windows": 2,
        },
        "baselines": [{
            "caller": "A", "callee": "B", "baseline_ready": True,
            "p95_ms": 85, "p99_ms": 130, "median_ms": 52, "mad_ms": 11,
        }],
    }


def make_stats(p95_ms=170, sample_count=5, **changes):
    start = datetime(2026, 11, 12, tzinfo=timezone.utc)
    data = {
        "caller": "A", "callee": "B",
        "from_ts": start, "to_ts": start + timedelta(minutes=1),
        "latency_source": "callee_span", "sample_count": sample_count,
        "p95_ms": p95_ms, "p99_ms": max(p95_ms, 200),
        "error_span_count": 0, "unset_span_count": 0,
        "representative_trace_id": "trace-one",
    }
    data.update(changes)
    return EdgeStats(**data)


@pytest.mark.parametrize("p95, samples, status, ratio", [
    (100, 5, "within_baseline", 100 / 85),
    (170, 5, "latency_candidate", 2),
    (340, 5, "latency_candidate", 4),
    (170, 4, "insufficient_samples", None),
])
def test_baseline_comparison(p95, samples, status, ratio):
    settings = BaselineSettings.model_validate(config_data())
    result = compare_baseline(make_stats(p95, samples), settings)
    assert result.status == status
    if ratio is None:
        assert result.p95_ratio is None
    else:
        assert result.p95_ratio == pytest.approx(ratio)


@pytest.mark.parametrize("changes", [
    {"caller": "unknown"}, {"callee": "unknown"}, {"latency_source": "client_span"},
])
def test_baseline_must_match_service_pair_and_measurement(changes):
    settings = BaselineSettings.model_validate(config_data())
    result = compare_baseline(make_stats(**changes), settings)
    assert result.status == "baseline_missing"
    assert result.p95_ratio is None


def test_baseline_is_not_ready_unless_explicitly_enabled():
    data = config_data()
    del data["baselines"][0]["baseline_ready"]
    result = compare_baseline(make_stats(), BaselineSettings.model_validate(data))
    assert result.status == "baseline_not_ready"
    assert result.p95_ratio is None


def test_ratio_threshold_is_configurable():
    data = config_data()
    data["policy"]["p95_ratio_threshold"] = 3.0
    result = compare_baseline(make_stats(), BaselineSettings.model_validate(data))
    assert result.status == "within_baseline"
    assert result.p95_ratio == 2


def test_error_observation_is_preserved_when_latency_is_within_baseline():
    settings = BaselineSettings.model_validate(config_data())
    result = compare_baseline(make_stats(100, error_span_count=1), settings)
    assert result.status == "within_baseline"
    assert result.stats.error_span_count == 1


def test_settings_can_be_loaded_from_utf8_bom_yaml(tmp_path):
    path = tmp_path / "baseline.yaml"
    path.write_text(yaml.safe_dump(config_data()), encoding="utf-8-sig")
    settings = load_baseline_settings(path)
    assert settings.version == "test-v1"
    assert settings.baselines[0].source == "static_config"


@pytest.mark.parametrize("section, field, value", [
    ("policy", "min_sample_count", 0),
    ("policy", "min_sample_count", True),
    ("policy", "p95_ratio_threshold", 1),
    ("policy", "persistence_windows", 0),
    ("baseline", "p95_ms", 0),
    ("baseline", "p95_ms", float("nan")),
    ("baseline", "p99_ms", 10),
    ("baseline", "median_ms", 100),
])
def test_invalid_configuration_is_rejected(section, field, value):
    data = config_data()
    target = data["policy"] if section == "policy" else data["baselines"][0]
    target[field] = value
    with pytest.raises(ValidationError):
        BaselineSettings.model_validate(data)


def test_duplicate_edge_baselines_are_rejected():
    data = config_data()
    data["baselines"].append(data["baselines"][0].copy())
    with pytest.raises(ValidationError, match="중복"):
        BaselineSettings.model_validate(data)


def test_unknown_configuration_field_is_rejected():
    data = config_data()
    data["policy"]["min_samples"] = 5
    with pytest.raises(ValidationError):
        BaselineSettings.model_validate(data)