"""RCA MCP 서버 /mcp (RCA_HOST:RCA_PORT, 기본 127.0.0.1:8105). 도구 4개: report_evidence, report_verification, get_incident, approve_action.
별칭 2개: submit_card(= report_evidence), submit_verification(= report_verification).
approve_action(incident_id, action_id, decision, approver, note) — awaiting_approval 장애의 승인(approve)·거절(reject). 인자만, 봉투 아님.
승인 모드는 policy.yaml approval.mode (환경변수 RCA_APPROVAL_MODE 우선): recommend(기본) 는 require_approval 후보를 추천(pending_approval
kind "recommendation")으로만 남기고 auto 후보를 바로 실행 — 그 상태의 approve_action 은 거절. wait 는 첫 require_approval 에서 승인 대기.
검증 카드(report_verification, 11/30 #51 · PR #58 리뷰): 조치가 실제로 적용됐을 때(pipeline.action_executed — executed.ok True)만 outcome 으로 닫는다
(+1 resolved · 0 escalated · −1 롤백/escalated, 보상·점수표·store_evaluation executed true). dry-run 까지만이면 outcome 과 무관하게
**열린** escalated "dry-run 까지만 — 실제 적용 안 됨. 검증 결과(+1)는 참고. 조치 A3 확인 필요" (pipeline.escalate → escalated_close_s 타이머 +
닫기 전 확인을 그대로 탄다) — 점수표 갱신 없음, store_evaluation 안 보냄. 정정(revised) 카드는 outcome·note 만 고친다 (닫지 않는다).
INC 번호는 data/incident_seq.json 에 남겨 재시작 뒤 이어 간다 (incidents.IncidentStore).
(12/01, #59) 시작 로그에 kubectl namespace · context(RCA_KUBE_CONTEXT) · RCA_EXECUTE 를 한 줄로 (actuator.settings_line). RCA_EXECUTE=1 인데 컨텍스트가 없으면
실제 적용(pipeline)·롤백(_rollback_possible)을 거부한다 — 롤백은 "악화 — 수동 롤백 필요" 로.
(12/01, 팀장 리뷰) 실제로 적용된 조치가 있는 열린 장애(pipeline.action_executed — 롤아웃 미완료 · start_verification 확인 불가 · 검증 응답 없음으로 열린 escalated)는
카드가 붙거나 단계가 올라도 파이프라인을 다시 돌리지 않는다(_start_pipeline, 로그 "재실행 안 함 — 이미 적용된 조치 A3 있음, 사람 확인 필요") — 카드는 붙고 닫기 타이머만 다시.
dry-run 까지만인 장애는 지금처럼 다시 돈다.

실행: python -m rca.server
바인드 주소: 환경변수 RCA_HOST(기본 127.0.0.1 — 공용 서버는 연구실 규칙대로 로컬만, 외부는 SSH 터널) · RCA_PORT(기본 8105).
노트북에서 팀원이 직접 붙게 하려면 RCA_HOST=0.0.0.0.
"""
import asyncio
import os
import sys
from datetime import datetime, timezone

from mcp.server.fastmcp import FastMCP

from common.envelope import Envelope, new_res_id, parse_card, reject
from rca import actuator, clients, gate, llm, pipeline, planner, reward
from rca.incidents import KEEP_SECONDS, Incident, IncidentStore, iso
from rca.level import LevelJudge
from rca.logline import say
from rca.planner import load_policy          # 보상 계산용. 타이머 값(rediagnose_s·relink_s·escalated_close_s)은 pipeline.load_policy 로 읽는다

EVIDENCE_TYPES = {"detection", "prediction", "evidence"}
NO_RERUN = {"awaiting_approval", "executing", "verifying"}   # 승인 대기·조치가 나간 뒤엔 카드가 더 와도 다시 돌리지 않는다
# pipeline.run 과 pipeline.decide(approve_action 뒤·타임아웃 뒤)가 도는 동안은 inc.pipeline_running — 그 사이 온 카드는 rerun 플래그로 막고
# 끝난 뒤(상태가 NO_RERUN 이 아니면) 한 바퀴 더. 겹쳐 돌지 않는다
# 재진단 (11/26): 원인이 없는 채 열려 있는 장애(REDIAGNOSE_STATUSES 이고 cause None)는 파이프라인이 끝날 때 policy rediagnose_s 뒤
# 다시 돌리는 타이머(inc.rediagnose_timer)를 건다 — Metric 예측 카드가 10분에 한 장이라 카드만 기다리면 Log·Trace 가 뒤에 내놓은 증거를 못 본다.
# 카드가 붙을 때도 단계가 안 올랐어도 직전 실행에서 CARD_REDIAGNOSE_GAP_S 지났으면 다시 돈다 (너무 잦은 재진단 방지).
REDIAGNOSE_STATUSES = {"diagnosing", "escalated"}
CARD_REDIAGNOSE_GAP_S = 60
APPROVAL_DECISIONS = {"approve": "executing", "reject": "planned"}   # approve_action decision → 응답에 돌려주는 바로 다음 status
# 검증 카드 context.outcome → (상태, note). 세 경우 모두 closed_at 을 채운다 (SPEC 2절) — 조치가 실제로 적용됐을 때(pipeline.action_executed)만.
# −1 은 RCA_EXECUTE=1 이고 조치가 실제로 적용됐고 rollback_command 가 있으면 롤백을 돌린 뒤 rolled_back(실패하면 escalated "롤백 실패")
OUTCOMES = {1: ("resolved", None),
            0: ("escalated", "조치 효과 없음 — 사람 확인"),
            -1: ("escalated", "악화 — 수동 롤백 필요")}
ROLLING_BACK_NOTE = "악화 — 롤백 실행 중"
# (11/30, #51 · PR #58 리뷰) 실제 실행이 아닌 장애(dry-run 까지 · 가정값으로 안 돌림 — executed.ok 가 True 가 아님)에 검증 카드가 오면 outcome 과 무관하게
# **열린 escalated** 로 둔다(pipeline.escalate — 닫기 타이머·닫기 전 확인을 그대로 탄다) — 실제로 바뀐 것이 없으니 +1 이어도 resolved 가 아니다.
# outcome 은 참고로만(incident.outcome), 점수표 갱신 없음, store_evaluation 은 보내지 않는다 (열린 장애라 resolved_at 이 없고 #56 도 저장 안 함).
NOT_EXECUTED_NOTE = "dry-run 까지만 — 실제 적용 안 됨{why}. 검증 결과({outcome:+d})는 참고. 조치 {action_id} 확인 필요"
# 닫힌 장애에 context.revised: true 검증 카드(Metric 의 정정)가 오면: −1 은 실행됐으면 롤백 → rolled_back, 0 은 escalated 로 다시 닫고
# store_evaluation 을 같은 incident_id 로 다시 보내 정정(Knowledge 가 upsert) + 점수표도 정정 reward 로 갱신. +1 은 기록만.
# 실제 실행이 아닌 장애의 정정 카드는 열려 있든(타이머 대기) 닫혔든 outcome·note("정정 — dry-run 까지만 …")만 고친다 — 닫지도 다시 열지도 않는다
REVISED = {0: ("escalated", "정정 — 조치 효과 없음"),
           -1: ("escalated", "정정 — 악화, 수동 롤백 필요")}

DEFAULT_HOST, DEFAULT_PORT = "127.0.0.1", 8105


def bind() -> tuple[str, int]:
    """서버가 붙을 (host, port). 환경변수 RCA_HOST·RCA_PORT, 없거나 비어 있으면 127.0.0.1:8105. RCA_PORT 가 숫자가 아니면 ValueError."""
    host = os.environ.get("RCA_HOST") or DEFAULT_HOST
    port_s = os.environ.get("RCA_PORT") or ""
    try:
        port = int(port_s) if port_s.strip() else DEFAULT_PORT
    except ValueError:
        raise ValueError(f"RCA_PORT 는 포트 번호여야 함 (받음: {port_s!r})") from None
    return host, port


HOST, PORT = bind()
mcp = FastMCP("rca", host=HOST, port=PORT, stateless_http=True)
store = IncidentStore()
judges: dict[str, LevelJudge] = {}      # 서비스마다 하나 (히스테리시스 때문)
_tasks: set[asyncio.Task] = set()       # 뒤에서 도는 파이프라인 (GC 방지용 참조)


def reset():
    """테스트용: 메모리 상태 비우기."""
    global store
    store = IncidentStore()
    judges.clear()
    gate.reset()


def _judge(env: Envelope) -> int:
    current = {"burn_rate": env.burn_rate.worst() if env.burn_rate else {}, "no_response": False}
    forecasts = []
    if env.probability is not None and env.horizon_min is not None:
        forecasts.append({"source": env.source, "horizon_min": env.horizon_min,
                          "probability": env.probability})
    judge = judges.setdefault(env.service, LevelJudge())
    return judge.judge(current=current, forecasts=forecasts).level


def _duplicate(env: Envelope) -> dict | None:
    prev = store.seen_msg.get(env.msg_id)
    return {**prev, "duplicate": True} if prev else None


def _wrong_type(env: Envelope, allowed: set[str]) -> dict:
    return reject("invalid_envelope", "type",
                  f"type must be one of {sorted(allowed)}, got '{env.type}'", env.msg_id)


def _log(card: dict, res: dict) -> dict:
    """받은 카드와 결과를 stdout에 한 줄로. 통합 때 메시지가 도착했는지 눈으로 보기 위해."""
    c = card if isinstance(card, dict) else {}
    head = f"[card] source={c.get('source')} msg_id={c.get('msg_id')} type={c.get('type')}"
    if res.get("duplicate"):
        tail = "duplicate"
    elif res.get("accepted"):
        tail = "accepted"
        if "level" in res:
            tail += f" level={res['level']} {res['incident_id']} attached={str(res['attached']).lower()}"
        elif c.get("incident_id"):
            tail += f" {c['incident_id']}"
    else:
        e = res.get("error") or {}
        tail = f"REJECTED code={e.get('code')} field={e.get('field')}"
        say(f"카드 거절 {c.get('source')} {c.get('type')} msg_id={c.get('msg_id')} "
            f"error={e.get('code')} ({e.get('field')}: {e.get('message')})")
    print(f"{head} → {tail}", flush=True)
    return res


@mcp.tool()
def report_evidence(card: dict) -> dict:
    """Metric·Log·Trace가 탐지·예측·증거 카드를 보낸다 (type ∈ detection, prediction, evidence)."""
    return _log(card, _report_evidence(card))


def _report_evidence(card: dict) -> dict:
    env, err = parse_card(card)
    if err:
        return err
    if env.type not in EVIDENCE_TYPES:
        return _wrong_type(env, EVIDENCE_TYPES)
    if dup := _duplicate(env):
        return dup

    now = datetime.now(timezone.utc)
    res = {"accepted": True, "msg_id": new_res_id(now), "reply_to": env.msg_id}
    prev = store.open_for(env.service)
    prev_level = prev.level if prev else 0
    if env.burn_rate is not None or env.probability is not None:
        # 열린 장애의 단계는 카드 한 장으로 내려가지 않는다 (새로 열 때는 판정값 그대로)
        level = max(prev_level, _judge(env))
    elif env.source == "log" and env.type == "detection":
        # Log 탐지 카드(burn_rate·probability 없음)는 열린 장애가 없으면 Level 1로 새로 연다. 있으면 그대로 붙임
        level = prev_level or 1
    else:
        # Trace detection 등은 단계 판정 재료가 없다 → 판정기를 건드리지 않고 기존 단계 그대로 붙이기만
        # (열린 장애가 없으면 0 → 보관)
        level = prev_level
    pol = pipeline.load_policy()
    hit = store.attach_or_open(env, level, now, relink_s=pol.get("relink_s"))
    if hit is None:
        res |= {"incident_id": None, "service": env.service, "level": 0, "attached": False,
                "note": f"kept_as_supporting_evidence_{KEEP_SECONDS}s"}
        say(f"(보관) 카드 수신 {env.source} {env.type} {env.service} msg_id={env.msg_id} level=0 status=kept new")
    else:
        inc, attached = hit
        res |= {"incident_id": inc.incident_id, "service": env.service, "level": inc.level,
                "attached": attached}
        previous = f" previous={inc.previous_incident_id}" if not attached and inc.previous_incident_id else ""
        say(f"{inc.incident_id} 카드 수신 {env.source} {env.type} {env.service} msg_id={env.msg_id} "
            f"level={inc.level} status={inc.status} {'attached' if attached else 'new'}{previous}")
        if attached and inc.pending_approval is not None:   # 승인 대기(또는 추천 기록) 뒤 붙은 카드 수·시각 — 사람이 급한지 보게
            inc.pending_approval["cards_since"] = inc.pending_approval.get("cards_since", 0) + 1
            inc.pending_approval["last_card_at"] = iso(now)
        if not attached or inc.level > prev_level:      # 새로 열렸거나 단계가 올랐을 때
            if not _start_pipeline(inc) and inc.status == "escalated":   # (12/01) 적용된 조치가 있어 안 돌면 — 카드는 붙었으니 닫기 타이머만 다시
                pipeline.touch_escalated(inc, pol)
        elif _needs_rediagnosis(inc) and _since_last_run(inc, now) >= CARD_REDIAGNOSE_GAP_S:
            say(f"{inc.incident_id} 카드 붙음 — 원인 없는 {inc.status} 라 다시 진단 (직전 실행 {_since_last_run(inc, now):.0f}초 전)")
            _start_pipeline(inc)
        elif inc.status == "escalated":                 # 카드만 붙음 — 닫기 타이머는 마지막 카드 기준으로 다시
            pipeline.touch_escalated(inc, pol)
    store.seen_msg[env.msg_id] = res
    return res


def _needs_rediagnosis(inc: Incident) -> bool:
    """원인이 없는 채 열려 있는 장애: diagnosing(L1 원인 불명) 또는 escalated 인데 cause None (L2+ 원인 없음·파이프라인 실패)."""
    return inc.is_open and inc.cause is None and inc.status in REDIAGNOSE_STATUSES


def _since_last_run(inc: Incident, now: datetime) -> float:
    return float("inf") if inc.last_run_at is None else (now - inc.last_run_at).total_seconds()


def _schedule_rediagnose(inc: Incident):
    """파이프라인이 끝났는데 원인이 없으면 policy rediagnose_s 뒤 다시 돌리는 타이머. 원인이 나왔거나 닫혔으면 안 건다.
    (load_policy 는 pipeline 모듈 것을 쓴다 — 테스트가 타이머 값을 그쪽에서 바꿔 끼운다.)"""
    if not _needs_rediagnosis(inc):
        return
    wait_s = pipeline.load_policy().get("rediagnose_s")
    if wait_s is None:
        return
    if inc.rediagnose_timer is not None:
        inc.rediagnose_timer.cancel()
    inc.rediagnose_timer = asyncio.get_running_loop().create_task(_rediagnose_later(inc, float(wait_s)))


async def _rediagnose_later(inc: Incident, wait_s: float):
    await asyncio.sleep(wait_s)
    inc.rediagnose_timer = None
    if _needs_rediagnosis(inc) and not inc.pipeline_running:
        say(f"{inc.incident_id} 재진단 ({wait_s:g}초 경과, 원인 없는 {inc.status})")
        _start_pipeline(inc)


def _start_pipeline(inc: Incident) -> bool:
    """pipeline.run 을 뒤에서 돌린다. 응답은 기다리지 않는다. 돌리지 않으면(NO_RERUN · 이미 적용된 조치 있음 · 루프 밖) False.
    (12/01, 팀장 리뷰) 실제로 적용된 조치가 있는 열린 장애(pipeline.action_executed — 롤아웃 미완료·start_verification 확인 불가·검증 응답 없음으로
    열린 escalated)는 카드가 붙거나 단계가 올라도 다시 돌지 않는다 — 다시 돌면 A3 가 또 자동 실행(한도가 또 1.5배)되고 inc.actions 가 새 조치로 바뀌어
    처음 값의 rollback_command 가 사라진다. 사람이 확인할 몫. dry-run 까지만인 장애(적용 없음)는 지금처럼 다시 돈다."""
    if inc.status in NO_RERUN:
        say(f"{inc.incident_id} {inc.status} 중 — 카드만 붙임, 파이프라인 다시 안 돌림")
        return False
    if inc.is_open and pipeline.action_executed(inc):
        say(f"{inc.incident_id} 재실행 안 함 — 이미 적용된 조치 {inc.actions[0]['action_id']} 있음, 사람 확인 필요")
        return False
    if inc.pipeline_running:
        inc.rerun = True                # 겹쳐 돌리지 않고, 끝난 뒤 새 카드까지 넣어 한 번 더
        return True
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:                # 테스트처럼 이벤트 루프 밖에서 직접 부를 때
        return False
    inc.pipeline_running = True
    inc.status = "diagnosing"
    task = loop.create_task(_run_pipeline(inc))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return True


async def _run_pipeline(inc: Incident):
    await _guarded(inc, lambda: pipeline.run(inc))


async def _guarded(inc: Incident, first):
    """first() 를 돌리고, 도는 동안 카드가 와서 rerun 이 섰으면(끝 상태가 NO_RERUN 이 아닐 때) pipeline.run 을 한 바퀴 더.
    도는 내내 inc.pipeline_running = True — _start_pipeline 이 겹쳐 띄우지 않는다. 예외는 escalated "파이프라인 실패" (서버는 산다)."""
    inc.pipeline_running = True
    try:
        inc.rerun = False
        await first()
        while inc.rerun and inc.status not in NO_RERUN:
            inc.rerun = False
            await pipeline.run(inc)
    except Exception as e:              # 파이프라인이 죽어도 서버는 산다 (escalated_close_s 뒤 닫힘)
        pipeline.escalate(inc, f"파이프라인 실패 ({type(e).__name__}: {e})")
    finally:
        inc.pipeline_running = False
        _schedule_rediagnose(inc)       # 원인이 없는 채 끝났으면 rediagnose_s 뒤 한 번 더 (원인이 나왔으면 안 건다)


@mcp.tool()
def report_verification(card: dict) -> dict:
    """Metric이 조치 검증 결과를 보낸다 (type = verification). context.outcome 으로 장애를 닫는다:
    +1 → resolved, 0 → escalated "조치 효과 없음", -1 → escalated "악화". 닫힌 뒤 점수표 갱신 + knowledge.store_evaluation."""
    return _log(card, _report_verification(card))


def _report_verification(card: dict) -> dict:
    env, err = parse_card(card)
    if err:
        return err
    if env.type != "verification":
        return _wrong_type(env, {"verification"})
    if dup := _duplicate(env):
        return dup
    inc = store.incidents.get(env.incident_id) if env.incident_id else None
    if inc is None:
        return reject("unknown_incident", "incident_id",
                      f"no incident '{env.incident_id}'", env.msg_id)
    outcome = env.context.get("outcome")
    if outcome not in OUTCOMES or isinstance(outcome, bool):
        return reject("invalid_envelope", "context.outcome",
                      f"outcome must be one of {sorted(OUTCOMES)}, got {outcome!r}", env.msg_id)

    outcome = int(outcome)
    now = datetime.now(timezone.utc)
    inc.verifications.append(env)
    res = {"accepted": True, "msg_id": new_res_id(now), "reply_to": env.msg_id}
    say(f"{inc.incident_id} 검증 카드 수신 outcome={outcome:+d} revised={env.context.get('revised')} msg_id={env.msg_id}")
    if not pipeline.action_executed(inc):
        if (note := _verify_not_executed(inc, env, outcome, now)) is not None:
            res["note"] = note
    elif not inc.is_open:
        if env.context.get("revised") is True and outcome in REVISED:
            res["note"] = _revise(inc, env, outcome, now)
        else:                           # 타임아웃 등으로 이미 닫힌 뒤 늦게 온 카드, revised +1 — 기록만
            res["note"] = f"already_closed ({inc.status})"
    elif outcome == -1 and _rollback_possible(inc):
        _start_rollback(inc, env, outcome)
    else:
        status, note = OUTCOMES[outcome]
        inc.outcome = outcome
        inc.close(status, note, now)
        say(f"{inc.incident_id} {status} (outcome {outcome:+d})" + (f": {note}" if note else ""))
        _after_close(inc, env)
    store.seen_msg[env.msg_id] = res
    return res


def _not_executed_note(inc: Incident, outcome: int, revised: bool = False) -> str:
    """실제 실행이 아닌 장애에 검증 카드가 왔을 때의 note — 조치 이름과 검증 값이 보이게. executed 에 reason 이 있으면(가정값) 같이."""
    a = inc.actions[0] if inc.actions else {}
    reason = (a.get("executed") or {}).get("reason")
    note = NOT_EXECUTED_NOTE.format(why=f"({reason})" if reason else "", outcome=outcome, action_id=a.get("action_id") or "없음")
    return f"정정 — {note}" if revised else note


def _verify_not_executed(inc: Incident, env: Envelope, outcome: int, now: datetime) -> str | None:
    """실제 실행이 아닌(dry-run 까지) 장애의 검증 카드 (PR #58 리뷰). 닫지 않는다 — pipeline.escalate 로 **열린 escalated** 에 두어
    닫기 타이머(escalated_close_s)와 닫기 전 확인(still_abnormal)을 그대로 타게 한다. outcome 은 참고로 incident.outcome 에.
    store_evaluation 은 보내지 않는다 (열린 장애라 resolved_at 이 없어 Knowledge 가 거절하고, 보내도 #56 이 저장하지 않는다).
    revised 정정 카드(열려 있든 타이머로 닫혔든)는 outcome·note 만 고친다. 돌려주는 값 = 응답 note (첫 카드는 None)."""
    revised = env.context.get("revised") is True
    if inc.is_open and inc.status != "escalated":           # 첫 검증 카드 (verifying) → 열린 escalated
        inc.outcome = outcome
        if inc.verification_timer is not None:
            inc.verification_timer.cancel()
            inc.verification_timer = None
        pipeline.escalate(inc, _not_executed_note(inc, outcome), now=now)
        say(f"{inc.incident_id} 검증 outcome {outcome:+d} 는 참고 — 실제 실행 아님, 열린 escalated 로 두고 닫기 전 확인을 기다린다")
        say(f"{inc.incident_id} store_evaluation 안 보냄 — 실제 실행 아님")
        return None
    if not revised:                                           # 이미 escalated(열림·닫힘)인데 정정도 아닌 카드 — 기록만
        return f"already_{'escalated' if inc.is_open else 'closed'} ({inc.status}, dry-run 참고)"
    say(f"{inc.incident_id} 정정 카드 (revised, outcome {inc.outcome} → {outcome:+d}, 상태 {inc.status}, "
        f"{'열림' if inc.is_open else '닫힘'}) — 실제 실행 아님, outcome·note 만 고친다")
    inc.outcome = outcome
    inc.note = _not_executed_note(inc, outcome, revised=True)
    return f"revised (dry-run 참고 — outcome {outcome:+d}, {'열림' if inc.is_open else '닫힘'} 그대로)"


def _revise(inc: Incident, env: Envelope, outcome: int, now: datetime) -> str:
    """닫힌 장애(실제 실행됨)의 정정(revised: true, outcome −1·0). −1 이고 아직 안 되돌렸으면 롤백(→ rolled_back), 아니면 REVISED 표대로
    escalated 로 다시 닫는다. 둘 다 뒤에서 점수표 정정 + store_evaluation 재전송(같은 incident_id). 응답 note 를 돌려준다."""
    before = inc.status
    say(f"{inc.incident_id} 정정 카드 (revised, outcome {inc.outcome} → {outcome:+d}, 상태 {before})")
    if outcome == -1 and _rollback_possible(inc):
        _start_rollback(inc, env, outcome)
        return f"revised ({before} → rolling back)"
    status, note = REVISED[outcome]
    inc.outcome = outcome
    inc.close(status, note, now)
    say(f"{inc.incident_id} {status} (정정 outcome {outcome:+d}): {note}")
    _after_close(inc, env)
    return f"revised ({before} → {status})"


def _rollback_possible(inc: Incident) -> bool:
    """RCA_EXECUTE=1 + RCA_KUBE_CONTEXT(#59) + 조치가 실제로 적용됨(pipeline.action_executed) + rollback_command 있음 + 아직 안 되돌림 + 이벤트 루프 안."""
    if not pipeline.execute_enabled() or not inc.actions:
        return False
    a = inc.actions[0]
    if not (pipeline.action_executed(inc) and a.get("rollback_command")) or a.get("rolled_back") is not None:
        return False
    if actuator.kube_context() is None:
        say(f"{inc.incident_id} 롤백 거부 ({actuator.NO_CONTEXT_REASON}) — 수동 롤백 필요: {a['rollback_command']}")
        return False
    try:
        asyncio.get_running_loop()
    except RuntimeError:                # 동기 테스트 — 뒤에서 돌릴 수 없으니 수동 롤백 경로로
        return False
    return True


def _start_rollback(inc: Incident, ver: Envelope, outcome: int):
    """outcome −1: 롤백을 뒤에서 돌리고 결과로 닫는다. 도는 동안 status executing · note "롤백 실행 중" (closed_at 은 아직 없음)."""
    inc.outcome = outcome
    inc.status, inc.note = "executing", ROLLING_BACK_NOTE
    if inc.verification_timer is not None:
        inc.verification_timer.cancel()
        inc.verification_timer = None
    say(f"{inc.incident_id} outcome {outcome:+d} → 롤백 실행: {inc.actions[0]['rollback_command']}")
    task = asyncio.get_running_loop().create_task(_rollback_then_close(inc, ver))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _rollback_then_close(inc: Incident, ver: Envelope):
    a = inc.actions[0]
    try:
        rb = await asyncio.to_thread(actuator.rollback, a["rollback_command"])
    except Exception as e:              # 롤백이 죽어도 장애는 닫는다
        rb = {"ok": False, "command": a["rollback_command"], "output": f"{type(e).__name__}: {e}", "reason": str(e)}
    a["rolled_back"] = pipeline.execution_view(rb, datetime.now(timezone.utc))
    if rb.get("ok") is True:
        inc.close("rolled_back", None)
        say(f"{inc.incident_id} rolled_back: {rb['command']} → {a['rolled_back']['output']}")
    else:
        inc.close("escalated", f"롤백 실패: {rb.get('reason') or a['rolled_back']['output']}")
        say(f"{inc.incident_id} escalated: {inc.note}")
    await _finish(inc, ver)


def _after_close(inc: Incident, ver: Envelope):
    """닫힌 뒤 뒤에서: 보상 계산(reward.compute) → planner.update → knowledge.store_evaluation. 실패해도 장애는 닫힌 채로."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:                # 이벤트 루프 밖(동기 테스트)에서는 보내지 않는다
        return
    task = loop.create_task(_finish(inc, ver))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def _before_after_line(ctx) -> str:
    """로그 한 토막: p99_ms 820 → 210 · error_rate 없음 → 없음. 검증 카드 context.before/after 의 두 지표 (없으면 "없음")."""
    ctx = ctx if isinstance(ctx, dict) else {}
    before, after = ctx.get("before"), ctx.get("after")

    def v(d, keys):
        x = next((d.get(k) for k in keys if isinstance(d, dict) and d.get(k) is not None), None)
        return f"{x:g}" if isinstance(x, (int, float)) and not isinstance(x, bool) else "없음"
    return " · ".join(f"{keys[0]} {v(before, keys)} → {v(after, keys)}" for keys in (("p99_ms", "p99"), ("error_rate",)))


def _reward(inc: Incident, ver: Envelope) -> dict:
    """보상 공식 (rca/reward.py, SPEC 9절) → {reward, terms}. actions[0].reward 에도 남긴다 (get_incident 에서 보임).
    계산이 안 되면(policy.yaml 에 reward 절 없음 등) 1차 방식 reward = outcome 으로 대신하고 로그만 남긴다."""
    action = inc.actions[0] if inc.actions else {}
    action_id = ver.context.get("action_id") or action.get("action_id")
    try:
        r = reward.compute(inc, ver.context, planner.candidate(action_id) if action_id else None, load_policy())
    except (KeyError, ValueError, TypeError) as e:
        r = {"reward": float(inc.outcome), "terms": None}
        say(f"{inc.incident_id} 보상 계산 실패 ({type(e).__name__}: {e}) — reward=outcome {inc.outcome:+d} 로 대신")
    if inc.actions:
        inc.actions[0]["reward"] = r
    return r


def _learn(inc: Incident, action_id: str | None, r: dict):
    """점수표 갱신: planner.update(reward=보상 공식 값). 로그에 항별 값을 같이 찍는다."""
    if inc.cause is None or action_id is None:
        say(f"{inc.incident_id} 점수표 갱신 안 함 (cause={inc.cause} action_id={action_id})")
        return
    try:
        after = planner.update(inc.cause, inc.level, action_id, reward=r["reward"])
        say(f"{inc.incident_id} 점수표 {inc.cause}/L{inc.level}/{action_id} outcome={inc.outcome:+d} {reward.fmt(r)} → {after}")
    except (ValueError, OSError) as e:
        say(f"{inc.incident_id} 점수표 갱신 실패 ({type(e).__name__}: {e})")


def evaluation_payload(inc: Incident, ver: Envelope, reward_value: float | None, executed: bool) -> dict:
    """knowledge.store_evaluation 인자 (SPEC 3절: Knowledge 필수 7 + RCA 추가 + symptom + executed).
    reward_value = 보상 공식 값(actions[].reward) — 실제 실행이 아니면 None 그대로 (점수표에 안 들어간 값). executed = pipeline.action_executed."""
    ctx = ver.context
    action = inc.actions[0] if inc.actions else {}
    action_id = ctx.get("action_id") or action.get("action_id")
    t0 = ctx.get("t0") or action.get("t0")
    recovery_s = ctx.get("decided_at_s")
    if recovery_s is None and t0 and inc.closed_at:
        recovery_s = round((inc.closed_at - datetime.fromisoformat(t0.replace("Z", "+00:00"))).total_seconds(), 1)
    return {
        "incident_id": inc.incident_id, "service": inc.service, "status": inc.status,
        "opened_at": iso(inc.opened_at), "resolved_at": iso(inc.closed_at) if inc.closed_at else None,
        "cause": inc.cause, "action_id": action_id, "outcome": inc.outcome,
        "executed": executed,                                          # (11/30) Knowledge #56: true 일 때만 validated 사례로 저장
        "confidence": inc.confidence, "recovery_s": recovery_s,
        "refuted_causes": [r.get("cause") for r in inc.refuted_causes if isinstance(r, dict)],
        "actions": [{"action_id": action_id, "t0": t0, "outcome": inc.outcome,
                     "reward": reward_value,                           # 보상 공식 값 (SPEC 9절). 실제 실행이 아니면 null
                     "side_effect": ctx.get("side_effect")}],           # side_effect 는 검증 카드 값 그대로 (목록이든 null 이든)
        "evidence_refs": inc.evidence_refs,
        "version": None, "ground_truth_cause": None,                   # 둘 다 1차엔 모름 (사람 라벨은 이후)
        "symptom": inc.symptom,                                        # 진단 때 search_cases 에 보낸 query 문장과 같은 것
    }


async def _finish(inc: Incident, ver: Envelope):
    """닫힌 뒤(실제 실행된 장애만 — dry-run 은 _verify_not_executed 가 여기로 오지 않는다): 보상 → 점수표 → store_evaluation(executed true) → 보고서."""
    executed = pipeline.action_executed(inc)
    say(f"{inc.incident_id} 검증 before/after {_before_after_line(ver.context)}")   # (#75) 보상의 Δlat·ΔSLO 재료를 그대로 남긴다
    r = _reward(inc, ver)
    payload = evaluation_payload(inc, ver, r["reward"], executed)
    _learn(inc, payload["action_id"], r)
    say(f"{inc.incident_id} store_evaluation 보냄 status={inc.status} executed={str(executed).lower()} reward={payload['actions'][0]['reward']}")
    res = await clients.acall("knowledge", "store_evaluation", **payload)
    inc.evaluation = res if isinstance(res, dict) else None
    if inc.evaluation is None:
        say(f"{inc.incident_id} knowledge.store_evaluation 확인 불가 — 장애는 {inc.status} 로 닫힌 채로")
    else:
        stored = res.get("stored", res.get("knowledge_id") is not None)     # #56 전 Knowledge(mock)는 stored 칸이 없다 — knowledge_id 로
        why = f" ({res.get('reason')})" if not stored and res.get("reason") else ""
        say(f"{inc.incident_id} store_evaluation → {res} · Knowledge 저장 {'됨' if stored else '안 됨'}{why}")
    await pipeline.write_report(inc)    # LLM 보고서 (키 있을 때만, explain 을 기다린 뒤). get_incident 의 report 로만 — payload 엔 안 넣는다


# Metric·Log 명세 v1이 쓰는 이름. 동작은 같다.
@mcp.tool()
def submit_card(card: dict) -> dict:
    """별칭: report_evidence와 같다."""
    return report_evidence(card)


@mcp.tool()
def submit_verification(card: dict) -> dict:
    """별칭: report_verification과 같다."""
    return report_verification(card)


@mcp.tool()
def approve_action(incident_id: str, action_id: str, decision: str, approver: str, note: str | None = None) -> dict:
    """승인 대기(awaiting_approval) 중인 조치에 사람이 답한다. decision ∈ approve · reject. 인자만(봉투 아님).
    approve → 그 후보를 실행 경로로(가정값 금지·RCA_EXECUTE·dry-run ok 규칙 그대로) → verifying.
    reject → 그 후보를 빼고 다음 후보부터 다시 게이트 (auto 면 실행, 또 require_approval 이면 다시 대기, 없으면 escalated).
    응답 {accepted, incident_id, action_id, decision, status}. 모르는 incident → unknown_incident,
    대기 중이 아니거나 action_id 가 다르면 invalid_envelope(field action_id).
    recommend 모드에서 추천만 남은 장애(pending_approval.kind recommendation — auto 후보가 이미 진행)는 "추천만, 승인 대기 아님" 으로 거절."""
    say(f"{incident_id} approve_action {decision} by {approver}")
    res = _approve_action(incident_id, action_id, decision, approver, note)
    tail = f"{res['status']}" if res.get("accepted") else f"REJECTED code={res['error']['code']} field={res['error']['field']}"
    print(f"[approve] {incident_id} {action_id} {decision} approver={approver} → {tail}", flush=True)
    return res


def _approve_action(incident_id: str, action_id: str, decision: str, approver: str, note: str | None) -> dict:
    inc = store.incidents.get(incident_id)
    if inc is None:
        return reject("unknown_incident", "incident_id", f"no incident '{incident_id}'", None)
    if decision not in APPROVAL_DECISIONS:
        return reject("invalid_envelope", "decision", f"decision must be one of {sorted(APPROVAL_DECISIONS)}, got {decision!r}", None)
    pending = inc.pending_approval
    if pending is not None and pending.get("kind") == "recommendation":
        running = inc.actions[0]["action_id"] if inc.actions else "auto 후보"
        return reject("invalid_envelope", "action_id",
                      f"{running} 진행 중 — {pending['action_id']}은 추천만, 승인 대기 아님 (status '{inc.status}')", None)
    if inc.status != "awaiting_approval" or pending is None:
        return reject("invalid_envelope", "action_id", f"incident is not awaiting approval (status '{inc.status}')", None)
    if action_id != pending["action_id"]:
        return reject("invalid_envelope", "action_id", f"pending action is '{pending['action_id']}', got '{action_id}'", None)
    inc.status = APPROVAL_DECISIONS[decision]      # 바로 바꿔 두 번째 approve_action 이 겹치지 않게. 이어 도는 건 뒤에서
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:                           # 이벤트 루프 밖(동기 테스트) — 응답만
        return {"accepted": True, "incident_id": incident_id, "action_id": action_id, "decision": decision, "status": inc.status}
    inc.pipeline_running = True                    # 태스크가 돌기 전에 온 카드도 rerun 경로로 (reject 는 status planned 라 NO_RERUN 이 아님)
    task = loop.create_task(_run_decision(inc, decision, approver, note))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return {"accepted": True, "incident_id": incident_id, "action_id": action_id, "decision": decision, "status": inc.status}


async def _run_decision(inc: Incident, decision: str, approver: str, note: str | None):
    """approve_action 뒤 이어 도는 파이프라인. 도는 동안 pipeline_running — 그 사이 온 카드는 _run_pipeline 과 같은 rerun 경로."""
    await _guarded(inc, lambda: pipeline.decide(inc, decision, approver=approver, note=note))


@mcp.tool()
def get_incident(incident_id: str | None = None, service: str | None = None) -> dict:
    """장애 상태 조회. incident_id가 있으면 그것으로, 없으면 service의 열린(없으면 가장 최근) 장애."""
    if not incident_id and not service:
        return reject("invalid_envelope", None, "incident_id or service is required", None)
    if incident_id:
        inc = store.incidents.get(incident_id)
    else:
        same = [i for i in store.incidents.values() if i.service == service]
        inc = store.open_for(service) or (same[-1] if same else None)
    if inc is None:
        return {"found": False, "incident_id": incident_id, "service": service}
    return inc.view()


if __name__ == "__main__":
    # Windows 콘솔(cp949)에서 로그의 '—' 같은 글자가 UnicodeEncodeError 로 파이프라인을 죽이지 않게
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    say(f"MCP 서버 http://{HOST}:{PORT}/mcp (RCA_HOST·RCA_PORT 로 바꿈)")
    say(actuator.settings_line())        # (12/01, #59) 어느 클러스터(namespace·context)로 kubectl 이 나가고 실제 적용이 켜졌는지 한 줄
    _s = llm.settings()
    say(f"LLM: {_s.provider} {_s.model} (후보 안 선택·설명·보고서, 실패 시 규칙만)" if _s.enabled
        else "LLM: 없음 (RCA_LLM_PROVIDER none 또는 RCA_LLM_API_KEY 없음 — 규칙만)")
    mcp.run(transport="streamable-http")
