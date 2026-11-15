"""파이프라인 한 바퀴: evidence.collect → cause.infer → planner.plan → 후보마다 gate.check →
첫 auto 후보의 dry-run(게이트 3에서 이미 돌린 결과) → metric.start_verification → incident 에 기록.

    await pipeline.run(incident)        # server.py 가 뒤에서 돈다. 응답은 기다리지 않는다

상태 전이: received → diagnosing → planned(후보 있음) → executing(dry-run) → verifying(start_verification 보냄)
           원인 불명 · 후보 없음 · auto 후보 없음 · Metric 확인 불가 → escalated (incident.note 에 이유)
"""
import os
from datetime import datetime, timezone

from rca import cause, clients, evidence, gate, planner
from rca.evidence import EvidenceSet
from rca.gate import State
from rca.incidents import Incident, iso
from rca.planner import ActionCandidate, load_policy

FINAL = {"verifying", "escalated", "resolved", "rolled_back"}
WAIT_LEVEL = 1          # 이 단계 이하에서 원인 불명이면 escalated 대신 diagnosing 유지 (L2 이상은 escalated)


def _last(values) -> float | None:
    for v in reversed(list(values or [])):
        if isinstance(v, (int, float)):
            return float(v)
    return None


def build_state(es: EvidenceSet, pol: dict) -> State:
    """게이트가 볼 값. metric.get_series 응답(es.series)의 cpu_cores 마지막 값 / cpu_limit_cores → cpu_ratio.
    replicas 는 응답에 있으면 그것, 없으면 policy.yaml impact_check.assume_replicas (null 이면 보류)."""
    ic = pol["impact_check"]
    cpu = _last(es.series.get("cpu_cores"))
    limit = ic.get("cpu_limit_cores")
    replicas = es.series.get("replicas")
    src, assumed = [], []
    if cpu is not None and limit:
        src.append(f"cpu_cores {cpu} / limit {limit}")
        assumed.append("cpu_limit_cores")           # limit 은 Metric 응답에 없어 policy.yaml 가정값
    if replicas is None and ic.get("assume_replicas") is not None:
        replicas = ic["assume_replicas"]
        src.append(f"replicas 가정 {replicas}")
        assumed.append("replicas")
    return State(replicas=replicas, cpu_ratio=cpu / limit if cpu is not None and limit else None,
                 kill_switch_on=os.environ.get("RCA_KILL_SWITCH") == "1", source=", ".join(src) or None,
                 assumed=assumed)


def _target(inc: Incident, cand: ActionCandidate, state: State, pol: dict) -> dict:
    return {"name": inc.service, "current": state.replicas, **((pol.get("action_params") or {}).get(cand.action_id) or {})}


def _escalate(inc: Incident, note: str) -> Incident:
    inc.status, inc.note = "escalated", note
    print(f"[rca] {inc.incident_id} escalated: {note}", flush=True)
    return inc


async def run(inc: Incident, now: datetime | None = None) -> Incident:
    now = now or datetime.now(timezone.utc)
    pol = load_policy()
    inc.status, inc.note = "diagnosing", None
    inc.actions, inc.action_plan, inc.gate_decisions = [], [], []

    es = await evidence.collect(inc, now=now)
    result = cause.infer(es, inc)
    inc.cause, inc.confidence, inc.cause_reason = result.cause, result.confidence, result.reason
    inc.refuted_causes, inc.silent_agents = result.rejected, es.silent_agents
    print(f"[rca] {inc.incident_id} 진단: cause={result.cause} confidence={result.confidence} "
          f"reason={result.reason} silent={es.silent_agents} uncoded={len(es.uncoded)}", flush=True)
    if result.cause is None:
        if inc.level <= WAIT_LEVEL:          # L1(예측 한 장)에서 원인이 안 나오면 사람에게 넘기지 않고 다음 카드를 기다린다
            inc.status, inc.note = "diagnosing", "원인 불명 — 추가 증거 대기"
            print(f"[rca] {inc.incident_id} diagnosing 유지: {inc.note} ({result.reason})", flush=True)
            return inc
        return _escalate(inc, f"원인 없음 ({result.reason})")

    plan = planner.plan(result.cause, inc.level)
    inc.action_plan = [c.view() for c in plan.candidates] + [{**e, "excluded": True} for e in plan.excluded]
    if not plan.candidates:
        return _escalate(inc, f"단계 {inc.level}에서 낼 수 있는 조치 후보 없음")
    inc.status = "planned"

    state = build_state(es, pol)
    chosen = None
    for cand in plan.candidates:
        d = gate.check(inc, result, cand, state, now=now, target=_target(inc, cand, state, pol), policy=pol)
        inc.gate_decisions.append(d.view())
        print(f"[rca] {inc.incident_id} gate {cand.action_id}: {d.result} @{d.gate} {d.gate_name} — {d.reason}", flush=True)
        if d.result == "auto":
            chosen = (cand, d)
            break
    if chosen is None:
        summary = "; ".join(f"{d['action_id']} {d['result']}@{d['gate_name']}" for d in inc.gate_decisions)
        return _escalate(inc, f"auto 후보 없음 ({summary})")

    cand, d = chosen
    inc.status = "executing"
    t0 = iso(now)
    gate.record_attempt(inc.service, cand.action_id, now)
    action = {**cand.view(), "t0": t0, "gate": d.result, "dry_run": d.dry_run, "state": state.source,
              "verification": None}
    inc.actions = [action]
    res = await clients.acall("metric", "start_verification", incident_id=inc.incident_id, service=inc.service,
                              action_id=cand.action_id, t0=t0)
    action["verification"] = res
    if isinstance(res, dict) and res.get("accepted"):
        inc.status = "verifying"
        print(f"[rca] {inc.incident_id} verifying: {cand.action_id} t0={t0} max_wait_s={res.get('max_wait_s')}", flush=True)
    else:
        _escalate(inc, f"metric.start_verification 확인 불가 ({cand.action_id} dry-run 뒤)")
    return inc
