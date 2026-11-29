"""증거 모으기. 장애에 붙은 카드의 evidence + 다른 에이전트 도구 호출로 보강.

    es = await evidence.collect(incident)
    es.codes()            # {"EV-05", "EV-17", ...}  ev_code 있는 것만
    es.by_code("EV-15")   # [Item, ...]
    es.silent_agents      # 응답 없던 에이전트 ("확인 불가")

도구는 싼 것부터 차례로 부른다: metric.get_burn_rate → log.get_evidence → log.get_k8s_reasons →
trace.get_evidence → metric.get_series → knowledge.search_cases. 실패(None)해도 멈추지 않는다.

(11/29) 재진단마다 도구를 전부 새로 부르는데, 이번 호출이 실패하면 직전에 받은 증거(EV-12 등)까지 사라졌다. 그래서
  · 도구별 마지막 성공 응답을 incident.evidence_cache[(agent, tool)] = {at, response} 에 두고, 이번 호출이 None 이면
    policy evidence_reuse_s(600) 안의 캐시를 대신 쓴다 (로그 "확인 불가 — 직전 응답(N초 전) 사용"). 이때 그 에이전트는 silent 로 안 센다.
  · incident.previous(직전 장애, relink_s 안에 닫힘)가 있으면 그 카드 중 받은 시각이 지금부터 evidence_reuse_s 안인 것의 증거도 넣는다.
  · Trace 는 EV-13(장애 전파 경로)을 보내지 않으므로 수집이 끝난 뒤 EV-12 들의 data.caller/callee 를 보고, 같은 callee 로 향하는
    서로 다른 caller 가 2개 이상이면 RCA 가 EV-13 하나를 만든다 (source "rca", id rca-ev13-<callee>). caller/callee 없는 EV-12 는 세지 않는다.
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from rca import clients
from rca.adapters import evidence_data, parse_response
from rca.incidents import Incident, iso
from rca.logline import say
from rca.planner import load_policy

WINDOW_BEFORE = timedelta(minutes=20)    # 조회 구간: 장애 열린 시각 20분 전 ~ 지금
DERIVED_SOURCE = "rca"                   # RCA 가 다른 증거를 모아 만든 증거의 source
EV13_MIN_CALLERS = 2                     # 같은 callee 로 향하는 서로 다른 caller 가 이만큼 이상이면 EV-13(전파)
SERIES_METRICS = ["cpu_cores", "mem_mib"]
SERIES_STEP_S = 5
# log.get_k8s_reasons 응답 context.reasons[].reason → 증거 코드 (Log 에이전트 K8S_EV_CODES와 같게). 여기 없는 reason은 세지 않는다
K8S_REASON_CODES = {"OOMKilled": "EV-06", "OOMKilling": "EV-06", "BackOff": "EV-06", "CrashLoopBackOff": "EV-06",
                    "Evicted": "EV-08", "Preempting": "EV-08", "NodeNotReady": "EV-08"}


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
    series: dict = field(default_factory=dict)            # metric.get_series 응답 context (cpu_cores·mem_mib 시계열) — 게이트 2가 쓴다
    query: str = ""                                        # knowledge.search_cases 에 보낸 증상 문장 — store_evaluation.symptom 에 그대로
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


async def _ask(es: EvidenceSet, inc: Incident, agent: str, tool: str, now: datetime, reuse_s: float | None, **args):
    """도구 호출 → Response. 성공하면 incident.evidence_cache 에 (지금, 원본 응답)을 남긴다.
    None(확인 불가)이면 그 도구의 캐시가 reuse_s 안이면 그 응답을 대신 쓰고(silent 아님), 없거나 오래됐으면 silent_agents 에 이름을 남긴다."""
    raw = await clients.acall(agent, tool, **args)
    if raw is not None:
        inc.evidence_cache[(agent, tool)] = {"at": now, "response": raw}
        return parse_response(raw)
    cached = inc.evidence_cache.get((agent, tool))
    if cached is not None and reuse_s is not None:
        age = (now - cached["at"]).total_seconds()
        if 0 <= age <= reuse_s:
            say(f"{inc.incident_id} {agent}.{tool} 확인 불가 — 직전 응답({age:.0f}초 전) 사용")
            return parse_response(cached["response"])
    es.silent(agent)
    return None


def _add_response(es: EvidenceSet, agent: str, res):
    if res is None:
        return
    for ev in res.evidence:
        es.add(agent, ev.id, ev.ev_code, ev.detail, evidence_data(ev))


def _add_k8s_reasons(es: EvidenceSet, res):
    """log.get_k8s_reasons: evidence[]에 코드가 붙어 오면 그대로, context.reasons[]는 K8S_REASON_CODES로 증거를 만든다.
    같은 (pod, reason)이 evidence[]에 이미 있으면 reasons 쪽은 건너뛴다 (두 번 세지 않게)."""
    if res is None:
        return
    _add_response(es, "log", res)
    covered = {(d.get("pod"), d.get("reason")) for ev in res.evidence if (d := evidence_data(ev))}
    for n, r in enumerate(res.context.get("reasons") or [], 1):
        if not isinstance(r, dict):
            continue
        code = K8S_REASON_CODES.get(r.get("reason"))
        if code is None or (r.get("pod"), r.get("reason")) in covered:
            continue
        es.add("log", f"log-k8s-{n}", code, f"{r.get('pod')} {r['reason']} ({r.get('at')})", dict(r))


def _add_cards(es: EvidenceSet, cards) -> None:
    for card in cards:
        for ev in card.evidence:
            es.add(card.source, ev.id, ev.ev_code, ev.detail, ev.data)


def _previous_cards(incident: Incident, now: datetime, reuse_s: float | None) -> list:
    """직전 장애(incident.previous)의 카드 중 받은 시각이 now 에서 reuse_s 안인 것. 받은 시각을 모르는 카드는 넣지 않는다."""
    prev = incident.previous
    if prev is None or reuse_s is None:
        return []
    out = []
    for card in list(prev.cards):
        at = prev.card_received.get(card.msg_id)
        if at is not None and 0 <= (now - at).total_seconds() <= reuse_s:
            out.append(card)
    return out


def derive_ev13(es: EvidenceSet) -> list[Item]:
    """EV-12(caller→callee) 들을 callee 로 모아, 서로 다른 caller 가 EV13_MIN_CALLERS 이상인 callee 마다 EV-13 하나를 만들어 es 에 넣는다.
    caller/callee 가 문자열이 아닌 EV-12 는 세지 않는다. 같은 caller 가 여러 번이면 하나로. 만든 Item 들을 돌려준다 (이미 있던 id 는 _seen 으로 건너뜀)."""
    callers: dict[str, list[str]] = {}
    for item in es.by_code("EV-12"):
        caller, callee = item.data.get("caller"), item.data.get("callee")
        if not (isinstance(caller, str) and isinstance(callee, str)):
            continue
        if caller not in callers.setdefault(callee, []):
            callers[callee].append(caller)
    made = []
    for callee, names in callers.items():
        if len(names) < EV13_MIN_CALLERS:
            continue
        ev_id = f"rca-ev13-{callee}"
        before = len(es.items)
        es.add(DERIVED_SOURCE, ev_id, "EV-13",
               f"{callee} 로 향하는 {len(names)}개 호출자({', '.join(names)})에서 구간 지연 — 전파",
               {"callee": callee, "callers": list(names), "derived_from": "EV-12"})
        if len(es.items) > before:
            made.append(es.items[-1])
    return made


async def collect(incident: Incident, now=None, reuse_s: float | None = None) -> EvidenceSet:
    """reuse_s: 캐시 응답·앞 장애 카드를 쓰는 시간(초). None 이면 policy.yaml evidence_reuse_s (그것도 없으면 둘 다 안 씀)."""
    now = now or datetime.now(timezone.utc)
    if reuse_s is None:
        reuse_s = load_policy().get("evidence_reuse_s")
    es = EvidenceSet()
    _add_cards(es, list(incident.cards))
    prev_cards = _previous_cards(incident, now, reuse_s)
    if prev_cards:
        say(f"{incident.incident_id} 직전 장애 {incident.previous_incident_id} 카드 {len(prev_cards)}장의 증거를 함께 본다 ({reuse_s:g}초 안)")
        _add_cards(es, prev_cards)

    svc, inc_id = incident.service, incident.incident_id
    window = {"from": iso(incident.opened_at - WINDOW_BEFORE), "to": iso(now)}
    ask = lambda agent, tool, **args: _ask(es, incident, agent, tool, now, reuse_s, **args)   # noqa: E731

    _add_response(es, "metric", await ask("metric", "get_burn_rate", service=svc))
    _add_response(es, "log", await ask("log", "get_evidence", incident_id=inc_id, service=svc, **window))
    _add_k8s_reasons(es, await ask("log", "get_k8s_reasons", service=svc, **window))
    _add_response(es, "trace", await ask("trace", "get_evidence", service=svc, incident_id=inc_id, **window))
    series = await ask("metric", "get_series", service=svc, metrics=SERIES_METRICS, step_s=SERIES_STEP_S, **window)
    _add_response(es, "metric", series)
    if series is not None:
        es.series = dict(series.context)

    es.query = " · ".join(i.detail for i in es.items if i.detail)
    res = await ask("knowledge", "search_cases", service=svc, incident_id=inc_id, query=es.query)
    for ev in res.evidence if res else []:
        data = evidence_data(ev)
        if data.get("validation_status") != "validated":
            continue
        es.add("knowledge", ev.id, "EV-15", ev.detail, data)
        es.cases.append(data)

    for item in derive_ev13(es):              # 수집이 끝난 뒤 — 카드·Trace 응답의 EV-12 를 모두 본 다음
        say(f"{incident.incident_id} EV-13 생성: {item.detail}")
    return es

