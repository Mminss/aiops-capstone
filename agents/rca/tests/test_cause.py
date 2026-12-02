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
    # (11/29) EV-12 를 구간으로 나눈 뒤로는 둘이 같이 후보가 되려면 자기 구간·하위 구간 EV-12 가 둘 다 있어야 한다. network_delay 는 EV-04 로 반증
    es = evset("EV-01", "EV-12", "EV-04", "EV-03", "EV-10", "EV-13",
               data={"EV-12": {"caller": "ts-gateway-service", "callee": SERVICE}})
    es.add("test", "ev-down", "EV-12", "하위 구간 지연", {"caller": SERVICE, "callee": "ts-payment-service"})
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
    assert latency_only.cause is None and "resource_shortage" not in [c.cause for c in latency_only.candidates]
    assert reasons(latency_only)["resource_shortage"] == "필수 EV-04 없음"
    assert reasons(latency_only)["downstream_dependency"] == f"EV-12 가 전부 자기 구간 (callee={SERVICE})"   # (11/29) 자기 구간 지연은 network_delay 쪽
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


# ---- (11/29) network_delay — 자기 구간 EV-12(callee = 장애 서비스) 필수, EV-13·EV-01 보강, EV-04·EV-05 반증. #44 리뷰 합의 ----
ROUTE = "ts-route-service"


def route_incident():
    return Incident("INC-20261109-002", ROUTE, 2, OPENED)


def route_evidence(*extra, callee=ROUTE, ev13=True):
    """11/26 route 모양(#46 뒤): gateway→route · basic→route EV-12 두 장 + EV-01. EV-10 은 없다. ev13 이면 RCA 가 만드는 EV-13 도."""
    es = EvidenceSet()
    for n, caller in enumerate(("ts-gateway-service", "ts-basic-service")):
        es.add("trace", f"tr-{n}", "EV-12", f"{caller} -> {callee} p95 증가", {"caller": caller, "callee": callee})
    if ev13:
        es.add("rca", f"rca-ev13-{callee}", "EV-13", "전파", {"callee": callee, "callers": ["ts-gateway-service", "ts-basic-service"]})
    for n, code in enumerate(("EV-01",) + extra):
        es.add("test", f"ev-{n}", code, f"{code} 증거", {})
    return es


def test_network_delay_rule_and_route_shape():
    rule = RULES["causes"]["network_delay"]
    assert rule["required"] == ["EV-12"] and rule["supporting"] == ["EV-13", "EV-01"]
    assert rule["refuting"] == ["EV-04", "EV-05"] and rule["main_actions"] == [] and rule["ev12_segment"] == "self"
    assert RULES["causes"]["downstream_dependency"]["ev12_segment"] == "downstream"
    r = cause.infer(route_evidence(), route_incident())
    assert r.cause == "network_delay" and r.confidence == CONF["min_to_act"] == 0.8
    assert sorted(r.candidates[0].supporting) == ["EV-01", "EV-13"] and len(r.candidates) == 1
    assert reasons(r)["downstream_dependency"] == f"EV-12 가 전부 자기 구간 (callee={ROUTE})"
    assert len(r.rejected) == len(RULES["causes"]) - 1 == 8


def test_network_delay_needs_both_supports():
    one_caller = cause.infer(route_evidence(ev13=False), route_incident())            # EV-13 없음 → 0.7
    assert one_caller.cause is None and one_caller.reason == "신뢰도 부족" and one_caller.confidence == 0.7
    assert one_caller.candidates[0].cause == "network_delay"


def test_timeout_log_does_not_turn_self_segment_into_downstream():
    """자기 구간 지연에 EV-10 이 섞여 와도(11/26 의 OTel 잡음 모양) downstream_dependency 가 되지 않는다."""
    r = cause.infer(route_evidence("EV-10"), route_incident())
    assert r.cause == "network_delay" and "downstream_dependency" in reasons(r)


def test_resource_evidence_refutes_network_delay():
    cpu = cause.infer(route_evidence("EV-04"), route_incident())
    assert reasons(cpu)["network_delay"] == "반증 EV-04"
    assert [c.cause for c in cpu.candidates] == ["resource_shortage"]                 # 자기 CPU 포화면 자원 부족 쪽 (0.7 — EV-03 없어 신뢰도 부족)
    mem = cause.infer(route_evidence("EV-05", "EV-17"), route_incident())             # 누수로 느려진 서비스 — memory_leak 과 동점이 되지 않는다
    assert reasons(mem)["network_delay"] == "반증 EV-05"
    assert [c.cause for c in mem.candidates] == ["memory_leak"]


def test_downstream_segment_is_not_network_delay():
    """callee 가 다른 서비스(또는 없음)면 하위 구간 — network_delay 는 후보가 아니고 downstream_dependency 가 그대로."""
    inc = Incident("INC-20261109-003", "ts-travel-service", 2, OPENED)
    r = cause.infer(route_evidence("EV-10"), inc)                                      # travel 장애에서 본 gateway/basic → route 지연
    assert r.cause == "downstream_dependency" and r.confidence == 0.8
    assert reasons(r)["network_delay"] == f"EV-12 가 전부 하위 구간 (callee={ROUTE})"
    bare = cause.infer(evset("EV-12", "EV-01", "EV-13"), incident())                   # callee 없는 EV-12 → 하위 구간으로 본다
    assert "network_delay" in reasons(bare)


def test_ev13_counts_only_for_same_segment():
    es = route_evidence(ev13=False)
    es.add("rca", "rca-ev13-other", "EV-13", "다른 callee 전파", {"callee": "ts-payment-service", "callers": ["a", "b"]})
    r = cause.infer(es, route_incident())
    assert r.candidates[0].cause == "network_delay" and r.candidates[0].supporting == ["EV-01"]   # 다른 callee 의 EV-13 은 안 센다


# ---- (12/02 #67) 호출자가 1곳인 자기 구간: EV-13(basis single_caller)이 fan_in 과 같은 자리 · 하위 구간 EV-12 가 있으면 network_delay 반증 ----
AUTH = "ts-auth-service"


def auth_evidence(*extra, ev13=None):
    """12/02 auth 모양: gateway → auth EV-12 한 장(p95 1519ms, 평소 183ms) + EV-01(p99 248→2485ms). ev13 이 "single_caller" 면 RCA 가 만든 EV-13 도."""
    es = EvidenceSet()
    es.add("trace", "tr-auth-1", "EV-12", f"ts-gateway-service -> {AUTH} p95 1519ms (baseline 183ms, 8.30배)",
           {"caller": "ts-gateway-service", "callee": AUTH, "p95_ms": 1519, "baseline": {"p95_ms": 183}})
    es.add("metric", "met-auth-1", "EV-01", "p99 248ms → 2485ms", {"metric": "p99_ms", "value": 2485, "baseline": 248})
    if ev13:
        es.add("rca", f"rca-ev13-{AUTH}", "EV-13", "호출자 1곳 — caller 의 다른 구간은 정상",
               {"callee": AUTH, "callers": ["ts-gateway-service"], "derived_from": "EV-12", "basis": ev13})
    for n, code in enumerate(extra):
        es.add("test", f"ev-x{n}", code, f"{code} 증거", {})
    return es


def auth_incident():
    return Incident("INC-20261201-002", AUTH, 2, OPENED)


def test_single_caller_ev13_lifts_network_delay_to_min_to_act():
    without = cause.infer(auth_evidence(), auth_incident())
    assert without.cause is None and without.reason == "신뢰도 부족" and without.confidence == 0.7
    with_ev13 = cause.infer(auth_evidence(ev13="single_caller"), auth_incident())
    assert with_ev13.cause == "network_delay" and with_ev13.confidence == 0.8
    assert sorted(with_ev13.candidates[0].supporting) == ["EV-01", "EV-13"]        # fan_in EV-13 과 같은 자리, 한 번만


def test_downstream_segment_refutes_network_delay():
    """장애 서비스가 caller 인 하위 구간 EV-12(auth → auth-mysql)가 있으면 자기 구간 지연은 하위 지연의 전파 — network_delay 제외 (규칙 refuting_ev12_segment)."""
    assert RULES["causes"]["network_delay"]["refuting_ev12_segment"] == "downstream"
    es = auth_evidence(ev13="single_caller")
    es.add("trace", "tr-auth-2", "EV-12", f"{AUTH} -> ts-auth-mysql p95 증가", {"caller": AUTH, "callee": "ts-auth-mysql"})
    r = cause.infer(es, auth_incident())
    assert reasons(r)["network_delay"] == f"하위 구간 EV-12 있음 ({AUTH} → ts-auth-mysql) — 자기 구간 지연은 하위 지연의 전파 (downstream_dependency 쪽)"
    assert "network_delay" not in {c.cause for c in r.candidates}
    only_self = cause.infer(auth_evidence(ev13="single_caller"), auth_incident())      # 하위 구간이 없으면 그대로 0.8
    assert only_self.cause == "network_delay"
