"""파이프라인 한 바퀴: evidence.collect → cause.infer → planner.plan → 후보마다 gate.check →
첫 auto 후보의 dry-run(게이트 3에서 이미 돌린 결과) → (RCA_EXECUTE=1 이면 actuator.execute) → metric.start_verification → incident 에 기록.

    await pipeline.run(incident)        # server.py 가 뒤에서 돈다. 응답은 기다리지 않는다

상태 전이: received → diagnosing → planned(후보 있음) → executing(dry-run · 실제 적용) → verifying(start_verification 보냄)
           원인 불명 · 후보 없음 · auto 후보 없음 · 실행 실패 · Metric 확인 불가 → escalated (incident.note 에 이유)
실제 적용: 환경변수 RCA_EXECUTE=1 이고 게이트가 auto 이고 dry-run ok 가 True(진짜 --dry-run=server 성공) 일 때만
           actuator.execute 를 to_thread 로 돌리고 actions[0].executed = {ok, command, output(마지막 줄), at} 에 남긴다.
           실패하면 escalated "실행 실패: …" (start_verification 은 보내지 않는다). RCA_EXECUTE 가 없으면 dry-run 까지 (executed: null).
           dry-run ok 가 None(kubectl·클러스터 없음)이면 RCA_EXECUTE=1 이어도 실행하지 않는다.
           가정값이 하나라도 있으면(state.assumed: replicas·cpu_limit_cores, target.assumed: memory_limit) RCA_EXECUTE=1 이어도
           실행하지 않고 executed = {ok: None, reason: "가정값 있음 — 실행 안 함: memory_limit"} 으로 남긴다 (dry-run 까지만).
롤백 준비: 카탈로그 rollback_cmd 를 실행 때의 target 으로 채워 actions[0].rollback_command 에 둔다 (A3: 실행 전 한도, A1: 원래 replicas).
           채울 값이 None 이면(현재 한도를 못 읽음) 명령을 만들지 않는다 (null). 검증 outcome −1 이면 server.report_verification 이 이것을 돌린다.
verifying 뒤에는 policy.yaml verification_timeout_s 안에 검증 카드(server.report_verification)가 와야 한다.
안 오면 escalated "검증 응답 없음" 으로 닫는다 (incident.verification_timer).
파이프라인 escalated(원인 없음 L2+·후보 없음·auto 후보 없음·실행 실패·start_verification 확인 불가)는 열린 채로 두되
policy.yaml escalated_close_s(600초) 뒤 closed_at 을 채운다(note 유지, incident.escalate_timer) — 그 뒤 같은 서비스 카드는 새 INC.
그 안에 카드가 와서 파이프라인이 다시 돌면 타이머는 취소. L1 원인 불명 diagnosing 대기는 타이머 없이 그대로.

gate.check 는 안에서 kubectl dry-run(subprocess, 최대 15초)을 돌리므로 asyncio.to_thread 로 — 이벤트 루프(다른 카드 수신)를 막지 않는다.
"""
import asyncio
import os
from datetime import datetime, timezone

from rca import actuator, cause, clients, evidence, gate, planner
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


def build_state(es: EvidenceSet, pol: dict, snapshot: dict | None = None) -> State:
    """게이트가 볼 값. cpu_ratio = metric.get_series 응답(es.series) cpu_cores 마지막 값 / (replicas × cpu_limit_cores).
    snapshot = actuator.deployment_snapshot (파이프라인이 한 바퀴에 한 번 찍어 넘긴다. None = 못 읽음).
    replicas: Metric 응답 → snapshot .spec.replicas → policy.yaml impact_check.assume_replicas (가정값 표시, null 이면 보류).
    cpu_limit_cores: snapshot limits.cpu → policy.yaml impact_check.cpu_limit_cores (가정값 표시)."""
    ic = pol["impact_check"]
    cpu = _last(es.series.get("cpu_cores"))
    replicas = es.series.get("replicas")
    src, assumed = [], []
    if replicas is None:
        replicas = actuator.current_replicas(snapshot)
        if replicas is not None:
            src.append(f"replicas {replicas} (deployment)")
    if replicas is None and ic.get("assume_replicas") is not None:
        replicas = ic["assume_replicas"]
        src.append(f"replicas 가정 {replicas}")
        assumed.append("replicas")
    limit = actuator.current_cpu_limit_cores(snapshot)
    limit_from = "deployment"
    if limit is None:
        limit, limit_from = ic.get("cpu_limit_cores"), "가정"
    ratio = None
    if cpu is not None and limit and replicas:
        ratio = cpu / (replicas * limit)
        src.append(f"cpu_cores {cpu} / (replicas {replicas} × limit {limit} ({limit_from}))")
        if limit_from == "가정":
            assumed.append("cpu_limit_cores")       # Metric 응답에 없고 Deployment 도 못 읽어 policy.yaml 가정값
    return State(replicas=replicas, cpu_ratio=ratio, kill_switch_on=os.environ.get("RCA_KILL_SWITCH") == "1",
                 source=", ".join(src) or None, assumed=assumed)


def _target(inc: Incident, cand: ActionCandidate, state: State, pol: dict, snapshot: dict | None = None) -> dict:
    """dry-run 템플릿을 채울 값. A3 는 snapshot 의 현재 메모리 한도(없으면 None → 가정값)로 새 한도를 정한다."""
    target = {"name": inc.service, "current": state.replicas}
    params = (pol.get("action_params") or {}).get(cand.action_id) or {}
    if cand.action_id == "A3":
        target |= actuator.memory_target(actuator.current_memory_limit(snapshot), params)
    else:
        target |= params
    return target


def _parameters(cand: ActionCandidate, target: dict) -> dict:
    """start_verification 의 parameters: 카탈로그 parameters 템플릿({memory: "<value>"})을 dry-run 과 같은 target 으로 채운다."""
    out = {}
    for key, tpl in cand.parameters.items():
        try:
            out[key] = actuator.fill(tpl, target)
        except KeyError:
            out[key] = None
    return out


def _affected_services(inc: Incident, es: EvidenceSet) -> list[str]:
    """[service] + Trace EV-12 의 data.callee (순서 유지, 중복 제거)."""
    out = [inc.service]
    for item in es.by_code("EV-12"):
        callee = item.data.get("callee")
        if isinstance(callee, str) and callee not in out:
            out.append(callee)
    return out


def _evidence_refs(es: EvidenceSet) -> list[dict]:
    refs = []
    for i in es.items:
        ref = {"source": i.source, "evidence_id": i.id, "usage": "selected"}
        if i.data.get("template_id"):
            ref["template_id"] = i.data["template_id"]
        refs.append(ref)
    return refs


def execution_view(res: dict, now: datetime) -> dict:
    """actions[0].executed / rolled_back 에 남기는 모양: {ok, command, output(마지막 줄), at}."""
    return {"ok": res.get("ok"), "command": res.get("command"),
            "output": actuator.short_reason(res.get("output") or ""), "at": iso(now)}


def execute_enabled() -> bool:
    return os.environ.get("RCA_EXECUTE") == "1"


def assumed_values(state: State, target: dict) -> list[str]:
    """실행 전 확인: 가정값으로 채운 칸 이름 (state.assumed + target.assumed, 순서 유지·중복 제거). 비어 있어야 실제 실행."""
    out = []
    for name in list(state.assumed or []) + list(target.get("assumed") or []):
        if name not in out:
            out.append(name)
    return out


def escalate(inc: Incident, note: str, pol: dict | None = None) -> Incident:
    """escalated 로 두고(닫지는 않음) policy.yaml escalated_close_s 뒤에 닫는 타이머를 건다. server 의 파이프라인 실패 경로도 쓴다."""
    inc.status, inc.note = "escalated", note
    print(f"[rca] {inc.incident_id} escalated: {note}", flush=True)
    close_s = (pol or load_policy()).get("escalated_close_s")
    if close_s is not None:
        _start_escalate_timer(inc, float(close_s))
    return inc


async def _verification_timeout(inc: Incident, timeout_s: float):
    await asyncio.sleep(timeout_s)
    if inc.status == "verifying" and inc.is_open:
        inc.verification_timer = None
        inc.close("escalated", "검증 응답 없음")
        print(f"[rca] {inc.incident_id} escalated: 검증 응답 없음 ({timeout_s}초)", flush=True)


async def _escalated_close(inc: Incident, close_s: float):
    """escalated 인 채로 close_s 지나면 closed_at 만 채운다 (note 그대로). 그 사이 상태가 바뀌었으면 아무것도 안 함."""
    await asyncio.sleep(close_s)
    inc.escalate_timer = None
    if inc.status == "escalated" and inc.is_open:
        inc.close("escalated", inc.note)
        print(f"[rca] {inc.incident_id} escalated 닫음 ({close_s:g}초 경과): {inc.note}", flush=True)


def _start_timer(inc: Incident, timeout_s: float):
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    inc.verification_timer = loop.create_task(_verification_timeout(inc, timeout_s))


def _start_escalate_timer(inc: Incident, close_s: float):
    _cancel_escalate_timer(inc)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:                # 이벤트 루프 밖(동기 테스트) — 타이머 없이 escalated 로만
        return
    inc.escalate_timer = loop.create_task(_escalated_close(inc, close_s))


def _cancel_escalate_timer(inc: Incident):
    if inc.escalate_timer is not None:
        inc.escalate_timer.cancel()
        inc.escalate_timer = None


async def run(inc: Incident, now: datetime | None = None) -> Incident:
    now = now or datetime.now(timezone.utc)
    pol = load_policy()
    _cancel_escalate_timer(inc)         # escalated 로 기다리던 중 새 카드로 다시 도는 경우 — 닫기 타이머 취소
    inc.status, inc.note = "diagnosing", None
    inc.actions, inc.action_plan, inc.gate_decisions = [], [], []

    es = await evidence.collect(inc, now=now)
    result = cause.infer(es, inc)
    inc.cause, inc.confidence, inc.cause_reason = result.cause, result.confidence, result.reason
    inc.refuted_causes, inc.silent_agents = result.rejected, es.silent_agents
    inc.symptom, inc.evidence_refs = es.query, _evidence_refs(es)
    print(f"[rca] {inc.incident_id} 진단: cause={result.cause} confidence={result.confidence} "
          f"reason={result.reason} silent={es.silent_agents} uncoded={len(es.uncoded)}", flush=True)
    if result.cause is None:
        if inc.level <= WAIT_LEVEL:          # L1(예측 한 장)에서 원인이 안 나오면 사람에게 넘기지 않고 다음 카드를 기다린다
            inc.status, inc.note = "diagnosing", "원인 불명 — 추가 증거 대기"
            print(f"[rca] {inc.incident_id} diagnosing 유지: {inc.note} ({result.reason})", flush=True)
            return inc
        return escalate(inc, f"원인 없음 ({result.reason})", pol)

    plan = planner.plan(result.cause, inc.level)
    inc.action_plan = [c.view() for c in plan.candidates] + [{**e, "excluded": True} for e in plan.excluded]
    if not plan.candidates:
        return escalate(inc, f"단계 {inc.level}에서 낼 수 있는 조치 후보 없음", pol)
    inc.status = "planned"

    # Deployment 현재 값(replicas·CPU limit·메모리 한도)은 한 바퀴에 kubectl 한 번 — subprocess 라 스레드에서
    snapshot = await asyncio.to_thread(actuator.deployment_snapshot, inc.service)
    state = build_state(es, pol, snapshot)
    chosen = None
    for cand in plan.candidates:
        target = _target(inc, cand, state, pol, snapshot)
        # kubectl dry-run 은 subprocess 라 스레드에서 — 그동안 서버는 다른 카드를 받는다
        d = await asyncio.to_thread(gate.check, inc, result, cand, state, now=now, target=target, policy=pol)
        inc.gate_decisions.append(d.view())
        print(f"[rca] {inc.incident_id} gate {cand.action_id}: {d.result} @{d.gate} {d.gate_name} — {d.reason}", flush=True)
        if d.result == "auto":
            chosen = (cand, d, target)
            break
    if chosen is None:
        summary = "; ".join(f"{d['action_id']} {d['result']}@{d['gate_name']}" for d in inc.gate_decisions)
        return escalate(inc, f"auto 후보 없음 ({summary})", pol)

    cand, d, target = chosen
    inc.status = "executing"
    t0 = iso(now)
    gate.record_attempt(inc.service, cand.action_id, now)
    parameters = _parameters(cand, target)
    action = {**cand.view(), "t0": t0, "gate": d.result, "dry_run": d.dry_run, "state": state.source,
              "target": target, "parameters": parameters, "executed": None,
              "rollback_command": actuator.rollback_command(cand, target), "rolled_back": None, "verification": None}
    inc.actions = [action]

    # 실제 적용 — RCA_EXECUTE=1 + 게이트 auto + 가정값 없음 + dry-run 이 진짜로 통과(ok True)했을 때만
    if execute_enabled():
        if assumed := assumed_values(state, target):
            reason = f"가정값 있음 — 실행 안 함: {', '.join(assumed)}"
            action["executed"] = {"ok": None, "reason": reason}
            print(f"[rca] {inc.incident_id} execute {cand.action_id} 건너뜀 — {reason}", flush=True)
        elif d.dry_run and d.dry_run.get("ok") is True:
            ex = await asyncio.to_thread(actuator.execute, cand, target)
            action["executed"] = execution_view(ex, datetime.now(timezone.utc))
            print(f"[rca] {inc.incident_id} execute {cand.action_id}: ok={ex['ok']} {ex['command']} → {action['executed']['output']}",
                  flush=True)
            if ex["ok"] is not True:
                return escalate(inc, f"실행 실패: {ex.get('reason') or action['executed']['output']}", pol)
        else:
            why = (d.dry_run or {}).get("reason", "dry-run 결과 없음")
            print(f"[rca] {inc.incident_id} execute {cand.action_id} 건너뜀 — dry-run 확인 못 함 ({why})", flush=True)
    res = await clients.acall("metric", "start_verification", incident_id=inc.incident_id, service=inc.service,
                              action_id=cand.action_id, target=f"deployment/{inc.service}", parameters=parameters,
                              t0=t0, affected_services=_affected_services(inc, es), level=inc.level)
    action["verification"] = res
    if isinstance(res, dict) and res.get("accepted"):
        inc.status = "verifying"
        timeout_s = pol["verification_timeout_s"]
        _start_timer(inc, timeout_s)
        print(f"[rca] {inc.incident_id} verifying: {cand.action_id} t0={t0} max_wait_s={res.get('max_wait_s')} "
              f"(검증 카드 {timeout_s}초 대기)", flush=True)
    else:
        escalate(inc, f"metric.start_verification 확인 불가 ({cand.action_id} dry-run 뒤)", pol)
    return inc
