"""증거 모으기. 장애에 붙은 카드의 evidence + 다른 에이전트 도구 호출로 보강.

    es = await evidence.collect(incident)
    es.codes()            # {"EV-05", "EV-17", ...}  ev_code 있는 것만
    es.by_code("EV-15")   # [Item, ...]
    es.silent_agents      # 응답 없던 에이전트 ("확인 불가")

도구는 싼 것부터 차례로 부른다. 실패(None)해도 멈추지 않는다.
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from rca import clients
from rca.adapters import evidence_data, parse_response
from rca.incidents import Incident, iso

WINDOW_BEFORE = timedelta(minutes=20)    # 조회 구간: 장애 열린 시각 20분 전 ~ 지금
SERIES_METRICS = ["cpu_cores", "mem_mib"]
SERIES_STEP_S = 5


@dataclass
class Item:
    source: str
    id: str | None
    ev_code: str | None
    detail: str | None
    data: dict


@dataclass
class EvidenceSet:
    items: list[Item] = field(default_factory=list)       # ev_code 있는 것
    uncoded: list[Item] = field(default_factory=list)     # ev_code 없이 온 것 — 세지 않음
    silent_agents: list[str] = field(default_factory=list)
    cases: list[dict] = field(default_factory=list)       # Knowledge validated 사례의 data (cause 포함)
    _seen: set = field(default_factory=set, repr=False)

    def add(self, source: str, id: str | None, ev_code: str | None, detail: str | None, data: dict):
        key = (source, id)
        if id is not None and key in self._seen:      # 같은 증거가 카드와 도구 응답에 두 번 오면 한 번만
            return
        self._seen.add(key)
        item = Item(source, id, ev_code, detail, data or {})
        (self.items if ev_code else self.uncoded).append(item)

    def silent(self, agent: str):
        if agent not in self.silent_agents:
            self.silent_agents.append(agent)

    def codes(self) -> set[str]:
        return {i.ev_code for i in self.items}

    def by_code(self, code: str) -> list[Item]:
        return [i for i in self.items if i.ev_code == code]


async def _ask(es: EvidenceSet, agent: str, tool: str, **args):
    """도구 호출 → Response. None이면 silent_agents에 이름을 남긴다."""
    res = parse_response(await clients.acall(agent, tool, **args))
    if res is None:
        es.silent(agent)
    return res


def _add_response(es: EvidenceSet, agent: str, res):
    if res is None:
        return
    for ev in res.evidence:
        es.add(agent, ev.id, ev.ev_code, ev.detail, evidence_data(ev))


async def collect(incident: Incident, now=None) -> EvidenceSet:
    es = EvidenceSet()
    for card in list(incident.cards):
        for ev in card.evidence:
            es.add(card.source, ev.id, ev.ev_code, ev.detail, ev.data)

    svc, inc_id = incident.service, incident.incident_id
    window = {"from": iso(incident.opened_at - WINDOW_BEFORE), "to": iso(now or datetime.now(timezone.utc))}

    _add_response(es, "metric", await _ask(es, "metric", "get_burn_rate", service=svc))
    _add_response(es, "log", await _ask(es, "log", "get_evidence", incident_id=inc_id, service=svc, **window))
    _add_response(es, "trace", await _ask(es, "trace", "get_evidence", service=svc, incident_id=inc_id, **window))
    _add_response(es, "metric", await _ask(es, "metric", "get_series", service=svc, metrics=SERIES_METRICS,
                                           step_s=SERIES_STEP_S, **window))

    query = " · ".join(i.detail for i in es.items if i.detail)
    res = await _ask(es, "knowledge", "search_cases", service=svc, incident_id=inc_id, query=query)
    for ev in res.evidence if res else []:
        data = evidence_data(ev)
        if data.get("validation_status") != "validated":
            continue
        es.add("knowledge", ev.id, "EV-15", ev.detail, data)
        es.cases.append(data)
    return es

