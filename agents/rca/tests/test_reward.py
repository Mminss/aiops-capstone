"""보상 공식 (rca/reward.py, SPEC 9절). 가중치·카탈로그 값은 rules/ 에서 읽어 손계산과 비교한다."""
from datetime import datetime, timezone

import pytest

from rca import reward
from rca.planner import load_catalog, load_policy
from rca.incidents import Incident

POLICY = load_policy()
W = POLICY["reward"]
CATALOG = load_catalog()["actions"]
NOW = datetime(2026, 11, 9, 5, 22, tzinfo=timezone.utc)

# 대본(run_scenario.py · test_server.verification_card) 검증 카드 context — error_rate 는 대본에 없다 → ΔSLO 항 0
# (#75) Δlat·ΔSLO 는 정상 기준(reward.normal_p99_ms 500 · normal_error_rate 0.001) 아래 값을 기준값으로 올려서 본다 → 대본 820→210 은 (820−500)/820
SCENARIO = {"action_id": "A3", "t0": "2026-11-09T05:22:00.000Z", "outcome": 1, "decided_at_s": 95, "confidence": 0.9,
            "method": "checkpoints", "revised": False, "before": {"p99_ms": 820}, "after": {"p99_ms": 210}, "side_effect": False}


FLOOR_MS, FLOOR_ER = W["normal_p99_ms"], W["normal_error_rate"]
SCENARIO_LAT = (820 - max(210, FLOOR_MS)) / 820                  # 0.3902 (예전 비율식 0.7439)


def incident(opened_by="prediction", level=2, max_level=None, max_wait_s=120):
    """예측으로 열려 L2 까지 간 장애 + A3 조치(start_verification 응답 max_wait_s)."""
    inc = Incident("INC-20261109-001", "ts-order-service", level, NOW, opened_by=opened_by)
    inc.set_level(max_level if max_level is not None else level)
    inc.level = level
    inc.cause, inc.outcome = "memory_leak", 1
    inc.actions = [{"action_id": "A3", "t0": SCENARIO["t0"],
                    "verification": {"accepted": True, "max_wait_s": max_wait_s} if max_wait_s else None}]
    return inc


def a3():
    from rca.planner import ActionCandidate
    return ActionCandidate("A3", 0.6, CATALOG["A3"])


def hand(slo, lat, res, dis, rec, pro):
    """R = w_slo·ΔSLO + w_lat·Δlat − w_res·C_res − w_dis·I_dis − w_rec·T_rec + w_pro·proactive (항은 부호 포함)."""
    return (W["w_slo"] * slo + W["w_lat"] * lat + W["w_res"] * res + W["w_dis"] * dis + W["w_rec"] * rec + W["w_pro"] * pro)


def test_catalog_has_cost_and_disruption_for_first_six():
    assert {a: (CATALOG[a]["cost"], CATALOG[a]["disruption"]) for a in ("A1", "A3", "A6", "A7", "A11", "A12")} == {
        "A1": (0.3, 0.0), "A3": (0.2, 0.3), "A6": (0.0, 0.5), "A7": (0.1, 0.5), "A11": (0.0, 0.3), "A12": (0.0, 0.0)}
    assert a3().cost == 0.2 and a3().disruption == 0.3


def test_policy_has_reward_weights():
    assert {k: W[k] for k in ("w_slo", "w_lat", "w_res", "w_dis", "w_rec", "w_pro")} == {
        "w_slo": 0.3, "w_lat": 0.3, "w_res": 0.1, "w_dis": 0.2, "w_rec": 0.1, "w_pro": 0.3}


def test_policy_normal_floor_matches_common_policy():
    """(#75) reward.normal_p99_ms·normal_error_rate 는 common/policy.yaml normal (Metric is_normal 기준) 과 같은 값."""
    import pathlib
    import yaml
    common = yaml.safe_load(pathlib.Path(__file__).resolve().parents[3].joinpath("common", "policy.yaml").read_text(encoding="utf-8"))
    assert (W["normal_p99_ms"], W["normal_error_rate"]) == (common["normal"]["max_p99_ms"], common["normal"]["max_error_rate"]) == (500, 0.001)


def test_scenario_outcome_plus_one_matches_hand_calculation():
    """대본: p99 820→210, error_rate 없음, decided 95s / max_wait 120, side_effect false, 예측으로 열려 L2 까지, A3."""
    r = reward.compute(incident(), SCENARIO, a3(), POLICY)
    lat = SCENARIO_LAT                            # (820 − 500)/820 = 0.3902 — after 210 은 정상(500) 아래라 500 으로 (#75)
    rec = -95 / 120                               # −0.7917
    assert r["terms"] == {"slo": 0.0, "lat": round(lat, 4), "res": -0.2, "dis": -0.3, "rec": round(rec, 4), "pro": 1.0}
    expect = hand(0.0, lat, -0.2, -0.3, rec, 1.0)     # 0.3·0.3902 − 0.02 − 0.06 − 0.0792 + 0.3 = 0.2579
    assert r["reward"] == pytest.approx(expect, abs=1e-4) == pytest.approx(0.258, abs=1e-3)
    assert reward.fmt(r) == "reward=+0.26 (slo +0.00 lat +0.39 res -0.20 dis -0.30 rec -0.79 pro +1)"


def test_error_rate_adds_slo_term():
    ctx = {**SCENARIO, "before": {"p99_ms": 820, "error_rate": 0.12}, "after": {"p99_ms": 210, "error_rate": 0.01}}
    r = reward.compute(incident(), ctx, a3(), POLICY)
    slo = (0.12 - 0.01) / 0.12                    # 0.9167 — 둘 다 정상(0.001) 위라 비율식 그대로
    assert r["terms"]["slo"] == round(slo, 4)
    assert r["reward"] == pytest.approx(hand(slo, SCENARIO_LAT, -0.2, -0.3, -95 / 120, 1.0), abs=1e-4)


def test_latency_floor_ignores_moves_inside_normal_range():
    """(#75) 조치 전·후가 둘 다 정상(≤ 500ms)이면 2배가 돼도 Δlat 0 — INC-007 이 −1.00 을 받던 자리."""
    r = reward.compute(incident(), {**SCENARIO, "before": {"p99_ms": 120}, "after": {"p99_ms": 300}}, a3(), POLICY)
    assert r["terms"]["lat"] == 0.0


def test_latency_floor_counts_gain_only_down_to_normal():
    """2000 → 200: 이득은 정상 기준(500)까지만 → (2000 − 500)/2000 = 0.75 (예전 식 0.9)."""
    r = reward.compute(incident(), {**SCENARIO, "before": {"p99_ms": 2000}, "after": {"p99_ms": 200}}, a3(), POLICY)
    assert r["terms"]["lat"] == pytest.approx(0.75)


def test_latency_floor_penalizes_normal_to_abnormal():
    """120 → 900: 정상에서 비정상으로 — before 를 500 으로 올려 (500 − 900)/500 = −0.8 (예전 식 −1 로 잘림)."""
    r = reward.compute(incident(), {**SCENARIO, "before": {"p99_ms": 120}, "after": {"p99_ms": 900}}, a3(), POLICY)
    assert r["terms"]["lat"] == pytest.approx(-0.8)


def test_error_rate_floor():
    """오류율도 같은 floor(0.001): 0.0002 → 0.0005 는 둘 다 정상이라 0, 0.05 → 0.0005 는 (0.05 − 0.001)/0.05 > 0."""
    same = reward.compute(incident(), {**SCENARIO, "before": {"p99_ms": 820, "error_rate": 0.0002},
                                       "after": {"p99_ms": 210, "error_rate": 0.0005}}, a3(), POLICY)
    assert same["terms"]["slo"] == 0.0
    better = reward.compute(incident(), {**SCENARIO, "before": {"p99_ms": 820, "error_rate": 0.05},
                                         "after": {"p99_ms": 210, "error_rate": 0.0005}}, a3(), POLICY)
    assert better["terms"]["slo"] > 0 and better["terms"]["slo"] == pytest.approx((0.05 - FLOOR_ER) / 0.05, abs=1e-4)


def test_inc007_terms_give_positive_reward():
    """12/02 INC-007: A3 resolved, 둘 다 정상인 p99, error_rate 없음, decided 60s/120, side_effect 없음, 예측으로 열려 L2.
    예전 식은 lat −1.00 → reward −0.13. 새 식은 lat 0 → res −0.2 dis −0.3 rec −0.5 pro 1 → +0.17."""
    ctx = {**SCENARIO, "decided_at_s": 60, "before": {"p99_ms": 120}, "after": {"p99_ms": 300}}
    r = reward.compute(incident(), ctx, a3(), POLICY)
    assert r["terms"] == {"slo": 0.0, "lat": 0.0, "res": -0.2, "dis": -0.3, "rec": -0.5, "pro": 1.0}
    assert r["reward"] == pytest.approx(hand(0, 0, -0.2, -0.3, -0.5, 1), abs=1e-4) == pytest.approx(0.17, abs=1e-4)


def test_outcome_zero_keeps_only_cost_terms_negative():
    r = reward.compute(incident(), {**SCENARIO, "outcome": 0}, a3(), POLICY)
    assert r["terms"]["slo"] == 0.0 and r["terms"]["lat"] == 0.0 and r["terms"]["pro"] == 0.0
    assert r["terms"]["res"] == -0.2 and r["terms"]["dis"] == -0.3 and r["terms"]["rec"] == round(-95 / 120, 4)
    assert r["reward"] == pytest.approx(hand(0, 0, -0.2, -0.3, -95 / 120, 0), abs=1e-4) and r["reward"] < 0


def test_outcome_minus_one_is_fixed_minus_one():
    r = reward.compute(incident(), {**SCENARIO, "outcome": -1}, a3(), POLICY)
    assert r["reward"] == -1.0
    assert r["terms"]["slo"] == 0.0 and r["terms"]["lat"] == 0.0 and r["terms"]["pro"] == 0.0


def test_missing_before_after_zeroes_gain_terms():
    ctx = {k: v for k, v in SCENARIO.items() if k not in ("before", "after")}
    r = reward.compute(incident(), ctx, a3(), POLICY)
    assert r["terms"]["slo"] == 0.0 and r["terms"]["lat"] == 0.0
    assert r["reward"] == pytest.approx(hand(0, 0, -0.2, -0.3, -95 / 120, 1.0), abs=1e-4)
    # before 만 있고 after 에 값이 없어도 0. decided_at_s 없으면 rec 도 0
    r = reward.compute(incident(), {**ctx, "before": {"p99_ms": 820}, "after": {}, "decided_at_s": None}, a3(), POLICY)
    assert r["terms"]["lat"] == 0.0 and r["terms"]["rec"] == 0.0


def test_side_effect_list_adds_to_disruption():
    two = reward.compute(incident(), {**SCENARIO, "side_effect": ["ts-payment-service", "ts-auth-service"]}, a3(), POLICY)
    assert two["terms"]["dis"] == pytest.approx(-(0.3 + 2 * W["side_effect_penalty"])) == pytest.approx(-0.7)   # +0.4
    none = reward.compute(incident(), {**SCENARIO, "side_effect": None}, a3(), POLICY)
    assert none["terms"]["dis"] == -0.3                                             # false·null 은 더하지 않음
    four = reward.compute(incident(), {**SCENARIO, "side_effect": ["a", "b", "c", "d"]}, a3(), POLICY)
    assert four["terms"]["dis"] == -1.0                                             # 0.3 + 0.8 → 최대 1


def test_terms_and_reward_are_clipped():
    # Δlat: 정상 기준(500)에서 3배로 나빠져도 −1 (100 → 300 은 둘 다 정상이라 0 — #75, 위 floor 테스트)
    worse = reward.compute(incident(), {**SCENARIO, "before": {"p99_ms": FLOOR_MS}, "after": {"p99_ms": 3 * FLOOR_MS}}, a3(), POLICY)
    assert worse["terms"]["lat"] == -1.0
    # T_rec: decided_at_s 가 max_wait_s 를 넘어도 1
    late = reward.compute(incident(), {**SCENARIO, "decided_at_s": 900}, a3(), POLICY)
    assert late["terms"]["rec"] == -1.0
    # 이득 항 최대 (비용 0 인 A12): after 가 0 이어도 floor 까지만 쳐서 ΔSLO·Δlat 은 1 에 못 미친다 (#75) — (b − floor)/b
    from rca.planner import ActionCandidate
    best_ctx = {**SCENARIO, "before": {"p99_ms": 2000, "error_rate": 0.5}, "after": {"p99_ms": 0, "error_rate": 0.0}, "decided_at_s": 0}
    best = reward.compute(incident(), best_ctx, ActionCandidate("A12", 1.0, CATALOG["A12"]), POLICY)
    slo_max, lat_max = (0.5 - FLOOR_ER) / 0.5, (2000 - FLOOR_MS) / 2000                      # 0.998 · 0.75
    assert best["terms"] == {"slo": round(slo_max, 4), "lat": round(lat_max, 4), "res": 0.0, "dis": 0.0, "rec": 0.0, "pro": 1.0}
    assert best["reward"] == pytest.approx(hand(slo_max, lat_max, 0, 0, 0, 1), abs=1e-4) and best["reward"] < 1.0   # policy 가중치로는 안 잘림
    # 최종 합 자르기 [−1, 1] 은 가중치가 커야 닿는다 → 가중치만 바꾼 policy 로 확인 (0.998 + 0.75 + 0.3 > 1)
    big = {**POLICY, "reward": {**W, "w_slo": 1.0, "w_lat": 1.0, "w_dis": 1.0, "w_rec": 1.0}}
    assert reward.compute(incident(), best_ctx, ActionCandidate("A12", 1.0, CATALOG["A12"]), big)["reward"] == 1.0
    worst = reward.compute(incident(), {**SCENARIO, "outcome": 0, "side_effect": ["a"] * 5, "decided_at_s": 999}, a3(), big)
    assert worst["terms"]["dis"] == -1.0 and worst["terms"]["rec"] == -1.0 and worst["reward"] == -1.0
    # 기본 가중치로 같은 최악 입력이면 −(0.1·0.2 + 0.2·1 + 0.1·1) = −0.32 (outcome 0 의 하한)
    worst = reward.compute(incident(), {**SCENARIO, "outcome": 0, "side_effect": ["a"] * 5, "decided_at_s": 999}, a3(), POLICY)
    assert worst["reward"] == pytest.approx(hand(0, 0, -0.2, -1.0, -1.0, 0), abs=1e-4) == pytest.approx(-0.32)


def test_proactive_requires_prediction_open_and_level_below_3():
    assert reward.compute(incident(opened_by="prediction", max_level=2), SCENARIO, a3(), POLICY)["terms"]["pro"] == 1.0
    assert reward.compute(incident(opened_by="prediction", max_level=3), SCENARIO, a3(), POLICY)["terms"]["pro"] == 0.0   # L3 까지 갔음
    assert reward.compute(incident(opened_by="detection", max_level=2), SCENARIO, a3(), POLICY)["terms"]["pro"] == 0.0    # 탐지로 열림
    # max_level 은 내려간 뒤에도 남는다 (level 2 로 돌아와도 한 번 L3 였으면 0)
    inc = incident(max_level=3)
    assert inc.level == 2 and inc.max_level == 3
    assert reward.compute(inc, SCENARIO, a3(), POLICY)["terms"]["pro"] == 0.0


def test_max_wait_s_from_verification_response_else_default():
    r60 = reward.compute(incident(max_wait_s=60), SCENARIO, a3(), POLICY)
    assert r60["terms"]["rec"] == -1.0                                              # 95/60 → 1 로 자름
    rdef = reward.compute(incident(max_wait_s=None), SCENARIO, a3(), POLICY)        # 응답 없음 → max_wait_s_default
    assert rdef["terms"]["rec"] == round(-95 / W["max_wait_s_default"], 4)


def test_unknown_candidate_costs_nothing_and_missing_policy_raises():
    r = reward.compute(incident(), SCENARIO, None, POLICY)
    assert r["terms"]["res"] == 0.0 and r["terms"]["dis"] == 0.0
    with pytest.raises(ValueError):
        reward.compute(incident(), SCENARIO, a3(), {k: v for k, v in POLICY.items() if k != "reward"})


def test_incident_tracks_max_level_and_opened_by():
    from common.envelope import Envelope
    from rca.incidents import IncidentStore
    from tests.cards import log_prediction, metric_prediction, trace_detection
    s = IncidentStore()
    inc, _ = s.attach_or_open(Envelope(**log_prediction()), 1, NOW)
    assert inc.opened_by == "prediction" and inc.max_level == 1
    s.attach_or_open(Envelope(**metric_prediction()), 3, NOW)
    s.attach_or_open(Envelope(**trace_detection()), 2, NOW)                        # 단계가 내려가도 max_level 은 3
    assert inc.level == 2 and inc.max_level == 3
    assert inc.view()["max_level"] == 3 and inc.view()["opened_by"] == "prediction"
    det, _ = s.attach_or_open(Envelope(**metric_prediction(service="ts-auth-service", type="detection", probability=None, horizon_min=None)), 2, NOW)
    assert det.opened_by == "detection"
