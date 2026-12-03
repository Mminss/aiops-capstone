"""파이프라인 한 바퀴: evidence.collect → cause.infer → planner.plan → 후보마다 gate.check →
첫 auto 후보의 dry-run(게이트 3에서 이미 돌린 결과) → (RCA_EXECUTE=1 이면 actuator.execute) → metric.start_verification → incident 에 기록.

    await pipeline.run(incident)        # server.py 가 뒤에서 돈다. 응답은 기다리지 않는다

상태 전이: received → diagnosing → planned(후보 있음) → executing(dry-run · 실제 적용) → verifying(start_verification 보냄)
           원인 불명 · 후보 없음 · auto 후보 없음 · 실행 실패 · Metric 확인 불가 → escalated (incident.note 에 이유)
           단, L1(WAIT_LEVEL 이하)에서 원인 불명이거나 단계 때문에 후보가 없으면 escalated 대신 diagnosing 으로 두고 다음 카드(L2 탐지)를 기다린다
           — action_plan(제외 사유)·cause·confidence 는 그대로 남아 get_incident 에 보인다. 단계가 오르면 server 가 다시 돌린다.
           (11/29) 후보가 전부 "구현이 없어"(planner EXCLUDED_UNIMPLEMENTED — downstream_dependency 의 A15·A17·A16 처럼 카탈로그에 실행 정의가 없음) 제외됐으면
           단계가 올라도 조치가 없으므로 L1 이라도 기다리지 않고 escalated, note "원인 <cause> — 자동 조치 없음(미구현 A15, A17, A16), 사람 확인 필요".
           단계 때문에(EXCLUDED_LEVEL) 제외된 후보가 하나라도 있으면 위 동작 그대로. cause·confidence·action_plan 은 남는다.
증거 (11/29, evidence.py): 도구 호출이 실패하면 그 도구의 직전 성공 응답(incident.evidence_cache, policy evidence_reuse_s 안)을 쓰고 silent 로 안 센다.
           previous_incident_id 가 있으면 앞 장애의 카드(받은 시각이 evidence_reuse_s 안) 증거도 함께 본다. EV-12 가 같은 callee 로 2개 이상 caller 면 EV-13 을 만든다.
승인 모드 (policy.yaml approval.mode, 환경변수 RCA_APPROVAL_MODE 가 우선 — approval_settings):
  recommend(기본): 후보 순회에서 require_approval 을 만나면 pending_approval = {kind: "recommendation", action_id, gate, reason, requested_at}
           으로 기록만 하고 다음 후보를 계속 본다. auto 후보가 나오면 즉시 실행(승인 대기·타이머 없음, 추천은 그대로 남아 get_incident 에 보임).
           auto 후보가 하나도 없을 때만 첫 require_approval 후보로 승인 대기(kind "waiting").
  wait:    첫 require_approval 에서 멈춰 awaiting_approval (그 앞에 auto 후보가 없을 때. 앞에 auto 가 있으면 그것을 실행하고 묻지 않는다).
승인 대기: incident.pending_approval = {kind: "waiting", action_id, gate, reason, requested_at, expires_at, cards_since, last_card_at},
           policy.yaml approval.wait_s 타이머. cards_since·last_card_at 은 대기 시작 뒤 붙은 카드 수·시각 — server 가 카드가 붙을 때마다 올린다.
           block·hold 는 건너뛴다.
           await pipeline.decide(inc, "approve" | "reject" | "timeout", approver, note)   # server.approve_action · 타이머가 부른다
             approve → Deployment snapshot 과 그 후보의 dry-run 을 다시 돌린다(대기 동안 클러스터가 바뀔 수 있으니).
                       RCA_EXECUTE=1 이면 새 dry-run 이 ok True 가 아니면, dry-run 모드면 ok False 일 때만(None 은 게이트 3 처럼 경고 통과)
                       실행하지 않고 reject 처럼 다음 후보로 (note "승인 뒤 dry-run 실패", gate_decisions 항목에 rechecked_at·recheck_dry_run).
                       통과하면 아래 실행 경로 그대로(가정값 금지·RCA_EXECUTE·dry-run ok 확인 전부) → verifying
             reject · timeout → 그 후보를 빼고 다음 후보부터 다시 게이트 순회 (auto 면 실행, 또 require_approval 이면 다시 대기,
                               없으면 escalated "승인 거절/시간 초과 — 남은 후보 없음")
           시작·승인·거절·시간 초과는 data/approvals.jsonl 에 한 줄씩 (gate.record_approval). 대기 중엔 카드가 와도 다시 돌지 않는다 (server NO_RERUN).
           멈춘 자리(증거·원인·후보·state·snapshot)는 incident.approval_ctx 에 두고 이어 돈다 — 다시 수집·진단하지 않는다.
           decide 가 이어 도는 동안은 incident.pipeline_running = True (server._run_decision · _approval_timeout) — 그 사이 온 카드는 rerun 경로.
           타임아웃 경로에서 decide 가 죽으면 escalate "파이프라인 실패 (…)" (server._run_decision 과 같게).
실제 적용: 환경변수 RCA_EXECUTE=1 이고 게이트가 auto 이고 dry-run ok 가 True(진짜 --dry-run=server 성공) 일 때만
           actuator.execute 를 to_thread 로 돌리고 actions[0].executed = {ok, command, output(마지막 줄), at} 에 남긴다.
           실패하면 escalated "실행 실패: …" (start_verification 은 보내지 않는다). RCA_EXECUTE 가 없으면 dry-run 까지 (executed: null).
           dry-run ok 가 None(kubectl·클러스터 없음)이면 RCA_EXECUTE=1 이어도 실행하지 않는다.
           가정값이 하나라도 있으면(state.assumed: replicas·cpu_limit_cores, target.assumed: memory_limit) RCA_EXECUTE=1 이어도
           실행하지 않고 executed = {ok: None, reason: "가정값 있음 — 실행 안 함: memory_limit"} 으로 남긴다 (dry-run 까지만).
롤백 준비: 카탈로그 rollback_cmd 를 실행 때의 target 으로 채워 actions[0].rollback_command 에 둔다 (A3: 실행 전 한도, A1: 원래 replicas).
           채울 값이 None 이면(현재 한도를 못 읽음) 명령을 만들지 않는다 (null). 검증 outcome −1 이면 server.report_verification 이 이것을 돌린다.
verifying 뒤에는 policy.yaml verification_timeout_s 안에 검증 카드(server.report_verification)가 와야 한다.
안 오면 escalated "검증 응답 없음" 으로 닫는다 (incident.verification_timer) — 단 조치가 실제로 적용됐으면(12/01) 닫지 않고 열린 escalated
"검증 응답 없음 (180초) — 적용된 조치 A3 확인 필요" (아래 재실행 금지를 타게).
파이프라인 escalated(원인 없음 L2+·후보 없음·auto 후보 없음·실행 실패·start_verification 확인 불가)는 열린 채로 두되
"마지막 카드(incident.last_card_at)" 에서 policy.yaml escalated_close_s(600초) 조용하면 closed_at 을 채운다(note 유지, incident.escalate_timer)
— 그 뒤 같은 서비스 카드는 새 INC. 카드가 붙으면 server 가 touch_escalated 로 타이머를 다시 건다(11/26, 고정 600초라 장애가 쪼개지던 문제).
그 안에 카드가 와서 파이프라인이 다시 돌면 타이머는 취소하고, 다시 escalated 가 되면 같은 기준(마지막 카드)으로 다시 건다 — 재진단이 닫힘을 미루지 않는다.
L1 원인 불명·조치 단계 대기(diagnosing)는 열린 뒤 policy.yaml diagnosing_close_s(1800초) 안에 조치 단계로 못 가면
status "expired", note "예측 뒤 추가 증거 없음 (N초)" 로 닫는다 (incident.diagnosing_timer, 처음 diagnosing 으로 끝날 때 한 번 건다).
원인이 없는 채 열려 있는 장애의 재진단(policy rediagnose_s)은 server 가 돌린다 — run 은 시작할 때 incident.rediagnose_timer 를 취소하고 last_run_at 을 남긴다.

gate.check 는 안에서 kubectl dry-run(subprocess, 최대 15초)을 돌리므로 asyncio.to_thread 로 — 이벤트 루프(다른 카드 수신)를 막지 않는다.
LLM 자리 (rca/llm.py, 11/24): 규칙이 결정하고 LLM 은 보조만. ① cause.infer 가 동점 "원인 불명" 이고 후보 2개 이상이면 llm.pick_cause 로
           후보 안에서 하나 (고른 후보 confidence ≥ min_to_act 일 때만 cause 로, cause_reason "LLM 선택: …", incident.llm 기록)
           ② 게이트 뒤(_act·_await_approval) llm.explain 을 create_task 로 뒤에서 → incident.llm cause_reason·action_reason.
              (11/29) 원인은 정해졌는데 조치가 못 나가 사람에게 넘기는 escalated(_escalate_to_human: 미구현만 남음 · L2+ 단계 후보 없음 ·
              auto 후보 없음·남은 후보 없음)에도 explain — 사람이 볼 장애라 설명이 가장 필요한 자리. cause None 인 escalated·expired 는 안 부른다.
           ③ 닫힌 뒤 write_report: explain(incident.llm_task)이 아직이면 최대 REPORT_WAIT_EXPLAIN_S 기다린 뒤 llm.report → incident.report.
              server._finish(검증 카드로 닫힘)와 _escalated_close(escalated_close_s 타이머로 닫힘, cause 있을 때만)가 부른다.
           재진단으로 run 이 다시 돌면 incident.llm 은 리셋되고 아직 도는 explain 은 취소(새 실행 것으로 덮는다).
           (11/29 #45 리뷰) · LLM 이 고른 원인은 자동 실행하지 않는다 — 게이트가 auto 를 줘도 _act 로 가지 않고 그 후보에서 승인 대기
             (pending_approval reason "LLM 이 고른 원인 — 자동 실행하지 않음 …", gate_decisions 는 게이트 결과 auto 그대로). approve_action 으로 승인하면 실행.
             규칙만으로 정해진 원인은 그대로 auto 실행.
           · pick_cause 는 후보(cause·confidence)와 증거(source·ev_code)가 직전에 물었을 때와 같으면 다시 부르지 않고 앞 답을 쓴다
             (incident.llm_pick_cache, 로그 "LLM 선택 재사용", incident.llm.reused true). 실패·타임아웃은 캐시하지 않는다 — 다음 재진단에서 다시 묻는다.
           RCA_LLM_PROVIDER 가 none(기본)이거나 키가 없으면 전부 호출 자체가 없다 — 지금 동작과 같다. 실패해도 규칙 결과 그대로.
(11/30, #51 11/29 재테스트 후속)
  · "실제 실행" 판정은 executed_ok(action) / action_executed(inc) 한 곳 — (actions[0].get("executed") or {}).get("ok") is True.
    server 의 검증 처리·롤백·점수표·store_evaluation·run_scenario 가 전부 이것을 쓴다. 실제 실행이 아니면(dry-run 까지·가정값으로 안 돌림)
    검증 카드가 와도 닫지 않고 outcome 과 무관하게 **열린** escalated("dry-run 까지만 — …", escalate() 경유라 아래 닫기 타이머·닫기 전 확인을 탄다)로 두며
    점수표·store_evaluation 은 없다 (server.py 머리, PR #58 리뷰).
  · escalated 닫기 전 확인(_escalated_close → still_abnormal): 타이머가 끝나면 바로 닫지 않고 evidence.recent_signals 로 최근
    policy escalated_recheck_window_s 구간을 본다 — trace.get_evidence([now−window, now)) 에 ev_code 증거가 있거나 아래 Metric 쪽이 이상이면
    "닫기 보류 — 아직 이상" 으로 닫지 않고 close_s 뒤 다시 (incident.close_held_at — escalate() 의 타이머 기준에 마지막 카드와 함께 들어가
    재진단마다 바로 확인을 돌지 않는다). 둘 다 확인 불가면 지금처럼 닫는다. 열린 뒤 policy escalated_max_open_s 를 넘으면 확인 없이 닫는다.
    window 가 null 이면 확인 자체가 없다 (11/29 동작).
    (12/01, #61) Metric 쪽은 burn rate 가 아니라 **최근 값**: 1h 소진율은 지난 1시간 누적이라 회복 뒤에도 최대 1시간 높게 남아 12/01 auth·route 가
    최대 시간(3600초)까지 보류됐다. 이제 metric.get_series(policy escalated_recheck.metrics = p99_ms·error_rate, [now−window, now)) 의 지표별
    null 아닌 점들의 **중앙값**(점이 min_points 보다 적으면 그 지표는 확인 불가)을 metric.get_baseline(at=장애 opened_at) 의 평소 **p50** 과 비교 —
    중앙값 ≥ p50 × ratio 이고 차이 ≥ min_abs[지표] (둘 다, policy escalated_recheck) 면 이상. (#62 리뷰 — 마지막 한 점은 흔들리고, p95 는 평소에도
    5% 는 넘는 값이며 기준 기간 6시간에 앞 장애가 섞이면 p95 가 올라가 아직 이상한데 정상으로 봤다. 중앙값끼리면 앞 장애가 절반을 넘지 않는 한 p50 은 그대로.)
    get_series·get_baseline 중 하나라도 확인 불가(None)거나 그 지표 p50 이 null 이면 그 지표는 확인 불가 — Metric 쪽 전체가 확인 불가면 trace 만으로.
    로그 `닫기 전 확인 metric (…): p99_ms 최근 중앙값 90 (점 60개) / 평소 p50 80 (기준 ≥ 180) 정상 · error_rate …` 에 중앙값·점 개수·p50·기준이 보인다.
  · previous_incident_id 장애의 카드 증거 이어받기 기준이 "지금부터 evidence_reuse_s" 에서 "앞 장애의 마지막 카드부터 evidence_reuse_s" 로 (evidence.py).
    이어받은 증거는 incident.inherited_evidence(get_incident)와 로그에. 원인 이름은 복사하지 않는다 — 판정은 규칙이.
(12/01, #59 · #62)
  · 실제 적용은 환경변수 RCA_KUBE_CONTEXT 가 있어야 한다 (actuator 가 모든 kubectl 명령에 --context 를 붙인다). RCA_EXECUTE=1 인데 없으면 가정값처럼
    실행하지 않고 executed = {ok: None, reason: "RCA_KUBE_CONTEXT 없음 — 실제 실행 거부"} (dry-run 까지, start_verification 은 보낸다). 롤백도 server 가 거부.
  · 파드가 바뀌는 조치(카탈로그 rollout_wait: A1·A3·A6·A7·A11)는 execute 가 ok 면 actuator.rollout_status(policy rollout_timeout_s) 로 롤아웃 완료를
    기다린 뒤 start_verification 을 보낸다 — t0 = 완료 시각, action_started_at = 실행 직전 시각 (12/01 A3 실행 직후 검증을 시작해 새 파드 Ready 전에 +1).
    기다리지 않는 조치와 dry-run 은 t0 = action_started_at. actions[0] 에 started_at·rollout {ok, waited_s, output, command} (안 기다리면 rollout null).
    시간 안에 안 끝나거나 실패하면 escalated "롤아웃 미완료 — …" (검증 안 보냄, 자동 롤백 없음). 기다리는 동안 status executing — 같은 서비스 카드는
    붙기만 하고(server NO_RERUN), kubectl 은 to_thread 라 다른 장애 처리는 막히지 않는다.
  · (팀장 리뷰) 실제로 적용된 조치가 있는 열린 장애는 다시 돌지 않는다 (server._start_pipeline 이 action_executed 로 막는다). 적용 뒤 열린 escalated 가 되는
    경로는 셋 — 롤아웃 미완료(_act) · start_verification 확인 불가(_act) · 검증 응답 없음(_verification_timeout, 적용됐을 때만 열어 둠). 다시 돌면 A3 가
    한 번 더 자동 실행되고(한도 또 1.5배 — 롤아웃 대기 600초면 게이트 4 의 10분 창에서도 빠질 수 있다) inc.actions 가 바뀌어 처음 rollback_command 가 사라진다.
    "실행 실패"(executed.ok False)·dry-run 까지(executed None / ok None)는 적용된 것이 없으니 지금처럼 다시 돈다.
(12/02 #68)
  · run 이 다시 돌아 actions 를 새로 정할 때 앞 바퀴의 actions 는 incident.action_history 에 {**action, superseded_at} 으로 쌓는다 (rollback_command 포함) —
    get_incident.action_history. 재실행 방지(위)는 적용된 조치가 있을 때만이고, dry-run 뒤 다시 도는 경우 앞 기록이 사라지지 않게.
(12/02 #67) 증거: 자기 구간 EV-12 의 호출자가 1곳이면 evidence.check_single_caller 가 trace.get_evidence(service=<caller>) 와 RCA 가 다른 서비스로 받은 Trace 카드로
    그 caller 의 다른 구간이 정상인지 보고, 정상이면 EV-13(basis single_caller) 을 넣어 network_delay 가 0.8 에 닿는다 (incident.single_caller_check · derived_evidence).
    장애 서비스가 caller 인 하위 구간 EV-12 가 있으면 cause.py 가 network_delay 를 반증한다 (cause_rules refuting_ev12_segment).
"""
import asyncio
import os
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from rca import actuator, cause, clients, evidence, gate, llm, planner
from rca.cause import CauseResult
from rca.evidence import EvidenceSet
from rca.gate import GateDecision, State
from rca.incidents import Incident, iso
from rca.logline import say
from rca.planner import ActionCandidate, load_policy

FINAL = {"verifying", "escalated", "resolved", "rolled_back"}
WAIT_LEVEL = 1          # 이 단계 이하에서 원인 불명·단계 때문에 후보 없음이면 escalated 대신 diagnosing 유지 (L2 이상은 escalated)
DECISIONS = ("approve", "reject", "timeout")
NO_CANDIDATE_LEFT = "승인 거절/시간 초과 — 남은 후보 없음"
APPROVAL_MODES = ("recommend", "wait")
APPROVAL_MODE_ENV = "RCA_APPROVAL_MODE"
_bg: set[asyncio.Task] = set()      # 뒤에서 도는 llm.explain (GC 방지용 참조). 테스트는 gather(*pipeline._bg) 로 기다린다
REPORT_WAIT_EXPLAIN_S = 20.0        # 보고서 전에 뒤에서 도는 explain 을 기다리는 최대 초 — 넘으면 설명 없이 보고서
ROLLOUT_INCOMPLETE = "롤아웃 미완료"   # (12/01, #62) rollout status 가 시간 안에 안 끝나거나 실패했을 때 escalated note 머리


def approval_settings(pol: dict) -> tuple[str, float]:
    """(mode, wait_s). mode 는 환경변수 RCA_APPROVAL_MODE 가 있으면 그것, 없으면 policy.yaml approval.mode (기본 recommend).
    wait_s 는 approval.wait_s, 없으면 옛 키 approval_wait_s. 모르는 mode 는 ValueError (추측하지 않는다)."""
    ap = pol.get("approval") or {}
    mode = os.environ.get(APPROVAL_MODE_ENV) or ap.get("mode") or "recommend"
    if mode not in APPROVAL_MODES:
        raise ValueError(f"approval mode must be one of {APPROVAL_MODES}, got {mode!r} "
                         f"({APPROVAL_MODE_ENV} 또는 policy.yaml approval.mode)")
    wait_s = ap.get("wait_s", pol.get("approval_wait_s"))
    if wait_s is None:
        raise ValueError("policy.yaml approval.wait_s 가 없음")
    return mode, float(wait_s)


@dataclass
class _Ctx:
    """게이트 순회 중 멈춘 자리. 승인 대기(awaiting_approval) 동안 incident.approval_ctx 에 들고 있다가 decide 가 이어 돈다."""
    es: EvidenceSet
    result: CauseResult
    candidates: list[ActionCandidate]
    state: State
    snapshot: dict | None
    pol: dict
    now: datetime
    index: int = 0                                   # 승인을 기다리는 후보의 자리 (reject·timeout 이면 index+1 부터)
    chosen: tuple | None = None                      # (cand, GateDecision, target) — 승인을 기다리는 후보
    held_auto: bool = False                          # 기다리는 후보의 게이트 결과가 auto 인데 LLM 이 고른 원인이라 세운 경우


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
    return actuator.execute_enabled()


def executed_ok(action: dict | None) -> bool:
    """조치가 실제로 적용됐는가 — 이 판정은 여기 한 곳에만 (server 의 검증 처리·롤백·점수표·store_evaluation, run_scenario 가 쓴다).
    dry-run 까지만이면 actions[0].executed 가 None, 가정값 때문에 안 돌렸으면 {ok: None, reason}, 실패면 ok False — 전부 False.
    (actions[0].get("executed") or {}).get("ok") is True 일 때만 True."""
    return ((action or {}).get("executed") or {}).get("ok") is True


def action_executed(inc: Incident) -> bool:
    """incident 의 첫 조치(actions[0])가 실제로 적용됐는가 (executed_ok). 조치가 없으면 False."""
    return executed_ok(inc.actions[0] if inc.actions else None)


def assumed_values(state: State, target: dict) -> list[str]:
    """실행 전 확인: 가정값으로 채운 칸 이름 (state.assumed + target.assumed, 순서 유지·중복 제거). 비어 있어야 실제 실행."""
    out = []
    for name in list(state.assumed or []) + list(target.get("assumed") or []):
        if name not in out:
            out.append(name)
    return out


# ---- LLM 자리 (rca/llm.py). 키 없으면(provider none) 둘 다 아무것도 하지 않는다 — 규칙만일 때와 100% 같다 ----
async def _llm_pick(inc: Incident, result: CauseResult, es: EvidenceSet) -> CauseResult:
    """규칙이 동점으로 '원인 불명' 을 남기고 후보가 2개 이상일 때만 llm.pick_cause 로 후보 안에서 하나 고른다.
    고른 후보의 confidence 가 cause_rules min_to_act 이상이면 그것을 cause 로 (reason "LLM 선택: …"), 아니면 규칙 결과 그대로."""
    if not (result.cause is None and result.reason == "원인 불명" and len(result.candidates) >= 2 and llm.enabled()):
        return result
    rules = cause.load_rules()
    cands = [{"cause": c.cause, "confidence": c.confidence, "matched": list(c.supporting),
              "missing": [code for code in rules["causes"][c.cause]["supporting"] if code not in c.supporting]}
             for c in result.candidates]
    ev = [{"source": i.source, "ev_code": i.ev_code, "detail": i.detail} for i in es.items]
    # 후보·증거가 직전에 물었을 때와 같으면 다시 부르지 않는다 — 재진단(rediagnose_s)마다 최대 타임아웃만큼 파이프라인이 서는 것을 막는다
    key = (tuple((c.cause, c.confidence) for c in result.candidates), frozenset((i.source, i.ev_code) for i in es.items))
    cache = inc.llm_pick_cache
    reused = isinstance(cache, dict) and cache.get("key") == key
    if reused:
        picked = cache["picked"]
        say(f"{inc.incident_id} LLM 선택 재사용: {picked['cause']} (후보·증거가 직전과 같음 — 호출 없음)")
    else:
        picked = await llm.pick_cause(cands, ev, inc.service)
        if picked is None:                   # 실패·타임아웃·후보 밖 — 캐시하지 않는다 (다음 재진단에서 다시 묻는다)
            return result
        inc.llm_pick_cache = {"key": key, "picked": picked}
    chosen = next(c for c in result.candidates if c.cause == picked["cause"])
    min_to_act = rules["confidence"]["min_to_act"]
    if chosen.confidence < min_to_act:
        say(f"{inc.incident_id} LLM 선택 {chosen.cause} 는 신뢰도 {chosen.confidence} < min_to_act {min_to_act} — 쓰지 않음 "
            f"({picked['reason']})")
        return result
    inc.llm = {**llm.settings().view(), "picked": chosen.cause, "reason": picked["reason"]} | ({"reused": True} if reused else {})
    say(f"{inc.incident_id} LLM 선택: {chosen.cause} (confidence {chosen.confidence}, 후보 {[c.cause for c in result.candidates]}) "
        f"— {picked['reason']}")
    return replace(result, cause=chosen.cause, confidence=chosen.confidence, reason=f"LLM 선택: {picked['reason']}")


LLM_PICK_HOLD = "LLM 이 고른 원인 — 자동 실행하지 않음"


def _llm_picked(inc: Incident, result: CauseResult) -> bool:
    """이번 실행의 원인을 규칙이 아니라 llm.pick_cause 가 골랐는가 (_llm_pick 이 incident.llm.picked 에 남긴다)."""
    return bool(inc.llm and inc.llm.get("picked") and inc.llm["picked"] == result.cause)


def _explain_later(inc: Incident):
    """게이트 뒤(또는 사람에게 넘기는 escalated) llm.explain 을 뒤에서 돌린다 — 파이프라인 시간에 붙이지 않는다.
    결과만 inc.llm 에 (cause_reason·action_reason). 아직 도는 앞의 explain 이 있으면 취소하고 새 것으로 덮는다 (장애 모양이 바뀌었으니)."""
    if not llm.enabled():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _cancel_timer(inc, "llm_task")
    task = loop.create_task(_explain(inc))
    _bg.add(task)
    task.add_done_callback(_bg.discard)
    inc.llm_task = task                  # write_report 가 보고서 쓰기 전에 이 설명을 기다린다 (REPORT_WAIT_EXPLAIN_S)


async def _explain(inc: Incident):
    out = await llm.explain(inc.view())
    if out:
        inc.llm = {**llm.settings().view(), **(inc.llm or {}), **out}
        say(f"{inc.incident_id} LLM 설명 붙임 (cause_reason·action_reason) — get_incident.llm")


async def _wait_explain(inc: Incident):
    """llm.report 가 cause_reason·action_reason 을 입력에 담도록, 아직 도는 explain(inc.llm_task)을 최대 REPORT_WAIT_EXPLAIN_S 기다린다.
    타임아웃·실패는 무시하고 보고서로 넘어간다 (shield — explain 은 계속 돌아 나중에 inc.llm 에 붙는다)."""
    task = inc.llm_task
    if task is None or task.done():
        return
    try:
        await asyncio.wait_for(asyncio.shield(task), REPORT_WAIT_EXPLAIN_S)
    except TimeoutError:
        say(f"{inc.incident_id} LLM 설명이 {REPORT_WAIT_EXPLAIN_S:g}초 안에 안 끝남 — 보고서는 설명 없이")
    except asyncio.CancelledError:
        if not task.cancelled():        # 부른 쪽 자신이 취소된 것
            raise
    except Exception:                   # explain 은 안에서 다 잡지만, 혹시라도 보고서는 막지 않는다
        pass


async def write_report(inc: Incident):
    """닫힌 뒤 llm.report → inc.report (get_incident 의 report 로만 — store_evaluation payload 에는 넣지 않는다, Knowledge 봉투가 거절할 수 있음).
    키 없으면 아무것도 안 한다. 뒤에서 도는 explain 이 있으면 먼저 기다린다. server._finish 와 _escalated_close(cause 있을 때)가 부른다."""
    if not llm.enabled():
        return
    await _wait_explain(inc)
    rep = await llm.report(inc.view())
    if rep:
        inc.report = rep
        say(f"{inc.incident_id} LLM 보고서 붙임 ({len(rep)}자) — get_incident.report")


def escalate(inc: Incident, note: str, pol: dict | None = None, now: datetime | None = None) -> Incident:
    """escalated 로 두고(닫지는 않음) 마지막 카드(last_card_at)에서 policy.yaml escalated_close_s 가 지나는 시점에 닫는 타이머를 건다.
    마지막 카드가 이미 그만큼 전이면(재진단이 다시 escalated 로 끝남) 바로 닫힌다. server 의 파이프라인 실패 경로도 쓴다."""
    inc.status, inc.note = "escalated", note
    say(f"{inc.incident_id} escalated: {note}")
    close_s = (pol or load_policy()).get("escalated_close_s")
    if close_s is not None:
        # 기준은 마지막 카드. 닫기 전 확인에서 "아직 이상" 으로 보류한 적이 있으면 그 시각도 기준에 넣는다 (11/30) —
        # 원인 없는 escalated 는 rediagnose_s 마다 다시 escalate 되는데, 그때마다 바로 닫기 확인(도구 2개 호출)을 다시 돌지 않게
        base = max(t for t in (inc.last_card_at, inc.close_held_at) if t is not None)
        elapsed = ((now or datetime.now(timezone.utc)) - base).total_seconds()
        _start_escalate_timer(inc, float(close_s), float(close_s) - elapsed)
    return inc


def _escalate_to_human(inc: Incident, note: str, pol: dict, now: datetime) -> Incident:
    """원인은 정해졌는데 조치가 못 나가(미구현만 남음 · 단계 후보 없음 · auto 후보 없음 · 남은 후보 없음) 사람에게 넘기는 escalated.
    사람이 볼 장애라 원인·조치(왜 없는지) 설명을 뒤에서 붙인다 — 닫힐 때(_escalated_close) 보고서도. cause None 인 escalated 는 여기로 오지 않는다."""
    escalate(inc, note, pol, now)
    _explain_later(inc)
    return inc


def touch_escalated(inc: Incident, pol: dict | None = None) -> None:
    """escalated 장애에 카드가 붙었다(파이프라인은 다시 안 돎) — 닫기 타이머를 지금부터 escalated_close_s 로 다시 건다 (마지막 카드 기준)."""
    close_s = (pol or load_policy()).get("escalated_close_s")
    if inc.status == "escalated" and inc.is_open and close_s is not None:
        _start_escalate_timer(inc, float(close_s), float(close_s))


async def _verification_timeout(inc: Incident, timeout_s: float):
    """검증 카드가 timeout_s 안에 안 왔다. dry-run 까지만이면 지금처럼 escalated 로 닫는다.
    (12/01, 팀장 리뷰) 조치가 실제로 적용됐으면(action_executed) 닫지 않고 **열린** escalated — 클러스터가 바뀐 채라 같은 서비스의 다음 카드가 새 INC 를 열어
    조치를 또 실행하지 않게(server._start_pipeline 이 적용된 조치가 있는 열린 장애는 다시 돌리지 않는다). 닫기 타이머·닫기 전 확인은 escalate() 가 건다."""
    await asyncio.sleep(timeout_s)
    if inc.status == "verifying" and inc.is_open:
        inc.verification_timer = None
        if action_executed(inc):
            escalate(inc, f"검증 응답 없음 ({timeout_s:g}초) — 적용된 조치 {inc.actions[0]['action_id']} 확인 필요")
            return
        inc.close("escalated", "검증 응답 없음")
        say(f"{inc.incident_id} escalated: 검증 응답 없음 ({timeout_s}초)")


async def _escalated_close(inc: Incident, close_s: float, delay: float):
    """escalated 인 채로 delay 뒤(= 마지막 카드 + close_s)에 closed_at 만 채운다 (note 그대로). 그 사이 상태가 바뀌었으면 아무것도 안 함.
    (11/30) 닫기 전에 still_abnormal 로 최근 구간을 한 번 본다 — 아직 이상이면 닫지 않고 close_s 뒤 다시 (close_held_at).
    열린 뒤 policy escalated_max_open_s 를 넘었으면 확인 없이 닫는다 (끝없이 열려 있지 않게)."""
    await asyncio.sleep(max(0.0, delay))
    inc.escalate_timer = None
    if not (inc.status == "escalated" and inc.is_open):
        return
    now = datetime.now(timezone.utc)
    pol = load_policy()
    max_open = pol.get("escalated_max_open_s")
    open_s = (now - inc.opened_at).total_seconds()
    if max_open is not None and open_s >= float(max_open):
        extra = f" · 열린 뒤 {open_s:.0f}초 ≥ 최대 {float(max_open):g}초, 확인 없이 닫음"
    else:
        abnormal = await still_abnormal(inc, pol, now)
        if abnormal:
            inc.close_held_at = now
            say(f"{inc.incident_id} 닫기 보류 — 아직 이상: {abnormal} ({close_s:g}초 뒤 다시 확인)")
            _start_escalate_timer(inc, close_s, close_s)
            return
        extra = f" · 최근 {pol.get('escalated_recheck_window_s'):g}초 정상" if abnormal is not None else ""
    inc.close("escalated", inc.note)
    say(f"{inc.incident_id} escalated 닫음 (마지막 카드 뒤 {close_s:g}초 경과{extra}): {inc.note}")
    if inc.cause is not None:        # 사람에게 넘긴 장애(원인 있음)만 보고서 — 원인 없는 escalated 는 쓸 내용이 없다
        await write_report(inc)


def recheck_settings(pol: dict) -> tuple[list[str], float, dict, int]:
    """policy escalated_recheck → (metrics, ratio, min_abs, min_points). 없는 키는 ValueError (추측하지 않는다)."""
    rc = pol.get("escalated_recheck")
    if not isinstance(rc, dict):
        raise ValueError("policy.yaml escalated_recheck 가 없음 (metrics · ratio · min_abs · min_points)")
    metrics = list(rc.get("metrics") or evidence.RECHECK_METRICS)
    ratio, min_abs, min_points = rc.get("ratio"), rc.get("min_abs") or {}, rc.get("min_points")
    missing = [m for m in metrics if m not in min_abs]
    if ratio is None or missing or min_points is None:
        raise ValueError(f"policy.yaml escalated_recheck: ratio {ratio!r}, min_points {min_points!r}, min_abs 없는 지표 {missing}")
    return metrics, float(ratio), {m: float(min_abs[m]) for m in metrics}, int(min_points)


def metric_abnormal(recent: dict, baseline: dict, metrics: list[str], ratio: float, min_abs: dict, min_points: int) -> tuple[list[str], list[str]]:
    """(12/01, #61 · #62 리뷰) 지표마다 최근 구간 **중앙값**을 평소 **p50** 과 비교 — 이상 = 중앙값 ≥ p50 × ratio 이고 중앙값 − p50 ≥ min_abs
    (둘 다 → 기준 = max(p50×ratio, p50+min_abs)). recent[m] = {median, n} (evidence.recent_medians), baseline[m] = p50.
    → (이상인 지표의 이유 목록, 로그용 지표별 한 줄 목록). 점이 min_points 보다 적거나 p50 이 None 인 지표는 "확인 불가" 로 적고 이상으로 세지 않는다."""
    reasons, lines = [], []
    for m in metrics:
        r = recent.get(m) or {}
        v, n, base = r.get("median"), int(r.get("n") or 0), baseline.get(m)
        if v is None or n < min_points:
            lines.append(f"{m} 확인 불가 (최근 점 {n}개 < 최소 {min_points}개)")
            continue
        if base is None:
            lines.append(f"{m} 확인 불가 (평소 p50 없음, 최근 중앙값 {v:g} 점 {n}개)")
            continue
        threshold = max(base * ratio, base + min_abs[m])
        bad = v >= threshold
        lines.append(f"{m} 최근 중앙값 {v:g} (점 {n}개) / 평소 p50 {base:g} (기준 ≥ {threshold:g}) {'이상' if bad else '정상'}")
        if bad:
            reasons.append(f"{m} 최근 중앙값 {v:g} (점 {n}개) ≥ 평소 p50 {base:g} × {ratio:g} (+{min_abs[m]:g} 이상)")
    return reasons, lines


async def still_abnormal(inc: Incident, pol: dict, now: datetime) -> str | None:
    """escalated 닫기 직전 확인 (11/30, #51 2번 — route 지연이 이어지는 동안 카드가 안 와 INC-007 이 닫히고 008·009 가 원인 불명으로 열리던 문제).
    최근 policy escalated_recheck_window_s 구간을 본다 (evidence.recent_signals): trace.get_evidence([now−window, now)) 의 ev_code 증거와,
    (12/01 #61 · #62 리뷰) metric.get_series 의 지표별 최근 구간 중앙값(점 min_points 이상) vs metric.get_baseline(at=opened_at) 의 평소 p50
    (policy escalated_recheck — metric_abnormal). burn rate 는 안 본다 — 1h 는 누적이라 회복 뒤에도 최대 1시간 높게 남는다.
    돌려주는 값: 이상이면 그 이유 문자열 · 정상이면 "" · 둘 다 확인 불가(None)거나 window 가 null 이면 None (→ 지금처럼 닫는다).
    Metric 쪽은 get_series·get_baseline 둘 다 와야 본다 (baseline 없음 → 그 신호는 확인 불가)."""
    window_s = pol.get("escalated_recheck_window_s")
    if window_s is None:
        return None
    metrics, ratio, min_abs, min_points = recheck_settings(pol)
    sig = await evidence.recent_signals(inc, float(window_s), now, metrics)
    metric_known = sig["recent"] is not None and sig["baseline"] is not None
    if not metric_known and sig["trace_codes"] is None:
        say(f"{inc.incident_id} 닫기 전 확인 불가 (metric·trace 모두 응답 없음) — 지금처럼 닫는다")
        return None
    reasons = []
    if metric_known:
        bad, lines = metric_abnormal(sig["recent"], sig["baseline"], metrics, ratio, min_abs, min_points)
        say(f"{inc.incident_id} 닫기 전 확인 metric (최근 {window_s:g}초 중앙값, 점 {min_points}개 이상, 평소 p50 ×{ratio:g} 이고 +min_abs 이상이면 이상): "
            + " · ".join(lines))
        reasons += bad
    else:
        which = "get_series" if sig["recent"] is None else "get_baseline"
        say(f"{inc.incident_id} 닫기 전 확인 metric 확인 불가 (metric.{which} 응답 없음) — trace 만으로 판단")
    if sig["trace_codes"]:
        reasons.append(f"trace 최근 {window_s:g}초 증거 {', '.join(sig['trace_codes'])}")
    return "; ".join(reasons)


def _start_timer(inc: Incident, timeout_s: float):
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    inc.verification_timer = loop.create_task(_verification_timeout(inc, timeout_s))


def _start_escalate_timer(inc: Incident, close_s: float, delay: float):
    _cancel_timer(inc, "escalate_timer")
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:                # 이벤트 루프 밖(동기 테스트) — 타이머 없이 escalated 로만
        return
    inc.escalate_timer = loop.create_task(_escalated_close(inc, close_s, delay))


def _cancel_timer(inc: Incident, name: str):
    """incident 의 asyncio.Task 필드(escalate_timer·approval_timer·rediagnose_timer …)를 취소하고 비운다."""
    timer = getattr(inc, name)
    if timer is not None:
        timer.cancel()
        setattr(inc, name, None)


# ---- diagnosing 만료 (policy diagnosing_close_s): 열린 뒤 조치 단계로 못 가면 expired ----
async def _diagnosing_expire(inc: Incident, close_s: float, delay: float):
    """열린 뒤 close_s 가 지났는데 아직 diagnosing 이면 expired 로 닫는다. 파이프라인이 도는 중이면 끝나길 기다려 다시 본다.
    그 사이 조치 단계(planned·verifying …)나 escalated 로 갔으면 아무것도 안 함 (각자의 닫힘 규칙을 따른다)."""
    await asyncio.sleep(max(0.0, delay))
    while inc.pipeline_running:
        await asyncio.sleep(0.2)
    inc.diagnosing_timer = None
    if inc.status == "diagnosing" and inc.is_open:
        inc.close("expired", f"예측 뒤 추가 증거 없음 ({close_s:g}초)")
        say(f"{inc.incident_id} expired: {inc.note}")


def _start_diagnosing_timer(inc: Incident, pol: dict, now: datetime):
    """diagnosing 으로 끝난 바퀴에서 한 번만 건다 (이미 걸려 있으면 그대로 — 재진단이 만료를 미루지 않게). 기준은 opened_at."""
    close_s = pol.get("diagnosing_close_s")
    if close_s is None or inc.diagnosing_timer is not None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:                # 이벤트 루프 밖(동기 테스트) — 타이머 없이 diagnosing 으로만
        return
    delay = float(close_s) - (now - inc.opened_at).total_seconds()
    inc.diagnosing_timer = loop.create_task(_diagnosing_expire(inc, float(close_s), delay))


# ---- 승인 대기 타이머 (policy approval.wait_s) ----
async def _approval_timeout(inc: Incident, wait_s: float):
    await asyncio.sleep(wait_s)
    inc.approval_timer = None            # decide 가 이 태스크 자신을 cancel 하지 않게 먼저 비운다
    if not (inc.status == "awaiting_approval" and inc.pending_approval and inc.is_open):
        return
    inc.pipeline_running = True          # 이어 도는 동안 온 카드는 server 의 rerun 경로로 (겹쳐 돌지 않게)
    try:
        await decide(inc, "timeout")
    except Exception as e:               # server._run_decision 과 같게 — 타이머가 죽어도 장애는 escalated 로 남는다
        escalate(inc, f"파이프라인 실패 ({type(e).__name__}: {e})")
    finally:
        inc.pipeline_running = False


def _start_approval_timer(inc: Incident, wait_s: float):
    _cancel_timer(inc, "approval_timer")
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:                # 이벤트 루프 밖(동기 테스트) — 타이머 없이 awaiting_approval 로만
        return
    inc.approval_timer = loop.create_task(_approval_timeout(inc, wait_s))


async def run(inc: Incident, now: datetime | None = None) -> Incident:
    now = now or datetime.now(timezone.utc)
    pol = load_policy()
    _cancel_timer(inc, "escalate_timer")       # escalated 로 기다리던 중 새 카드로 다시 도는 경우 — 닫기 타이머 취소 (다시 escalated 면 다시 건다)
    _cancel_timer(inc, "approval_timer")
    _cancel_timer(inc, "rediagnose_timer")     # 예약된 재진단보다 먼저 돌게 됐으면(카드·단계 상승) 그 예약은 지운다 — 끝나면 server 가 다시 건다
    inc.last_run_at = now
    inc.pending_approval, inc.approval_ctx = None, None
    inc.status, inc.note = "diagnosing", None
    if inc.actions:                            # (12/02 #68) 앞 바퀴의 조치 기록은 버리지 않고 쌓는다 — rollback_command 가 get_incident 에 남아야 사람이 되돌릴 수 있다
        inc.action_history.extend({**a, "superseded_at": iso(now)} for a in inc.actions)
        say(f"{inc.incident_id} 앞 조치 {', '.join(a['action_id'] for a in inc.actions)} 를 action_history 에 보존 (누적 {len(inc.action_history)}개) — 다시 진단")
    inc.actions, inc.action_plan, inc.gate_decisions = [], [], []
    inc.llm = None
    _cancel_timer(inc, "llm_task")             # 앞 실행의 설명이 아직 도는 중이면 — 이번 실행 결과에 맞는 설명으로 다시 (덮는다)

    es = await evidence.collect(inc, now=now, reuse_s=pol.get("evidence_reuse_s"), recent_s=pol.get("single_caller_recent_s"))
    result = await _llm_pick(inc, cause.infer(es, inc), es)
    inc.cause, inc.confidence, inc.cause_reason = result.cause, result.confidence, result.reason
    inc.refuted_causes, inc.silent_agents = result.rejected, es.silent_agents
    inc.symptom, inc.evidence_refs = es.query, _evidence_refs(es)
    say(f"{inc.incident_id} 진단: cause={result.cause} confidence={result.confidence} "
        f"reason={result.reason} silent={es.silent_agents} uncoded={len(es.uncoded)}")
    if result.cause is None:
        if inc.level <= WAIT_LEVEL:          # L1(예측 한 장)에서 원인이 안 나오면 사람에게 넘기지 않고 다음 카드·재진단을 기다린다
            inc.status, inc.note = "diagnosing", "원인 불명 — 추가 증거 대기"
            say(f"{inc.incident_id} diagnosing 유지: {inc.note} ({result.reason})")
            _start_diagnosing_timer(inc, pol, now)
            return inc
        return escalate(inc, f"원인 없음 ({result.reason})", pol, now)

    plan = planner.plan(result.cause, inc.level)
    inc.action_plan = [c.view() for c in plan.candidates] + [{**e, "excluded": True} for e in plan.excluded]
    if not plan.candidates:
        if not plan.excluded:                # 카탈로그 main_actions 가 빈 원인(network_delay) — 낼 조치가 정의돼 있지 않다. 단계가 올라도 같으니 L1 이라도 바로 사람에게
            return _escalate_to_human(inc, f"원인 {result.cause} — 자동 조치 없음(정의된 조치 없음), 사람 확인 필요", pol, now)
        unimplemented = plan.excluded_ids(planner.EXCLUDED_UNIMPLEMENTED)
        if plan.excluded and len(unimplemented) == len(plan.excluded):   # 전부 구현이 없어 제외 — 단계가 올라도 조치가 없으니 L1 이라도 기다리지 않고 사람에게
            return _escalate_to_human(inc, f"원인 {result.cause} — 자동 조치 없음(미구현 {', '.join(unimplemented)}), 사람 확인 필요", pol, now)
        if inc.level <= WAIT_LEVEL:          # L1 예측 카드인데 이 단계에서 낼 조치가 없음 (카탈로그 levels) — L2 카드를 기다린다
            inc.status, inc.note = "diagnosing", f"조치 가능 단계 대기 — 단계 {inc.level}에서 낼 수 있는 조치 없음 (원인 {result.cause})"
            say(f"{inc.incident_id} diagnosing 유지: {inc.note}")
            _start_diagnosing_timer(inc, pol, now)
            return inc
        return _escalate_to_human(inc, f"단계 {inc.level}에서 낼 수 있는 조치 후보 없음", pol, now)
    inc.status = "planned"

    # Deployment 현재 값(replicas·CPU limit·메모리 한도)은 한 바퀴에 kubectl 한 번 — subprocess 라 스레드에서
    snapshot = await asyncio.to_thread(actuator.deployment_snapshot, inc.service)
    state = build_state(es, pol, snapshot)
    ctx = _Ctx(es, result, plan.candidates, state, snapshot, pol, now)
    return await _gate_from(inc, ctx, 0, now)


async def _gate_from(inc: Incident, ctx: _Ctx, start: int, now: datetime) -> Incident:
    """ctx.candidates[start:] 를 순서대로 게이트에. 첫 auto → 실행. require_approval 은 모드에 따라 —
    wait: 첫 것에서 승인 대기 / recommend: 추천으로 기록만 하고 계속, auto 가 하나도 없으면 첫 추천 후보로 승인 대기. 둘 다 없으면 escalated.
    원인을 LLM 이 골랐으면(_llm_picked) auto 후보도 실행하지 않고 그 후보에서 승인 대기 — 규칙이 결정하고 LLM 은 보조라서."""
    mode, _ = approval_settings(ctx.pol)
    llm_picked = _llm_picked(inc, ctx.result)
    recommended: tuple | None = None                    # recommend 모드에서 처음 만난 require_approval (i, cand, d, target)
    for i in range(start, len(ctx.candidates)):
        cand = ctx.candidates[i]
        target = _target(inc, cand, ctx.state, ctx.pol, ctx.snapshot)
        # kubectl dry-run 은 subprocess 라 스레드에서 — 그동안 서버는 다른 카드를 받는다
        d = await asyncio.to_thread(gate.check, inc, ctx.result, cand, ctx.state, now=now, target=target, policy=ctx.pol)
        inc.gate_decisions.append(d.view())
        say(f"{inc.incident_id} gate {cand.action_id}: {d.result} @{d.gate} {d.gate_name} — {d.reason}")
        if d.result == "auto":
            if llm_picked:
                return _await_approval(inc, ctx, i, cand, d, target, now, held_auto=True)
            return await _act(inc, ctx, cand, d, target, now)
        if d.result == "require_approval":
            if mode == "wait":
                return _await_approval(inc, ctx, i, cand, d, target, now)
            if recommended is None:
                recommended = (i, cand, d, target)
                _recommend(inc, cand, d, now)
    if recommended is not None:                          # recommend 모드인데 auto 후보가 하나도 없음 → 지금처럼 대기
        return _await_approval(inc, ctx, *recommended, now)
    summary = "; ".join(f"{d['action_id']} {d['result']}@{d['gate_name']}" for d in inc.gate_decisions)
    note = f"auto 후보 없음 ({summary})" if start == 0 else f"{NO_CANDIDATE_LEFT} ({summary})"
    if start > 0 and inc.note:                               # 승인 뒤 dry-run 실패로 넘어온 경우 그 이유를 남긴다
        note += f" · {inc.note}"
    return _escalate_to_human(inc, note, ctx.pol, now)


def _pending(kind: str, cand: ActionCandidate, d: GateDecision, now: datetime, reason: str | None = None) -> dict:
    return {"kind": kind, "action_id": cand.action_id, "gate": d.gate, "reason": reason or d.reason, "requested_at": iso(now),
            "cards_since": 0, "last_card_at": None}            # 뒤의 둘은 server 가 카드가 붙을 때마다 올린다


def _recommend(inc: Incident, cand: ActionCandidate, d: GateDecision, now: datetime):
    """recommend 모드: require_approval 후보를 추천으로만 남기고(대기·타이머 없음) 다음 후보를 계속 본다."""
    inc.pending_approval = _pending("recommendation", cand, d, now)
    say(f"{inc.incident_id} 추천만 기록: {cand.action_id} @{d.gate} {d.gate_name} — {d.reason} (승인 대기 없음, 다음 후보)")


def _await_approval(inc: Incident, ctx: _Ctx, index: int, cand: ActionCandidate, d: GateDecision, target: dict,
                    now: datetime, held_auto: bool = False) -> Incident:
    """require_approval 후보에서 멈춘다: awaiting_approval + pending_approval(kind waiting) + approval.wait_s 타이머 + approvals.jsonl 한 줄.
    held_auto: 게이트는 auto 인데 원인을 LLM 이 골라 세운 경우 — reason 앞에 LLM_PICK_HOLD 를 붙인다 (게이트 판정 기록은 auto 그대로)."""
    _, wait_s = approval_settings(ctx.pol)
    ctx.index, ctx.chosen, ctx.held_auto = index, (cand, d, target), held_auto
    reason = f"{LLM_PICK_HOLD} (게이트 판정 auto: {d.reason})" if held_auto else d.reason
    inc.approval_ctx = ctx
    inc.status, inc.note = "awaiting_approval", None
    inc.pending_approval = _pending("waiting", cand, d, now, reason) | {"expires_at": iso(now + timedelta(seconds=wait_s))}
    gate.record_approval(inc.incident_id, cand.action_id, "requested", gate=d.gate, reason=reason,
                         expires_at=inc.pending_approval["expires_at"], now=now)
    say(f"{inc.incident_id} awaiting_approval: {cand.action_id} @{d.gate} {d.gate_name} — {reason} "
        f"({wait_s:g}초 안에 approve_action, 넘기면 다음 후보)")
    _start_approval_timer(inc, wait_s)
    _explain_later(inc)                  # 사람이 승인을 보는 자리 — 원인·조치 설명을 뒤에서 붙인다
    return inc


async def decide(inc: Incident, decision: str, approver: str | None = None, note: str | None = None,
                 now: datetime | None = None) -> Incident:
    """승인 대기의 답. approve → 그 후보 실행 경로(_act). reject·timeout → 다음 후보부터 다시 게이트 순회.
    대기 중이 아니면(pending_approval 없음) 아무것도 안 한다. server.approve_action 과 승인 타이머가 부른다."""
    if decision not in DECISIONS:
        raise ValueError(f"decision must be one of {DECISIONS}, got {decision!r}")
    ctx, pending = inc.approval_ctx, inc.pending_approval
    if ctx is None or ctx.chosen is None or pending is None:
        say(f"{inc.incident_id} {decision}: 승인 대기 중이 아님 (status {inc.status}) — 무시")
        return inc
    now = now or datetime.now(timezone.utc)
    _cancel_timer(inc, "approval_timer")
    inc.pending_approval, inc.approval_ctx = None, None
    cand, d, target = ctx.chosen
    gate.record_approval(inc.incident_id, cand.action_id, decision, approver=approver, note=note, now=now)
    if decision == "approve":
        waited_on = "auto" if ctx.held_auto else "require_approval"      # LLM 이 고른 원인이라 세운 auto 후보도 승인 기록을 남긴다
        entry = next((e for e in reversed(inc.gate_decisions)
                      if e["action_id"] == cand.action_id and e["result"] == waited_on), None)
        if entry is not None:                                 # get_incident 의 해당 판정에 누가·언제 승인했는지
            entry["approved_by"], entry["approved_at"] = approver, iso(now)
        # 승인 대기 동안 클러스터가 바뀌었을 수 있다 — Deployment snapshot 과 그 후보의 dry-run 을 다시 돌려 ok True 일 때만 실행
        ctx.snapshot = await asyncio.to_thread(actuator.deployment_snapshot, inc.service)
        ctx.state = build_state(ctx.es, ctx.pol, ctx.snapshot)
        target = _target(inc, cand, ctx.state, ctx.pol, ctx.snapshot)
        dry = await asyncio.to_thread(actuator.dry_run, cand, target)
        rechecked_at = iso(datetime.now(timezone.utc))
        if entry is not None:
            entry["rechecked_at"], entry["recheck_dry_run"] = rechecked_at, dry
        # 기준은 모드에 따라: RCA_EXECUTE=1(실제 적용)이면 ok True 만, dry-run 모드면 대기 때 게이트 3 과 같게 None 은 경고 통과(False 만 다음 후보)
        #   — 클러스터 없는 mock 통합에서도 --approve 로 A11 경로를 볼 수 있어야 하므로
        failed = dry.get("ok") is not True if execute_enabled() else dry.get("ok") is False
        if not failed and dry.get("ok") is None:
            say(f"{inc.incident_id} {cand.action_id} 승인 뒤 dry-run 확인 못 함 — dry-run 모드라 경고로 통과 ({dry.get('reason')})")
        if failed:
            why = dry.get("reason") or dry.get("output") or "결과 없음"
            inc.note = f"승인 뒤 dry-run 실패 ({cand.action_id}: {why}) — 다음 후보"
            say(f"{inc.incident_id} {cand.action_id} 승인 (approver={approver}) 했지만 {inc.note}")
            inc.status = "planned"
            return await _gate_from(inc, ctx, ctx.index + 1, now)
        d = GateDecision(d.action_id, d.result, d.gate, d.gate_name, d.reason, d.checks, dry)   # 새 dry-run 으로 실행
        say(f"{inc.incident_id} {cand.action_id} 승인 (approver={approver}) · 승인 뒤 dry-run ok → 실행 경로")
        return await _act(inc, ctx, cand, d, target, now)
    why = f"승인 거절 (approver={approver})" if decision == "reject" else f"승인 시간 초과 ({approval_settings(ctx.pol)[1]:g}초)"
    say(f"{inc.incident_id} {cand.action_id} {why} — 다음 후보부터 다시 게이트")
    inc.status = "planned"
    return await _gate_from(inc, ctx, ctx.index + 1, now)


async def _act(inc: Incident, ctx: _Ctx, cand: ActionCandidate, d: GateDecision, target: dict, now: datetime) -> Incident:
    """고른 후보 하나의 실행 경로: executing → (RCA_EXECUTE=1 + RCA_KUBE_CONTEXT + 가정값 없음 + dry-run ok True 면 execute)
    → (카탈로그 rollout_wait 면 rollout status 로 롤아웃 완료 대기 — 끝난 시각이 t0) → start_verification(t0, action_started_at) → verifying."""
    es, state, pol = ctx.es, ctx.state, ctx.pol
    inc.status = "executing"
    t0 = started_at = iso(now)           # 기다리지 않는 조치·dry-run 은 둘이 같다. 롤아웃을 기다리면 아래에서 둘 다 실제 시각으로 바뀐다
    gate.record_attempt(inc.service, cand.action_id, now)
    parameters = _parameters(cand, target)
    action = {**cand.view(), "t0": t0, "started_at": started_at, "gate": d.result, "dry_run": d.dry_run, "state": state.source,
              "target": target, "parameters": parameters, "executed": None, "rollout": None,
              "rollback_command": actuator.rollback_command(cand, target), "rolled_back": None, "verification": None}
    inc.actions = [action]
    _explain_later(inc)                  # 게이트 뒤 — 설명은 뒤에서, 실행·검증은 기다리지 않는다

    # 실제 적용 — RCA_EXECUTE=1 + RCA_KUBE_CONTEXT(클러스터 고정, #59) + 게이트 auto(또는 승인) + 가정값 없음 + dry-run 이 진짜로 통과(ok True)했을 때만
    if execute_enabled():
        if actuator.kube_context() is None:
            action["executed"] = {"ok": None, "reason": actuator.NO_CONTEXT_REASON}
            say(f"{inc.incident_id} execute {cand.action_id} 건너뜀 — {actuator.NO_CONTEXT_REASON} (dry-run 까지)")
        elif assumed := assumed_values(state, target):
            reason = f"가정값 있음 — 실행 안 함: {', '.join(assumed)}"
            action["executed"] = {"ok": None, "reason": reason}
            say(f"{inc.incident_id} execute {cand.action_id} 건너뜀 — {reason}")
        elif d.dry_run and d.dry_run.get("ok") is True:
            before = datetime.now(timezone.utc)                                    # 실행 직전 — 롤아웃을 기다리는 조치의 action_started_at
            ex = await asyncio.to_thread(actuator.execute, cand, target)
            action["executed"] = execution_view(ex, datetime.now(timezone.utc))
            say(f"{inc.incident_id} execute {cand.action_id}: ok={ex['ok']} {ex['command']} → {action['executed']['output']}")
            if ex["ok"] is not True:
                return escalate(inc, f"실행 실패: {ex.get('reason') or action['executed']['output']}", pol, now)
            if cand.rollout_wait:                                                  # (12/01, #62) 파드가 바뀌는 조치 — 새 파드가 Ready 된 뒤 검증
                ok = await _wait_rollout(inc, cand, action, pol)
                if not ok:
                    return escalate(inc, f"{ROLLOUT_INCOMPLETE} — {action['rollout']['reason']} (검증 안 함, 자동 롤백 없음, 사람 확인 필요)", pol, now)
                t0, started_at = iso(datetime.now(timezone.utc)), iso(before)      # t0 = 완료 시각, action_started_at = 실행 직전
                action["t0"], action["started_at"] = t0, started_at
        else:
            why = (d.dry_run or {}).get("reason", "dry-run 결과 없음")
            say(f"{inc.incident_id} execute {cand.action_id} 건너뜀 — dry-run 확인 못 함 ({why})")
    say(f"{inc.incident_id} start_verification 보냄 action={cand.action_id} t0={t0} action_started_at={started_at}")
    res = await clients.acall("metric", "start_verification", incident_id=inc.incident_id, service=inc.service,
                              action_id=cand.action_id, target=f"deployment/{inc.service}", parameters=parameters,
                              t0=t0, action_started_at=started_at, affected_services=_affected_services(inc, es), level=inc.level)
    action["verification"] = res
    if isinstance(res, dict) and res.get("accepted"):
        inc.status = "verifying"
        timeout_s = pol["verification_timeout_s"]
        _start_timer(inc, timeout_s)
        say(f"{inc.incident_id} verifying: {cand.action_id} t0={t0} max_wait_s={res.get('max_wait_s')} "
            f"(검증 카드 {timeout_s}초 대기)")
    else:
        escalate(inc, f"metric.start_verification 확인 불가 ({cand.action_id} dry-run 뒤)", pol, now)
    return inc


async def _wait_rollout(inc: Incident, cand: ActionCandidate, action: dict, pol: dict) -> bool:
    """(12/01, #62) actuator.rollout_status 를 to_thread 로 (최대 policy rollout_timeout_s) — 그동안 status executing, 다른 장애는 돈다.
    actions[0].rollout = {ok, waited_s, output(마지막 줄), command, reason}. ok True 면 True, 아니면(시간 초과·실패·확인 불가) False."""
    timeout_s = float(pol["rollout_timeout_s"])
    say(f"{inc.incident_id} rollout status 대기 {cand.action_id} deployment/{inc.service} (최대 {timeout_s:g}초) — 끝난 뒤 검증 시작")
    ro = await asyncio.to_thread(actuator.rollout_status, inc.service, timeout_s)
    reason = ro.get("reason") or actuator.short_reason(ro.get("output") or "") or "결과 없음"
    action["rollout"] = {"ok": ro.get("ok"), "waited_s": ro.get("waited_s"), "output": actuator.short_reason(ro.get("output") or ""),
                         "command": ro.get("command"), "reason": None if ro.get("ok") is True else reason}
    if ro.get("ok") is True:
        say(f"{inc.incident_id} rollout 완료 {cand.action_id} ({ro.get('waited_s')}초): {action['rollout']['output']}")
        return True
    how = "시간 초과" if actuator.ROLLOUT_TIMEOUT_HINT in (ro.get("output") or "") else ("확인 불가" if ro.get("ok") is None else "실패")
    action["rollout"]["reason"] = f"{how} ({ro.get('waited_s')}초, 최대 {timeout_s:g}초): {reason}"
    say(f"{inc.incident_id} rollout {how} {cand.action_id}: {action['rollout']['reason']}")
    return False
