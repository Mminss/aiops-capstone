"""장애 묶기, incident_id 발급, 상태, msg_id 중복 제거. 상태는 메모리에만."""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from common.envelope import Envelope

KEEP_SECONDS = 600     # Level 0 카드를 보조 증거로 들고 있는 시간 (SPEC 2절 note)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


@dataclass
class Incident:
    incident_id: str
    service: str
    level: int
    opened_at: datetime
    status: str = "received"
    cause: str | None = None
    confidence: float | None = None
    actions: list = field(default_factory=list)
    refuted_causes: list[dict] = field(default_factory=list)   # [{cause, reason}] — cause.infer의 rejected
    silent_agents: list[str] = field(default_factory=list)      # 진단 때 응답 없던 에이전트
    cause_reason: str | None = None                              # cause가 None일 때 "원인 불명" | "신뢰도 부족"
    action_plan: list = field(default_factory=list)              # planner 결과: 후보(점수) + 제외(이유)
    gate_decisions: list = field(default_factory=list)           # 후보마다 gate.check 결과
    note: str | None = None                                      # escalated 등일 때 이유 한 줄
    pipeline_running: bool = False                               # 파이프라인 실행 중이면 또 돌리지 않는다
    rerun: bool = False                                          # 실행 중에 단계가 오르면 끝난 뒤 한 번 더
    closed_at: datetime | None = None
    cards: list[Envelope] = field(default_factory=list)
    verifications: list[Envelope] = field(default_factory=list)

    @property
    def is_open(self) -> bool:
        return self.closed_at is None

    def view(self) -> dict:
        return {
            "found": True,
            "incident_id": self.incident_id,
            "service": self.service,
            "status": self.status,
            "level": self.level,
            "cause": self.cause,
            "confidence": self.confidence,
            "cause_reason": self.cause_reason,
            "refuted_causes": self.refuted_causes,
            "silent_agents": self.silent_agents,
            "actions": self.actions,
            "action_plan": self.action_plan,
            "gate_decisions": self.gate_decisions,
            "note": self.note,
            "opened_at": iso(self.opened_at),
            "closed_at": iso(self.closed_at) if self.closed_at else None,
        }


class IncidentStore:
    def __init__(self):
        self.incidents: dict[str, Incident] = {}
        self.seen_msg: dict[str, dict] = {}            # msg_id → 처음 돌려준 응답
        self.kept: dict[str, list[tuple[datetime, Envelope]]] = {}   # 서비스별 Level 0 카드
        self._day = ""
        self._seq = 0

    def new_id(self, now: datetime) -> str:
        """INC-YYYYMMDD-NNN. UTC 날짜가 바뀌면 001부터."""
        day = now.astimezone(timezone.utc).strftime("%Y%m%d")
        if day != self._day:
            self._day, self._seq = day, 0
        self._seq += 1
        return f"INC-{day}-{self._seq:03d}"

    def open_for(self, service: str) -> Incident | None:
        return next((i for i in self.incidents.values() if i.service == service and i.is_open), None)

    def attach_or_open(self, card: Envelope, level: int, now: datetime) -> tuple[Incident, bool] | None:
        """(장애, attached) 또는 None(Level 0 이라 보관만)."""
        inc = self.open_for(card.service)
        if inc:
            inc.cards.append(card)
            inc.level = level
            return inc, True
        if level < 1:
            self._keep(card, now)
            return None
        inc = Incident(self.new_id(now), card.service, level, now)
        inc.cards.extend(self._take_kept(card.service, now))
        inc.cards.append(card)
        self.incidents[inc.incident_id] = inc
        return inc, False

    def _keep(self, card: Envelope, now: datetime):
        self.kept.setdefault(card.service, []).append((now, card))

    def _take_kept(self, service: str, now: datetime) -> list[Envelope]:
        cutoff = now - timedelta(seconds=KEEP_SECONDS)
        return [c for t, c in self.kept.pop(service, []) if t >= cutoff]
