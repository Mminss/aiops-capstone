"""장애 묶기, incident_id 발급, 상태, msg_id 중복 제거. 상태는 메모리에만 — 단 INC 번호의 마지막 값만 data/incident_seq.json 에 (11/30).

(11/30, #51) RCA 를 다시 띄우면 INC 번호가 001 부터 다시 시작해 그날 앞서 뽑은 결과 파일(data/INC-….json)이 덮어써졌다.
IncidentStore.new_id 는 번호를 뽑을 때마다 {day, seq} 를 seq_path(기본 DATA_DIR/incident_seq.json)에 쓰고, 처음 뽑을 때 그 파일을 읽어 이어 간다.
파일이 없거나 깨졌으면(JSON 아님·키 없음·형식 다름) 지금처럼 001 부터. 쓰기 실패는 로그만 (서버는 산다). 테스트는 conftest 가 DATA_DIR 을 tmp_path 로.
(12/02) #68 action_history — pipeline.run 이 다시 돌 때 앞 actions 를 버리지 않고 쌓는다 (rollback_command 포함, get_incident 에 보임).
       #67 derived_evidence · single_caller_check · store(IncidentStore 역참조) · IncidentStore.trace_ev12_received — evidence.check_single_caller 가 다른 서비스로 온 Trace 카드를 보기 위해."""
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from common.envelope import Envelope
from rca.logline import say

KEEP_SECONDS = 600     # Level 0 카드를 보조 증거로 들고 있는 시간 (SPEC 2절 note)
DATA_DIR = Path(__file__).resolve().parents[1] / "data"      # planner.DATA_DIR 와 같은 곳. 테스트(conftest)가 tmp_path 로 바꿔 끼운다
SEQ_FILE = "incident_seq.json"                               # {"day": "YYYYMMDD", "seq": N} — 마지막으로 발급한 INC 번호
_DAY = re.compile(r"^\d{8}$")


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


@dataclass
class Incident:
    incident_id: str
    service: str
    level: int
    opened_at: datetime
    status: str = "received"
    max_level: int = 0                                           # 열린 뒤 가장 높았던 단계 (보상 proactive 판정, SPEC 9절)
    opened_by: str | None = None                                 # 장애를 연 카드의 type (prediction · detection · evidence)
    cause: str | None = None
    confidence: float | None = None
    actions: list = field(default_factory=list)
    action_history: list = field(default_factory=list)          # (12/02 #68) 파이프라인이 다시 돌아 actions 가 새로 정해질 때 버리지 않고 여기 쌓는다 (rollback_command 포함, superseded_at 추가)
    refuted_causes: list[dict] = field(default_factory=list)   # [{cause, reason}] — cause.infer의 rejected
    silent_agents: list[str] = field(default_factory=list)      # 진단 때 응답 없던 에이전트
    cause_reason: str | None = None                              # cause가 None일 때 "원인 불명" | "신뢰도 부족"
    action_plan: list = field(default_factory=list)              # planner 결과: 후보(점수) + 제외(이유)
    gate_decisions: list = field(default_factory=list)           # 후보마다 gate.check 결과
    pending_approval: dict | None = None                         # awaiting_approval 일 때 {action_id, gate, reason, requested_at, expires_at}
    note: str | None = None                                      # escalated 등일 때 이유 한 줄
    symptom: str | None = None                                   # 진단 때 knowledge.search_cases 에 보낸 query 문장
    evidence_refs: list[dict] = field(default_factory=list)      # 진단에 쓴 증거 [{source, evidence_id, usage, template_id?}]
    outcome: int | None = None                                   # 검증 카드 context.outcome (+1 성공 · 0 실패 · -1 악화)
    evaluation: dict | None = None                               # knowledge.store_evaluation 응답. None = 아직 안 보냄·확인 불가
    llm: dict | None = None                                      # LLM 기록 {provider, model, picked?, reason?, reused?, cause_reason?, action_reason?}. 키 없으면 None
    report: str | None = None                                    # 닫힌 뒤 llm.report 가 쓴 markdown 보고서. 키 없으면 None
    pipeline_running: bool = False                              # 파이프라인 실행 중이면 또 돌리지 않는다
    rerun: bool = False                                          # 실행 중에 단계가 오르면 끝난 뒤 한 번 더
    previous_incident_id: str | None = None                      # 같은 서비스의 직전 장애가 relink_s 안에 닫힌 뒤 열렸으면 그 id (쪼개진 장애 이어 보기)
    last_card_at: datetime | None = None                         # 마지막 카드가 붙은 시각 (escalated 닫기 타이머의 기준). 처음은 opened_at
    card_received: dict[str, datetime] = field(default_factory=dict, repr=False)   # msg_id → 카드를 받은 시각 (evidence.collect 가 앞 장애 카드의 나이를 본다)
    evidence_cache: dict = field(default_factory=dict, repr=False)   # (agent, tool) → {at, response}: 도구별 마지막 성공 응답. 이번 호출이 실패하면 evidence_reuse_s 안이면 재사용. view() 에는 안 넣는다
    previous: object = field(default=None, repr=False)           # previous_incident_id 의 Incident 객체 (attach_or_open 이 건다) — 앞 장애의 카드 증거를 이어받기 위해
    store: object = field(default=None, repr=False)              # (12/02 #67) 이 장애를 연 IncidentStore (attach_or_open 이 건다) — 다른 서비스로 온 Trace 카드를 보기 위해 (trace_ev12_received). view 엔 없음
    inherited_evidence: list[dict] = field(default_factory=list)  # (11/30) 앞 장애 카드에서 이어받은 증거 [{source, evidence_id, ev_code, msg_id, from_incident}] — evidence.collect 가 채운다
    derived_evidence: list[dict] = field(default_factory=list)    # (12/02 #67) RCA 가 EV-12 를 모아 만든 증거(EV-13) [{evidence_id, ev_code, basis, detail, data}] — fan_in(호출자 2곳 이상) · single_caller(호출자 1곳, 다른 구간 정상)
    single_caller_check: dict | None = None                       # (12/02 #67) 자기 구간 호출자가 1곳일 때의 확인 결과 {caller, result: isolated|caller_slow|unavailable|skipped, reason, trace_query, received_cards, other_segments,
                                                                  #   recent_s, stale_segments (12/03 #79 — 최근이 아니라 제외·재확인한 다른 구간 [{caller, callee, from, window_to, recheck}])}. 안 했으면 None
    close_held_at: datetime | None = field(default=None, repr=False)   # (11/30) escalated 닫기 확인에서 "아직 이상" 으로 보류한 마지막 시각 — 닫기 타이머 기준에 들어간다
    last_run_at: datetime | None = None                          # 마지막 pipeline.run 시작 시각 — 카드가 붙을 때 재진단할지 보는 기준
    closed_at: datetime | None = None
    cards: list[Envelope] = field(default_factory=list)
    verifications: list[Envelope] = field(default_factory=list)
    verification_timer: object = field(default=None, repr=False)  # 검증 카드 대기 asyncio.Task (pipeline 이 만들고 close 가 취소)
    escalate_timer: object = field(default=None, repr=False)      # 파이프라인 escalated 뒤 닫기 asyncio.Task (policy escalated_close_s, 마지막 카드 기준)
    approval_timer: object = field(default=None, repr=False)      # 승인 대기 asyncio.Task (policy approval_wait_s) — 넘기면 다음 후보로
    rediagnose_timer: object = field(default=None, repr=False)    # 원인 불명으로 열려 있을 때 다시 진단하는 asyncio.Task (policy rediagnose_s, server 가 만든다)
    diagnosing_timer: object = field(default=None, repr=False)    # diagnosing 으로 열린 뒤 조치 단계로 못 가면 expired 로 닫는 asyncio.Task (policy diagnosing_close_s)
    approval_ctx: object = field(default=None, repr=False)        # 승인 대기 중 멈춘 파이프라인 자리 (pipeline._Ctx). decide 가 이어 돈다
    llm_task: object = field(default=None, repr=False)            # 뒤에서 도는 llm.explain asyncio.Task — server._finish 가 보고서 전에 기다린다 (view 엔 없음)
    llm_pick_cache: object = field(default=None, repr=False)      # 직전 llm.pick_cause 답 {key, picked} — 후보·증거가 같으면 재진단에서 다시 부르지 않는다 (view 엔 없음)

    def __post_init__(self):
        self.max_level = max(self.max_level, self.level)
        if self.last_card_at is None:
            self.last_card_at = self.opened_at

    def set_level(self, level: int):
        """단계를 바꾸고 max_level 을 같이 올린다 (카드가 붙을 때마다)."""
        self.level = level
        self.max_level = max(self.max_level, level)

    @property
    def is_open(self) -> bool:
        return self.closed_at is None

    def close(self, status: str, note: str | None, now: datetime | None = None):
        """상태를 정하고 closed_at 을 채운다. 닫힌 장애에는 같은 서비스의 다음 카드가 붙지 않는다 (open_for 가 건너뜀).
        이미 닫힌 장애를 다시 부르면(revised 검증 카드) closed_at 이 지금으로 바뀐다."""
        self.status, self.note = status, note
        self.closed_at = now or datetime.now(timezone.utc)
        for name in ("verification_timer", "escalate_timer", "approval_timer", "rediagnose_timer", "diagnosing_timer"):
            timer = getattr(self, name)
            if timer is not None:
                timer.cancel()
                setattr(self, name, None)

    def view(self) -> dict:
        return {
            "found": True,
            "incident_id": self.incident_id,
            "previous_incident_id": self.previous_incident_id,
            "service": self.service,
            "status": self.status,
            "level": self.level,
            "max_level": self.max_level,
            "opened_by": self.opened_by,
            "cause": self.cause,
            "confidence": self.confidence,
            "cause_reason": self.cause_reason,
            "refuted_causes": self.refuted_causes,
            "silent_agents": self.silent_agents,
            "actions": self.actions,
            "action_history": self.action_history,
            "action_plan": self.action_plan,
            "gate_decisions": self.gate_decisions,
            "pending_approval": self.pending_approval,
            "note": self.note,
            "symptom": self.symptom,
            "inherited_evidence": self.inherited_evidence,
            "derived_evidence": self.derived_evidence,
            "single_caller_check": self.single_caller_check,
            "outcome": self.outcome,
            "evaluation": self.evaluation,
            "llm": self.llm,
            "report": self.report,
            "opened_at": iso(self.opened_at),
            "closed_at": iso(self.closed_at) if self.closed_at else None,
        }


class IncidentStore:
    def __init__(self, seq_path: Path | None = None):
        self.incidents: dict[str, Incident] = {}
        self.seen_msg: dict[str, dict] = {}            # msg_id → 처음 돌려준 응답
        self.kept: dict[str, list[tuple[datetime, Envelope]]] = {}   # 서비스별 Level 0 카드
        self._seq_path = seq_path                       # None 이면 처음 쓸 때 DATA_DIR/SEQ_FILE (모듈 DATA_DIR 을 그때 읽는다 — 테스트가 바꿔 끼움)
        self._day = ""
        self._seq = 0
        self._loaded = False

    @property
    def seq_path(self) -> Path:
        return self._seq_path if self._seq_path is not None else DATA_DIR / SEQ_FILE

    def _load_seq(self):
        """처음 번호를 뽑을 때 한 번: 파일의 {day, seq} 를 읽어 이어 간다. 없거나 깨졌으면 001 부터 (로그 한 줄)."""
        self._loaded = True
        path = self.seq_path
        if not path.exists():
            return
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            day, seq = saved["day"], saved["seq"]
            if not (isinstance(day, str) and _DAY.fullmatch(day) and isinstance(seq, int) and not isinstance(seq, bool) and seq >= 0):
                raise ValueError(f"형식 다름: {saved!r}")
        except (OSError, ValueError, KeyError, TypeError) as e:
            say(f"{path.name} 읽기 실패 ({type(e).__name__}: {e}) — INC 번호는 001 부터")
            return
        self._day, self._seq = day, seq
        say(f"INC 번호 이어 감: {path.name} 마지막 INC-{day}-{seq:03d}")

    def _save_seq(self):
        try:
            self.seq_path.parent.mkdir(parents=True, exist_ok=True)
            self.seq_path.write_text(json.dumps({"day": self._day, "seq": self._seq}), encoding="utf-8")
        except OSError as e:                            # 번호 파일 때문에 서버가 죽지 않는다 — 다음 재시작에선 이어 가지 못할 뿐
            say(f"{self.seq_path.name} 쓰기 실패 ({type(e).__name__}: {e})")

    def new_id(self, now: datetime) -> str:
        """INC-YYYYMMDD-NNN. UTC 날짜가 바뀌면 001부터. 마지막 번호는 seq_path 에 남겨 재시작 뒤에도 이어 간다."""
        if not self._loaded:
            self._load_seq()
        day = now.astimezone(timezone.utc).strftime("%Y%m%d")
        if day != self._day:
            self._day, self._seq = day, 0
        self._seq += 1
        self._save_seq()
        return f"INC-{day}-{self._seq:03d}"

    def open_for(self, service: str) -> Incident | None:
        return next((i for i in self.incidents.values() if i.service == service and i.is_open), None)

    def last_closed_for(self, service: str) -> Incident | None:
        """같은 서비스에서 가장 최근에 닫힌 장애 (closed_at 기준). 없으면 None."""
        closed = [i for i in self.incidents.values() if i.service == service and i.closed_at is not None]
        return max(closed, key=lambda i: i.closed_at) if closed else None

    def attach_or_open(self, card: Envelope, level: int, now: datetime,
                       relink_s: float | None = None) -> tuple[Incident, bool] | None:
        """(장애, attached) 또는 None(Level 0 이라 보관만). 붙을 때마다 last_card_at 을 올린다.
        새로 열 때 같은 서비스의 직전 장애가 relink_s 초 안에 닫혔으면 previous_incident_id 에 그 id (None 이면 안 본다)."""
        inc = self.open_for(card.service)
        if inc:
            inc.cards.append(card)
            inc.card_received[card.msg_id] = now
            inc.set_level(level)
            inc.last_card_at = now
            return inc, True
        if level < 1:
            self._keep(card, now)
            return None
        inc = Incident(self.new_id(now), card.service, level, now, opened_by=card.type)
        inc.store = self
        for t, kept in self._take_kept(card.service, now):
            inc.cards.append(kept)
            inc.card_received[kept.msg_id] = t
        inc.cards.append(card)
        inc.card_received[card.msg_id] = now
        prev = self.last_closed_for(card.service) if relink_s is not None else None
        if prev is not None and (now - prev.closed_at).total_seconds() <= relink_s:
            inc.previous_incident_id, inc.previous = prev.incident_id, prev
        self.incidents[inc.incident_id] = inc
        return inc, False

    def _keep(self, card: Envelope, now: datetime):
        self.kept.setdefault(card.service, []).append((now, card))

    def trace_ev12_received(self, since: datetime, exclude: Incident | None = None) -> list[dict]:
        """(12/02 #67) since 이후 RCA 가 받은 **다른 서비스**의 Trace 카드에 든 EV-12 — 열린·닫힌 장애의 카드(card_received 기준)와 Level 0 보관함(kept) 둘 다.
        exclude(지금 진단 중인 장애)의 카드는 뺀다 (그건 이미 증거 집합에 있다). [{service, incident_id|None, received_at, evidence}].
        실환경 Trace 는 카드 service 를 callee 로 보내므로, 어떤 caller 의 다른 하위 구간이 느린지는 그 callee 서비스로 온 카드에서만 보인다 — evidence.check_single_caller 가 쓴다."""
        out = []
        for inc in self.incidents.values():
            if inc is exclude:
                continue
            for card in inc.cards:
                at = inc.card_received.get(card.msg_id)
                if card.source == "trace" and at is not None and at >= since:
                    out.extend({"service": inc.service, "incident_id": inc.incident_id, "received_at": at, "evidence": ev}
                               for ev in card.evidence if ev.ev_code == "EV-12")
        for service, kept in self.kept.items():
            if exclude is not None and service == exclude.service:
                continue
            for at, card in kept:
                if card.source == "trace" and at >= since:
                    out.extend({"service": service, "incident_id": None, "received_at": at, "evidence": ev}
                               for ev in card.evidence if ev.ev_code == "EV-12")
        return out

    def _take_kept(self, service: str, now: datetime) -> list[tuple[datetime, Envelope]]:
        """보관 중인 Level 0 카드 중 KEEP_SECONDS 안인 것을 (받은 시각, 카드) 로 꺼낸다 (보관함은 비운다)."""
        cutoff = now - timedelta(seconds=KEEP_SECONDS)
        return [(t, c) for t, c in self.kept.pop(service, []) if t >= cutoff]
