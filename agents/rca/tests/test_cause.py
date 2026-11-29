"""원인 규칙 필터. 기준값은 rules/cause_rules.yaml에서 읽어 비교한다."""
from datetime import datetime, timezone

from rca import cause
from rca.evidence import EvidenceSet
from rca.incidents import Incident

RULES = cause.load_rules()
CONF = RULES["confidence"]
OPENED = datetime(2026, 11, 9, 5, 20, tzinfo=timezone.utc)
SERVICE = "ts-order-service"


def incident():
    return Incident("INC-20261109-001", SERVICE, 2, OPENED)


def evset(*codes, cases=(), silent=(), data=None):
    es = EvidenceSet()
    for n, code in enumerate(codes):
        es.add("test", f"ev-{n}", code, f"{code} 증거", (data or {}).get(code, {}))
    for n, c in enumerate(cases):
        es.add("knowledge", f"kn-ev-{n}", "EV-15", "사례", {"validation_status": "validated", "cause": c})
        es.cases.append({"cause": c})
    es.silent_agents.extend(silent)
    return es


def reasons(result):
    return {r["cause"]: r["reason"] for r in result.rejected}


def test_memory_leak_scenario():
    r = cause.infer(evset("EV-05", "EV-17", cases=["memory_leak"]), incident())
    assert r.cause == "memory_leak"
    assert r.confidence >= CONF["min_to_act"]
    assert r.confidence >= 0.8
    assert len(r.rejected) == len(RULES["causes"]) - 1      # 나머지 7개는 이유와 함께 제외


def test_ev03_refutes_memory_leak():
    r = cause.infer(evset("EV-05", "EV-17", "EV-03", cases=["memory_leak"]), incident())
    assert r.cause != "memory_leak"
    assert reasons(r)["memory_leak"] == "반증 EV-03"


def test_no_required_evidence_means_unknown():
    r = cause.infer(evset("EV-17"), incident())
    assert r.cause is None and r.candidates == []
    assert r.reason == "원인 불명"
    assert reasons(r)["memory_leak"] == "필수 EV-05 없음"


def test_silent_agents_lower_confidence():
    full = cause.infer(evset("EV-05", "EV-17", cases=["memory_leak"]), incident())
    two = cause.infer(evset("EV-05", "EV-17", cases=["memory_leak"], silent=["log", "trace"]), incident())
    assert round(full.confidence - two.confidence, 4) == round(2 * CONF["per_silent_agent"], 4) == 0.2


def test_close_top_two_means_unknown():
    # resource_shortage: EV-01+EV-04 필수, EV-12·EV-03 보강 → 0.8
    # downstream_dependency: EV-12+EV-10 필수, EV-13·EV-01 보강 → 0.8 (11/29: EV-01 이 보강에 들어와 사례 없이도 0.8)
    es = evset("EV-01", "EV-12", "EV-04", "EV-03", "EV-10", "EV-13",
               data={"EV-12": {"caller": SERVICE, "callee": SERVICE}})
    r = cause.infer(es, incident())
    top2 = {c.cause for c in r.candidates[:2]}
    assert top2 == {"resource_shortage", "downstream_dependency"}
    assert r.candidates[0].confidence == r.candidates[1].confidence == 0.8
    assert r.cause is None and r.reason == "원인 불명"


def test_low_confidence():
    r = cause.infer(evset("EV-05"), incident())          # 필수만 → base
    assert r.confidence == CONF["base"] < CONF["min_to_act"]
    assert r.cause is None and r.reason == "신뢰도 부족"


def test_deploy_regression_time_condition():
    lead = RULES["causes"]["deploy_regression"]["max_deploy_lead_min"]
    recent = {"EV-14": {"deployed_at": "2026-11-09T05:15:00.000Z"}}        # 5분 전
    old = {"EV-14": {"deployed_at": f"2026-11-09T05:{20 - lead:02d}:00.000Z"}}   # 정확히 lead분 전
    kept = cause.infer(evset("EV-14", "EV-09", "EV-02", data=recent), incident())
    cut = cause.infer(evset("EV-14", "EV-09", "EV-02", data=old), incident())
    assert kept.cause == "deploy_regression"
    assert "deploy_regression" not in reasons(kept)
    assert cut.cause is None
    assert "분 이상 전" in reasons(cut)["deploy_regression"]


def test_deployed_at_without_timezone_is_treated_as_utc():
    """deployed_at이 '2026-11-09T05:15:00'처럼 Z 없이 와도 TypeError 없이 UTC로 보고 시각 조건을 판정한다."""
    lead = RULES["causes"]["deploy_regression"]["max_deploy_lead_min"]
    assert cause._parse("2026-11-09T05:15:00") == cause._parse("2026-11-09T05:15:00.000Z")
    assert cause._parse("2026-11-09T05:15:00").tzinfo is timezone.utc
    assert cause._parse("2026-11-09T14:15:00+09:00") == cause._parse("2026-11-09T05:15:00Z")   # 시간대 있으면 그대로
    assert cause._parse("not-a-time") is None and cause._parse(None) is None
    recent = {"EV-14": {"deployed_at": "2026-11-09T05:15:00"}}                     # naive, 5분 전
    old = {"EV-14": {"deployed_at": f"2026-11-09T05:{20 - lead:02d}:00"}}          # naive, 정확히 lead분 전
    kept = cause.infer(evset("EV-14", "EV-09", "EV-02", data=recent), incident())
    cut = cause.infer(evset("EV-14", "EV-09", "EV-02", data=old), incident())
    assert kept.cause == "deploy_regression"
    assert cut.cause is None and "분 이상 전" in reasons(cut)["deploy_regression"]


def test_resource_shortage_excluded_when_bottleneck_downstream():
    es = evset("EV-01", "EV-12", "EV-04", "EV-03",
               data={"EV-12": {"caller": SERVICE, "callee": "ts-payment-service"}})
    r = cause.infer(es, incident())
    assert "하위 서비스" in reasons(r)["resource_shortage"]


def test_ev16_supports_memory_leak_and_deploy_regression():
    for name in ("memory_leak", "deploy_regression"):
        assert "EV-16" in RULES["causes"][name]["supporting"]
    without = cause.infer(evset("EV-05", "EV-17"), incident())
    with_16 = cause.infer(evset("EV-05", "EV-17", "EV-16"), incident())
    assert round(with_16.confidence - without.confidence, 4) == CONF["per_supporting"]
    assert "EV-16" in with_16.candidates[0].supporting


def test_case_with_other_cause_does_not_support():
    same = cause.infer(evset("EV-05", "EV-17", cases=["memory_leak"]), incident())
    other = cause.infer(evset("EV-05", "EV-17", cases=["connection_pool_exhaustion"]), incident())
    none = cause.infer(evset("EV-05", "EV-17"), incident())
    assert "EV-15" in same.candidates[0].supporting
    assert "EV-15" not in other.candidates[0].supporting
    assert other.confidence == none.confidence
    assert round(same.confidence - other.confidence, 4) == CONF["per_supporting"]


# ---- (11/26) 보강 EV-17 은 예측 확률(data.value)이 strong_prediction.min_probability 이상이면 weight 로 ----
def test_strong_prediction_weight_depends_on_ev17_probability():
    sp = CONF["strong_prediction"]
    assert sp == {"code": "EV-17", "min_probability": 0.7, "weight": 0.2}
    strong = cause.infer(evset("EV-05", "EV-17", data={"EV-17": {"metric": "slo_violation_probability", "value": 0.81}}), incident())
    weak = cause.infer(evset("EV-05", "EV-17", data={"EV-17": {"metric": "slo_violation_probability", "value": 0.5}}), incident())
    no_value = cause.infer(evset("EV-05", "EV-17"), incident())
    text_value = cause.infer(evset("EV-05", "EV-17", data={"EV-17": {"value": "0.9"}}), incident())
    assert strong.cause == "memory_leak" and strong.confidence == round(CONF["base"] + sp["weight"], 4) == 0.8
    assert weak.cause is None and weak.reason == "신뢰도 부족" and weak.confidence == round(CONF["base"] + CONF["per_supporting"], 4) == 0.7
    assert no_value.confidence == text_value.confidence == 0.7        # 값이 없거나 숫자가 아니면 기본 0.1
    assert cause.infer(evset("EV-05", "EV-17", data={"EV-17": {"value": 0.7}}), incident()).confidence == 0.8   # 경계값 포함


def test_strong_prediction_uses_highest_probability_among_ev17_items():
    es = EvidenceSet()
    es.add("metric", "met-ev-1", "EV-05", "메모리 우상향", {"metric": "mem_mib", "value": 810})
    es.add("metric", "met-ev-2", "EV-17", "예측 0.5", {"metric": "slo_violation_probability", "value": 0.5})
    es.add("metric", "met-ev-3", "EV-17", "예측 0.85", {"metric": "slo_violation_probability", "value": 0.85})
    r = cause.infer(es, incident())
    assert r.cause == "memory_leak" and r.confidence == 0.8 and r.candidates[0].supporting == ["EV-17"]   # 두 장이라도 한 번만 센다


# ---- (11/26) resource_shortage 는 CPU 포화(EV-04)가 필수 — 지연 장애(EV-01+EV-12)만으로는 원인 없음 ----
def test_resource_shortage_requires_cpu_saturation():
    rule = RULES["causes"]["resource_shortage"]
    assert rule["required"] == ["EV-01", "EV-04"] and rule["supporting"] == ["EV-12", "EV-03"]
    latency_only = cause.infer(evset("EV-01", "EV-12", data={"EV-12": {"caller": SERVICE, "callee": SERVICE}}), incident())
    assert latency_only.cause is None and latency_only.candidates == [] and latency_only.reason == "원인 불명"
    assert reasons(latency_only)["resource_shortage"] == "필수 EV-04 없음"
    assert reasons(latency_only)["downstream_dependency"] == "필수 EV-10 없음"
    with_cpu = cause.infer(evset("EV-01", "EV-04", "EV-12", "EV-03", data={"EV-12": {"caller": SERVICE, "callee": SERVICE}}), incident())
    assert with_cpu.cause == "resource_shortage" and with_cpu.confidence == 0.8
    assert sorted(with_cpu.candidates[0].supporting) == ["EV-03", "EV-12"]
    assert cause.infer(evset("EV-01", "EV-04"), incident()).confidence == CONF["base"]   # 필수만 → 0.6 신뢰도 부족


# ---- (11/29) downstream_dependency 는 supporting [EV-13, EV-01] — EV-13 은 RCA 가 EV-12 를 모아 만든다 (evidence.derive_ev13) ----
def test_downstream_dependency_reaches_min_to_act_with_ev13_and_ev01():
    rule = RULES["causes"]["downstream_dependency"]
    assert rule["required"] == ["EV-12", "EV-10"] and rule["supporting"] == ["EV-13", "EV-01"]
    assert RULES["ev_codes"]["EV-13"]["from"] == ["trace", "rca"]
    edge = {"EV-12": {"caller": "ts-gateway-service", "callee": "ts-route-service"}}
    required_only = cause.infer(evset("EV-12", "EV-10", data=edge), incident())
    with_ev01 = cause.infer(evset("EV-12", "EV-10", "EV-01", data=edge), incident())        # EV-12 한 개 → EV-13 없음 → 0.7
    full = cause.infer(evset("EV-12", "EV-10", "EV-01", "EV-13", data=edge), incident())     # EV-13 까지 → 0.8
    assert required_only.confidence == CONF["base"] == 0.6 and required_only.reason == "신뢰도 부족"
    assert with_ev01.cause is None and with_ev01.reason == "신뢰도 부족" and with_ev01.confidence == 0.7
    assert full.cause == "downstream_dependency" and full.confidence == CONF["min_to_act"] == 0.8
    assert sorted(full.candidates[0].supporting) == ["EV-01", "EV-13"]
    assert "resource_shortage" in reasons(full) and reasons(full)["resource_shortage"] == "필수 EV-04 없음"   # EV-01 만으론 자원 부족 아님
