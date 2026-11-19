"""보상 공식 (SPEC 9절). 검증 카드 한 장 + 조치 속성 + 장애 이력으로 planner.update 에 넘길 reward 를 만든다.

    r = reward.compute(inc, ver.context, candidate, load_policy())
    r["reward"]      # [−1, 1]
    r["terms"]       # {slo, lat, res, dis, rec, pro} — 가중치 곱하기 전 값. 부호는 식에 들어가는 대로 (res·dis·rec 는 0 이하)
    reward.fmt(r)    # "reward=+0.36 (slo +0.00 lat +0.74 res -0.20 dis -0.30 rec -0.79 pro +1)"

R = w_slo·ΔSLO + w_lat·Δlat − w_res·C_res − w_dis·I_dis − w_rec·T_rec + w_pro·proactive, 결과는 [−1, 1] 로 자른다.
  ΔSLO      = (before.error_rate − after.error_rate) / max(before.error_rate, ε), [−1, 1]. 값이 없으면 0
  Δlat      = (before.p99_ms − after.p99_ms) / before.p99_ms, [−1, 1]. 값이 없으면 0
  C_res     = 카탈로그 cost (조치 고유)
  I_dis     = 카탈로그 disruption + side_effect 목록 길이 × side_effect_penalty, 최대 1 (side_effect 가 false·null 이면 더하지 않음)
  T_rec     = decided_at_s / max_wait_s (start_verification 응답, 없으면 max_wait_s_default), [0, 1]. 없으면 0
  proactive = 장애가 예측 카드(type=prediction)로 열렸고 닫힐 때까지 단계가 proactive_level 이상으로 간 적이 없으면 1
outcome 별: +1 → 식 그대로 · 0 → 이득 항(ΔSLO·Δlat·proactive) 0, 비용 항만 (0 이하) · −1 → −1 고정.
가중치·ε·side_effect_penalty·max_wait_s_default·proactive_level 은 rules/policy.yaml reward: 에서만 읽는다 (코드에 숫자 없음).
"""
from rca.incidents import Incident

TERMS = ("slo", "lat", "res", "dis", "rec", "pro")
WEIGHT_OF = {"slo": "w_slo", "lat": "w_lat", "res": "w_res", "dis": "w_dis", "rec": "w_rec", "pro": "w_pro"}
GAIN_TERMS = ("slo", "lat", "pro")


def _clip(x: float, lo: float = -1.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def _num(d, *keys) -> float | None:
    """dict 에서 첫 번째로 있는 키의 숫자값. dict 가 아니거나 숫자가 아니면 None."""
    if not isinstance(d, dict):
        return None
    for k in keys:
        v = d.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
    return None


def _ratio_gain(before: float | None, after: float | None, eps: float) -> float:
    """(before − after) / max(before, ε), [−1, 1]. 어느 쪽이든 없으면 0."""
    if before is None or after is None:
        return 0.0
    return _clip((before - after) / max(before, eps))


def _side_effect_count(side_effect) -> int:
    """검증 카드 side_effect: 영향 서비스 목록이면 길이, false·null·그 밖이면 0."""
    return len(side_effect) if isinstance(side_effect, (list, tuple)) else 0


def _max_wait_s(incident: Incident, default: float) -> float:
    """start_verification 응답의 max_wait_s (actions[0].verification). 없거나 0 이하면 default."""
    v = (incident.actions[0] if incident.actions else {}).get("verification") or {}
    n = _num(v, "max_wait_s")
    return n if n and n > 0 else float(default)


def compute(incident: Incident, verification_context: dict, candidate, policy: dict) -> dict:
    """{reward, terms}. candidate 는 planner.ActionCandidate(cost·disruption) 또는 None(조치 속성 모름 → 0)."""
    w = policy.get("reward")
    if not isinstance(w, dict):
        raise ValueError("rules/policy.yaml 에 reward: 절(가중치)이 없다")
    ctx = verification_context if isinstance(verification_context, dict) else {}
    eps = float(w["epsilon"])
    outcome = ctx.get("outcome", incident.outcome)
    before, after = ctx.get("before"), ctx.get("after")

    slo = _ratio_gain(_num(before, "error_rate"), _num(after, "error_rate"), eps)
    lat = _ratio_gain(_num(before, "p99_ms", "p99"), _num(after, "p99_ms", "p99"), eps)
    res = -(candidate.cost if candidate is not None else 0.0)
    dis = -_clip((candidate.disruption if candidate is not None else 0.0)
                 + _side_effect_count(ctx.get("side_effect")) * float(w["side_effect_penalty"]), 0.0, 1.0)
    decided = _num(ctx, "decided_at_s")
    rec = -_clip(decided / _max_wait_s(incident, w["max_wait_s_default"]), 0.0, 1.0) if decided is not None else 0.0
    pro = 1.0 if incident.opened_by == "prediction" and incident.max_level < int(w["proactive_level"]) else 0.0

    terms = {"slo": slo, "lat": lat, "res": res, "dis": dis, "rec": rec, "pro": pro}
    if outcome != 1:                                   # 0 · −1: 이득 항은 주지 않는다
        for k in GAIN_TERMS:
            terms[k] = 0.0
    if outcome == -1:
        reward = -1.0
    else:
        reward = _clip(sum(float(w[WEIGHT_OF[k]]) * terms[k] for k in TERMS))
    return {"reward": round(reward, 4), "terms": {k: round(v, 4) for k, v in terms.items()}}


def fmt(r: dict) -> str:
    """로그 한 토막: reward=+0.36 (slo +0.00 lat +0.74 res -0.20 dis -0.30 rec -0.79 pro +1)."""
    t = r.get("terms")
    if not t:
        return f"reward={r['reward']:+.2f} (outcome 그대로)"
    inner = " ".join(f"pro {t[k]:+.0f}" if k == "pro" else f"{k} {t[k]:+.2f}" for k in TERMS)
    return f"reward={r['reward']:+.2f} ({inner})"
