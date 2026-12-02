"""보상 공식 (SPEC 9절). 검증 카드 한 장 + 조치 속성 + 장애 이력으로 planner.update 에 넘길 reward 를 만든다.

    r = reward.compute(inc, ver.context, candidate, load_policy())
    r["reward"]      # [−1, 1]
    r["terms"]       # {slo, lat, res, dis, rec, pro} — 가중치 곱하기 전 값. 부호는 식에 들어가는 대로 (res·dis·rec 는 0 이하)
    reward.fmt(r)    # "reward=+0.26 (slo +0.00 lat +0.39 res -0.20 dis -0.30 rec -0.79 pro +1)"

R = w_slo·ΔSLO + w_lat·Δlat − w_res·C_res − w_dis·I_dis − w_rec·T_rec + w_pro·proactive, 결과는 [−1, 1] 로 자른다.
  ΔSLO      = (b − a) / b, b = max(before.error_rate, normal_error_rate), a = max(after.error_rate, normal_error_rate), [−1, 1]. 값이 없으면 0
  Δlat      = (b − a) / b, b = max(before.p99_ms, normal_p99_ms), a = max(after.p99_ms, normal_p99_ms), [−1, 1]. 값이 없으면 0
              — 정상 기준(normal_*) 아래 값은 기준값으로 올려서 본다 (#75). 비율만 보면 조치 전·후가 둘 다 정상인데(120→300ms) 후가 2배라 −1 이 됐다.
              정상 범위 안의 움직임은 0, 정상 → 비정상은 음수, 비정상 → 정상은 양수(기준값까지만 이득으로 침)
  C_res     = 카탈로그 cost (조치 고유)
  I_dis     = 카탈로그 disruption + side_effect 목록 길이 × side_effect_penalty, 최대 1 (side_effect 가 false·null 이면 더하지 않음)
  T_rec     = decided_at_s / max_wait_s (start_verification 응답, 없으면 max_wait_s_default), [0, 1]. 없으면 0
  proactive = 장애가 예측 카드(type=prediction)로 열렸고 닫힐 때까지 단계가 proactive_level 이상으로 간 적이 없으면 1
outcome 별: +1 → 식 그대로 · 0 → 이득 항(ΔSLO·Δlat·proactive) 0, 비용 항만 (0 이하) · −1 → −1 고정.
가중치·ε·normal_p99_ms·normal_error_rate·side_effect_penalty·max_wait_s_default·proactive_level 은 rules/policy.yaml reward: 에서만 읽는다 (코드에 숫자 없음).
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


def _ratio_gain(before: float | None, after: float | None, floor: float, eps: float) -> float:
    """(b − a) / b, b = max(before, floor), a = max(after, floor), [−1, 1]. 어느 쪽이든 없으면 0.
    floor = 정상 기준(normal_*). 둘 다 기준 아래면 0 — 정상 범위 안의 비율 변화는 이득도 손해도 아니다 (#75)."""
    if before is None or after is None:
        return 0.0
    b, a = max(before, floor), max(after, floor)
    return _clip((b - a) / max(b, eps))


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

    slo = _ratio_gain(_num(before, "error_rate"), _num(after, "error_rate"), float(w["normal_error_rate"]), eps)
    lat = _ratio_gain(_num(before, "p99_ms", "p99"), _num(after, "p99_ms", "p99"), float(w["normal_p99_ms"]), eps)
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
    """로그 한 토막: reward=+0.26 (slo +0.00 lat +0.39 res -0.20 dis -0.30 rec -0.79 pro +1)."""
    t = r.get("terms")
    if not t:
        return f"reward={r['reward']:+.2f} (outcome 그대로)"
    inner = " ".join(f"pro {t[k]:+.0f}" if k == "pro" else f"{k} {t[k]:+.2f}" for k in TERMS)
    return f"reward={r['reward']:+.2f} ({inner})"
