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
  · incident.previous(직전 장애, relink_s 안에 닫힘)가 있으면 그 카드 중 받은 시각이 **앞 장애의 마지막 카드**(previous.last_card_at)부터
    evidence_reuse_s 안인 것의 증거도 넣는다 (11/30 — 전에는 "지금부터" 라 escalated_close_s 뒤 닫힌 앞 장애의 카드가 전부 범위 밖이었다).
    실제로 들어간 것은 incident.inherited_evidence [{source, evidence_id, ev_code, msg_id, from_incident}] 에 (get_incident 에 보임).
  · Trace 는 EV-13(장애 전파 경로)을 보내지 않으므로 수집이 끝난 뒤 EV-12 들의 data.caller/callee 를 보고, 같은 callee 로 향하는
    서로 다른 caller 가 2개 이상이면 RCA 가 EV-13 하나를 만든다 (source "rca", id rca-ev13-<callee>, data.basis "fan_in"). caller/callee 없는 EV-12 는 세지 않는다.
(12/02 #67) 호출자가 하나뿐인 서비스(gateway → auth 처럼)는 EV-13 이 안 만들어져 network_delay 가 0.7 에서 멈췄다. EV-13 이 확인해 주는 것은
    "한 caller 만의 문제가 아니다" 이므로, 자기 구간(callee = 장애 서비스) EV-12 의 서로 다른 caller 가 **정확히 1곳**이면 check_single_caller 가
    그 caller 의 **다른 하위 구간**(caller 가 같고 callee 가 다른 EV-12)이 느린지 세 곳에서 본다 —
      ① 이미 모은 증거(카드·Trace 응답·이어받은 것) ② trace.get_evidence(service=<caller>, 같은 조회 구간) 한 번 더
      ③ 같은 구간에 RCA 가 **다른 서비스**로 받은 Trace 카드(IncidentStore.trace_ev12_received — 열린·닫힌 장애의 카드 + Level 0 보관함).
    ③ 이 있는 이유: 실환경 Trace(tempo_live, agents/trace/trace_agent/live.py) 는 카드 service 를 **callee** 로 보내고 get_evidence 의 service 필터도
    그 열이라, ② 는 "<caller> 로 들어오는 구간" 만 돌려주고 caller 의 하위 구간은 안 보인다 (데모 모드 trace_agent/evidence.py 는 service = caller 라 ② 가 본다).
    gateway → route 도 느리면 그 EV-12 는 service=route 카드로 RCA 에 와 있으니 ③ 에서 잡힌다.
    · 다른 하위 구간 EV-12 가 하나라도 있으면 "caller 자체가 느림" → 보강 없음 (result caller_slow, 이유에 구간)
    · ② 가 None(확인 불가, 캐시도 없음)이면 보강 없음 (result unavailable) — silent 로 세지 않는다 (0.7 유지, −0.1 아님)
    · 둘 다 아니면 "caller 의 다른 구간은 정상 — 지연이 이 구간에 한정" 으로 EV-13 하나 (같은 id rca-ev13-<callee>, data.basis "single_caller",
      data.checked 에 ②·③ 결과) → cause_rules supporting 의 EV-13 자리(+0.1). 코드가 같으니 EV-13 이 이미 있으면 자동으로 한 번만 센다.
    · 장애 서비스가 caller 인 하위 구간 EV-12 가 있으면(cause.py 가 network_delay 를 반증) 확인 자체를 건너뛴다 (result skipped).
    결과는 incident.single_caller_check, 만든 EV-13 은 incident.derived_evidence 에 — 둘 다 get_incident 에 보인다. 로그 "단일 호출자 확인: …".
(12/03 #79) ③ 이 opened_at − 20분 이후 받은 카드를 **얼마나 오래됐든** 반증으로 썼다 — 12/03 INC-20261203-005(auth) 는 17:38 에 20초만 튄 gateway→route 카드
    한 장(tr-ev-535) 때문에 25분 내내 caller_slow, 0.7 에 멈췄다. Trace 는 지연이 **시작될 때만** 카드를 보내고, 이어지는 동안의 구간은 저장해 두고
    trace.get_evidence(service=<callee>, from, to) 로(구간이 겹치는 것) 돌려준다. 그래서 caller 의 다른 구간 EV-12 는 **최근**일 때만 반증으로 본다 —
    · 최근 = data.window.to 가 now − policy single_caller_recent_s(180) 이후. window 가 없으면 받은 카드는 received_at 으로, 그것도 없으면(①·② 의 증거) 최근으로 본다.
    · 최근이 아닌 다른 구간(stale)이 있고 최근인 것이 없으면, 그 구간의 callee 마다 한 번씩 trace.get_evidence(service=<callee>, from=now − recent_s, to=now) 로 다시 확인한다.
      응답에 같은 caller → callee 의 EV-12 가 있으면 반증(caller_slow, from "trace.get_evidence(service=<callee>, 최근 N초) <id>") · ok 인데 없으면 그 옛 카드는 제외하고
      로그 "오래된 구간 제외 — …" · 조회가 안 되면 result unavailable (EV-13 안 만듦, 0.7 유지). 이 재확인은 evidence_cache 를 쓰지도 남기지도 않는다 — 옛 응답으로 "최근" 을 판단하면 안 된다.
    · single_caller_check 에 recent_s 와 stale_segments [{caller, callee, from, window_to, recheck: confirmed|excluded|unavailable|None}] 이 더해진다 (기존 키 그대로).
      recheck None = 최근 구간이 이미 있어 재확인하지 않음. 나머지 판정(isolated · skipped · EV-13 생성)은 그대로.
(11/30 · 12/01 #61) recent_signals(incident, window_s, now, metrics): escalated 닫기 직전 확인 재료 — 캐시 없이 지금 값만. 판단은 pipeline.still_abnormal.
    · metric.get_series(service, metrics, [now−window_s, now)) 의 지표별 null 아닌 점들의 **중앙값**과 점 개수 → recent {metric: {median, n}}
    · metric.get_baseline(service, at=장애 opened_at) 의 지표별 평소 **p50** → baseline {metric: p50 | None}
      (#62 리뷰 — 마지막 한 점·p95 는 흔들리고 앞 장애가 섞인 baseline 의 p95 는 올라가 있어 중앙값끼리 비교한다)
    · trace.get_evidence([now−window_s, now)) 의 ev_code 들 → trace_codes
    burn rate 는 쓰지 않는다 — 1h 소진율은 지난 1시간 누적이라 회복 뒤에도 최대 1시간 높게 남아 12/01 auth·route 가 최대 시간까지 "닫기 보류" 였다.
    호출 실패·형식 이상은 그 칸이 None (확인 불가).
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
BASIS_FAN_IN = "fan_in"                  # RCA 가 만든 EV-13 의 근거: 호출자 2곳 이상에서 같은 callee 로 지연 (derive_ev13)
BASIS_SINGLE_CALLER = "single_caller"    # (12/02 #67) 호출자 1곳인데 그 caller 의 다른 구간은 정상 — 지연이 이 구간에 한정 (check_single_caller)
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


async def _ask(es: EvidenceSet, inc: Incident, agent: str, tool: str, now: datetime, reuse_s: float | None,
               key: tuple | None = None, silent: bool = True, **args):
    """도구 호출 → Response. 성공하면 incident.evidence_cache[key] 에 (지금, 원본 응답)을 남긴다 (key 기본 (agent, tool)).
    None(확인 불가)이면 그 캐시가 reuse_s 안이면 그 응답을 대신 쓰고(silent 아님), 없거나 오래됐으면 silent 면 silent_agents 에 이름을 남긴다.
    silent=False 는 보조 조회(단일 호출자 확인의 trace.get_evidence(service=<caller>)) — 실패해도 신뢰도 감점 없이 "보강 없음" 으로만."""
    key = key or (agent, tool)
    raw = await clients.acall(agent, tool, **args)
    if raw is not None:
        inc.evidence_cache[key] = {"at": now, "response": raw}
        return parse_response(raw)
    cached = inc.evidence_cache.get(key)
    if cached is not None and reuse_s is not None:
        age = (now - cached["at"]).total_seconds()
        if 0 <= age <= reuse_s:
            label = f"{agent}.{tool}" if key == (agent, tool) else f"{agent}.{tool}(service={key[-1]})"
            say(f"{inc.incident_id} {label} 확인 불가 — 직전 응답({age:.0f}초 전) 사용")
            return parse_response(cached["response"])
    if silent:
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


def _previous_cards(incident: Incident, reuse_s: float | None) -> list:
    """직전 장애(incident.previous)의 카드 중 받은 시각이 **앞 장애의 마지막 카드**(prev.last_card_at)에서 reuse_s 안인 것.
    (11/30) 전에는 "지금부터 reuse_s 안" 이었는데 escalated_close_s 도 600 이라 앞 장애가 닫힌 시점엔 카드가 전부 범위 밖이었다.
    받은 시각을 모르는 카드는 넣지 않는다."""
    prev = incident.previous
    if prev is None or reuse_s is None or prev.last_card_at is None:
        return []
    out = []
    for card in list(prev.cards):
        at = prev.card_received.get(card.msg_id)
        if at is not None and 0 <= (prev.last_card_at - at).total_seconds() <= reuse_s:
            out.append(card)
    return out


def _inherit(es: EvidenceSet, incident: Incident, cards: list) -> list[dict]:
    """앞 장애 카드의 증거를 es 에 넣고(같은 id 는 한 번만) 실제로 들어간 것만 [{source, evidence_id, ev_code, msg_id, from_incident}] 로.
    incident.inherited_evidence 에 남아 get_incident 에 보인다. 원인 이름은 복사하지 않는다 — 증거만 이어받고 판정은 규칙이."""
    out = []
    for card in cards:
        for ev in card.evidence:
            before = len(es.items) + len(es.uncoded)
            es.add(card.source, ev.id, ev.ev_code, ev.detail, ev.data)
            if len(es.items) + len(es.uncoded) > before:
                out.append({"source": card.source, "evidence_id": ev.id, "ev_code": ev.ev_code, "msg_id": card.msg_id,
                            "from_incident": incident.previous_incident_id})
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
               {"callee": callee, "callers": list(names), "derived_from": "EV-12", "basis": BASIS_FAN_IN})
        if len(es.items) > before:
            made.append(es.items[-1])
    return made


def _ev12_edge(data: dict) -> tuple[str, str] | None:
    """EV-12 data 의 (caller, callee) — 둘 다 문자열일 때만."""
    caller, callee = data.get("caller"), data.get("callee")
    return (caller, callee) if isinstance(caller, str) and isinstance(callee, str) else None


def _parse_time(ts) -> datetime | None:
    """ISO 문자열(…Z 포함) → aware datetime. naive 면 UTC 로. 문자열이 아니거나 형식이 틀리면 None."""
    if not isinstance(ts, str):
        return None
    try:
        t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo is not None else t.replace(tzinfo=timezone.utc)


def _segment_time(data: dict, received_at: datetime | None) -> datetime | None:
    """(12/03 #79) EV-12 구간이 "언제까지" 인지 — data.window.to, 없으면 그 카드를 받은 시각, 그것도 없으면 None(= 최근으로 본다)."""
    window = data.get("window")
    t = _parse_time(window.get("to")) if isinstance(window, dict) else None
    return t if t is not None else received_at


def _other_segments(caller: str, service: str, rows) -> list[dict]:
    """rows [{data, from, received_at?}] 중 caller 가 같고 callee 가 장애 서비스가 아닌 EV-12 → [{caller, callee, from, at}] (caller 의 다른 하위 구간).
    at 은 _segment_time (None 이면 시각을 모름 = 최근). 밖으로 나가는 모양 {caller, callee, from} 은 _public_segment 가 만든다."""
    out = []
    for r in rows:
        edge = _ev12_edge(r["data"])
        if edge and edge[0] == caller and edge[1] != service:
            out.append({"caller": edge[0], "callee": edge[1], "from": r["from"], "at": _segment_time(r["data"], r.get("received_at"))})
    return out


def _public_segment(seg: dict) -> dict:
    return {"caller": seg["caller"], "callee": seg["callee"], "from": seg["from"]}


def _is_recent(seg: dict, now: datetime, recent_s: float | None) -> bool:
    """(12/03 #79) recent_s 가 None(정책 없음) 이거나 시각을 모르면 최근. 아니면 구간 끝(at)이 now − recent_s 이후여야 최근."""
    return recent_s is None or seg["at"] is None or (now - seg["at"]).total_seconds() <= recent_s


async def _recheck_stale(incident: Incident, caller: str, stale: list[dict], now: datetime, recent_s: float) -> list[dict]:
    """(12/03 #79) 최근이 아닌 다른 구간들을 callee 마다 한 번씩 trace.get_evidence(service=<callee>, [now − recent_s, now)) 로 다시 본다 — 캐시 없이 지금 응답만.
    stale 의 각 항목에 recheck 를 채우고(confirmed · excluded · unavailable), 응답에서 확인된 같은 caller → callee 의 EV-12 를 [{caller, callee, from, at}] 로 돌려준다."""
    window = {"from": iso(now - timedelta(seconds=recent_s)), "to": iso(now)}
    confirmed = []
    for callee in sorted({seg["callee"] for seg in stale}):
        raw = await clients.acall("trace", "get_evidence", service=callee, incident_id=incident.incident_id, **window)
        res = parse_response(raw) if raw is not None else None
        hits = []
        if res is None:
            verdict = "unavailable"
        else:
            hits = [ev for ev in res.evidence if ev.ev_code == "EV-12" and _ev12_edge(evidence_data(ev)) == (caller, callee)]
            verdict = "confirmed" if hits else "excluded"
            confirmed += [{"caller": caller, "callee": callee, "from": f"trace.get_evidence(service={callee}, 최근 {recent_s:g}초) {ev.id}", "at": None}
                          for ev in hits]
        for seg in stale:
            if seg["callee"] != callee:
                continue
            seg["recheck"] = verdict
            age = f"{(now - seg['at']).total_seconds():.0f}초 전" if seg["at"] is not None else "시각 모름"
            what = f"{seg['caller']} → {seg['callee']} ({seg['from']}, 구간 끝 {seg['window_to']}, {age})"
            if verdict == "excluded":
                say(f"{incident.incident_id} 단일 호출자 확인: 오래된 구간 제외 — {what} 최근 {recent_s:g}초 재확인(trace.get_evidence(service={callee})) 에 없음")
            elif verdict == "confirmed":
                say(f"{incident.incident_id} 단일 호출자 확인: 오래된 구간 재확인됨 — {what} 최근 {recent_s:g}초에도 같은 구간 EV-12 {len(hits)}개")
            else:
                say(f"{incident.incident_id} 단일 호출자 확인: 오래된 구간 재확인 불가 — {what} trace.get_evidence(service={callee}) 확인 불가")
    return confirmed


async def check_single_caller(es: EvidenceSet, incident: Incident, now: datetime, reuse_s: float | None, window: dict,
                              recent_s: float | None = None) -> dict | None:
    """(12/02 #67) 자기 구간 EV-12 의 서로 다른 caller 가 정확히 1곳이면 그 caller 의 다른 하위 구간이 느린지 보고, 정상이면 EV-13(basis single_caller) 을 es 에 넣는다.
    돌려주는 값(incident.single_caller_check 에 남는다): {caller, result, reason, trace_query, received_cards, other_segments, recent_s, stale_segments}
    또는 None(해당 없음 — 자기 구간 EV-12 가 없거나 caller 2곳 이상, 또는 그 callee 의 EV-13 이 이미 있음).
    result: isolated(EV-13 만듦) · caller_slow(다른 구간도 느림, 보강 없음) · unavailable(보조 조회 또는 옛 구간 재확인이 확인 불가, 보강 없음)
            · skipped(장애 서비스가 caller 인 하위 구간 EV-12 가 있어 network_delay 가 반증됨 — 조회 안 함). 모양은 모듈 머리 주석 (12/02 #67).
    (12/03 #79) recent_s(policy single_caller_recent_s): 다른 구간 EV-12 는 구간 끝(data.window.to, 없으면 받은 시각)이 now − recent_s 이후인 "최근" 것만 반증.
    최근이 아닌 것은 그 callee 로 [now − recent_s, now) 를 다시 조회해(캐시 없음) 같은 구간 EV-12 가 있어야 반증, 없으면 제외(stale_segments 에 recheck), 조회 실패면 unavailable."""
    svc = incident.service
    edges = [(i, e) for i in es.by_code("EV-12") if (e := _ev12_edge(i.data))]
    callers = sorted({e[0] for _, e in edges if e[1] == svc})
    if len(callers) != 1:
        return None
    caller = callers[0]
    if any(i.data.get("callee") == svc for i in es.by_code("EV-13")):      # 이미 EV-13 이 있으면 한 번만 센다 — 확인 안 함
        return None
    rec = {"caller": caller, "result": None, "reason": None, "trace_query": None, "received_cards": 0, "other_segments": [],
           "recent_s": recent_s, "stale_segments": []}
    down = [e for _, e in edges if e[0] == svc]
    if down:
        rec.update(result="skipped", reason=f"하위 구간 EV-12 있음 ({svc} → {down[0][1]}) — network_delay 반증 대상, 조회 안 함")
        return rec
    rows = [{"data": i.data, "from": f"증거 {i.source} {i.id}"} for i in es.by_code("EV-12")]              # ① 이미 모은 증거
    res = await _ask(es, incident, "trace", "get_evidence", now, reuse_s, key=("trace", "get_evidence", caller), silent=False,
                     service=caller, incident_id=incident.incident_id, **window)                             # ② caller 쪽 조회
    if res is not None:
        q = [ev for ev in res.evidence if ev.ev_code == "EV-12"]
        as_caller = [ev for ev in q if (e := _ev12_edge(evidence_data(ev))) and e[0] == caller]
        rec["trace_query"] = {"status": "ok", "ev12": len(q), "ev12_as_caller": len(as_caller)}
        rows += [{"data": evidence_data(ev), "from": f"trace.get_evidence(service={caller}) {ev.id}"} for ev in q]
    else:
        rec["trace_query"] = {"status": "unavailable"}
    if incident.store is not None:                                                                            # ③ 다른 서비스로 온 Trace 카드
        received = incident.store.trace_ev12_received(incident.opened_at - WINDOW_BEFORE, exclude=incident)
        rec["received_cards"] = len(received)
        for r in received:
            where = f" ({r['incident_id']})" if r["incident_id"] else " (Level 0 보관)"
            rows.append({"data": r["evidence"].data, "from": f"{r['service']} 카드 {r['evidence'].id}{where}", "received_at": r["received_at"]})
    segments = _other_segments(caller, svc, rows)
    recent = [seg for seg in segments if _is_recent(seg, now, recent_s)]                                   # (12/03 #79) 최근 것만 바로 반증
    stale = [{**seg, "window_to": iso(seg["at"]) if seg["at"] is not None else None, "recheck": None}
             for seg in segments if not _is_recent(seg, now, recent_s)]
    if stale and not recent:
        recent = await _recheck_stale(incident, caller, stale, now, recent_s)                             # 옛 구간은 지금 다시 봐야 반증
    rec["stale_segments"] = [{"caller": seg["caller"], "callee": seg["callee"], "from": seg["from"], "window_to": seg["window_to"], "recheck": seg["recheck"]}
                             for seg in stale]
    rec["other_segments"] = [_public_segment(seg) for seg in recent]
    if rec["other_segments"]:
        seg = rec["other_segments"][0]
        rec.update(result="caller_slow",
                   reason=f"caller {caller} 자체가 느림 — {seg['caller']} → {seg['callee']} 도 EV-12 ({seg['from']}), 보강 없음")
        return rec
    unavailable = [seg for seg in stale if seg["recheck"] == "unavailable"]
    if unavailable:
        seg = unavailable[0]
        rec.update(result="unavailable", reason=f"옛 구간 {seg['caller']} → {seg['callee']} ({seg['from']}) 의 최근 {recent_s:g}초 재확인 불가 — "
                                                 f"caller 의 다른 구간이 아직 느린지 몰라 보강 없음 (0.7 유지)")
        return rec
    if res is None:
        rec.update(result="unavailable", reason=f"trace.get_evidence(service={caller}) 확인 불가 — caller 의 다른 구간을 못 봐 보강 없음 (0.7 유지)")
        return rec
    excluded = f", 오래된 구간 {len(stale)}개 제외" if stale else ""
    rec.update(result="isolated", reason=f"caller {caller} 의 다른 구간은 정상 — 지연이 {caller} → {svc} 구간에 한정 (EV-13 자리 보강{excluded})")
    es.add(DERIVED_SOURCE, f"rca-ev13-{svc}", "EV-13",
           f"{svc} 로 향하는 호출자 1곳({caller}) — caller 의 다른 구간은 정상, 지연이 이 구간에 한정",
           {"callee": svc, "callers": [caller], "derived_from": "EV-12", "basis": BASIS_SINGLE_CALLER,
            "checked": {"trace_query": rec["trace_query"], "received_cards": rec["received_cards"]}})
    return rec


def derived_view(es: EvidenceSet) -> list[dict]:
    """RCA 가 만든 증거(source rca) → incident.derived_evidence [{evidence_id, ev_code, basis, detail, data}] (get_incident 에 보임)."""
    return [{"evidence_id": i.id, "ev_code": i.ev_code, "basis": i.data.get("basis"), "detail": i.detail, "data": i.data}
            for i in es.items if i.source == DERIVED_SOURCE]


async def collect(incident: Incident, now=None, reuse_s: float | None = None, recent_s: float | None = None) -> EvidenceSet:
    """reuse_s: 캐시 응답·앞 장애 카드를 쓰는 시간(초). None 이면 policy.yaml evidence_reuse_s (그것도 없으면 둘 다 안 씀).
    recent_s: (12/03 #79) 단일 호출자 확인에서 caller 의 다른 구간 EV-12 를 "최근" 으로 보는 시간(초). None 이면 policy.yaml single_caller_recent_s (그것도 없으면 전부 최근)."""
    now = now or datetime.now(timezone.utc)
    policy = load_policy() if reuse_s is None or recent_s is None else {}
    if reuse_s is None:
        reuse_s = policy.get("evidence_reuse_s")
    if recent_s is None:
        recent_s = policy.get("single_caller_recent_s")
    es = EvidenceSet()
    _add_cards(es, list(incident.cards))
    prev_cards = _previous_cards(incident, reuse_s)
    incident.inherited_evidence = _inherit(es, incident, prev_cards) if prev_cards else []
    if prev_cards:
        codes = sorted({e["ev_code"] for e in incident.inherited_evidence if e["ev_code"]})
        say(f"{incident.incident_id} 직전 장애 {incident.previous_incident_id} 카드 {len(prev_cards)}장의 증거를 이어받는다 "
            f"(앞 장애 마지막 카드 기준 {reuse_s:g}초 안): {len(incident.inherited_evidence)}개 {', '.join(codes)}")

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
    check = await check_single_caller(es, incident, now, reuse_s, window, recent_s)   # (12/02 #67) 호출자 1곳이면 그 caller 의 다른 구간을 본다
    incident.single_caller_check = check
    if check is not None:
        stale = f" 오래된 구간 {len(check['stale_segments'])}개" if check["stale_segments"] else ""
        extra = "" if check["result"] == "skipped" else f" · trace_query={check['trace_query']} 받은 Trace 카드 {check['received_cards']}장{stale}"
        say(f"{incident.incident_id} 단일 호출자 확인 ({check['result']}): {check['reason']}{extra}")
        if check["result"] == "isolated":
            say(f"{incident.incident_id} EV-13 생성 (single_caller): {es.by_code('EV-13')[-1].detail}")
    incident.derived_evidence = derived_view(es)
    return es


RECHECK_METRICS = ("p99_ms", "error_rate")     # 닫기 전 확인 기본 지표 (policy escalated_recheck.metrics 가 우선)


def _number(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def median(values: list[float]) -> float | None:
    """중앙값 (짝수 개면 가운데 둘의 평균). 비어 있으면 None."""
    if not values:
        return None
    s = sorted(values)
    n = len(s)
    return float(s[n // 2]) if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def recent_medians(raw, metrics) -> dict | None:
    """metric.get_series 응답(context.<metric> = [값…], 빈 칸 null)에서 지표별 {median: null 아닌 점들의 중앙값 | None, n: 점 개수}.
    (#62 리뷰) 마지막 한 점은 흔들려서 — 정상인데 한 점이 튀어 보류되거나, 장애 중 한 점만 잠깐 정상이면 닫혔다. 점이 적으면(n) 판단은 pipeline 이 보류.
    응답이 dict 가 아니거나 context 가 없으면 None (확인 불가)."""
    ctx = raw.get("context") if isinstance(raw, dict) else None
    if not isinstance(ctx, dict):
        return None
    out = {}
    for m in metrics:
        values = ctx.get(m) if isinstance(ctx.get(m), list) else []
        nums = [x for x in (_number(v) for v in values) if x is not None]
        out[m] = {"median": median(nums), "n": len(nums)}
    return out


def baseline_p50(raw, metrics) -> dict | None:
    """metric.get_baseline 응답(context.metrics = [{metric, p50, p95}…])에서 지표별 **p50**. 없거나 null 이면 그 칸 None.
    (#62 리뷰) p95 는 평소에도 5% 는 넘는 값이고, 기준 기간(at 30분 전부터 앞 6시간, common/policy.yaml baseline)에 같은 서비스의 앞 장애가 섞이면
    p95 가 같이 올라 아직 이상한데 정상으로 봤다 — 중앙값끼리 비교하면 앞 장애가 기준 기간의 절반을 넘지 않는 한 p50 은 그대로다.
    응답이 dict 가 아니거나 context.metrics 가 목록이 아니면 None (확인 불가)."""
    ctx = raw.get("context") if isinstance(raw, dict) else None
    rows = ctx.get("metrics") if isinstance(ctx, dict) else None
    if not isinstance(rows, list):
        return None
    found = {r.get("metric"): _number(r.get("p50")) for r in rows if isinstance(r, dict)}
    return {m: found.get(m) for m in metrics}


async def recent_signals(incident: Incident, window_s: float, now: datetime | None = None, metrics=RECHECK_METRICS) -> dict:
    """(11/30 · 12/01 #61 · #62 리뷰) escalated 닫기 직전 확인 재료 — 캐시 없이 지금 값만.
    {recent: {metric: {median, n}} | None, baseline: {metric: 평소 p50 | None} | None, trace_codes: [ev_code…] | None}.
    recent 는 metric.get_series([now−window_s, now)) 의 지표별 null 아닌 점들의 중앙값과 개수, baseline 은 metric.get_baseline(at=장애 opened_at) 의 p50,
    trace_codes 는 trace.get_evidence([now−window_s, now)). None 은 확인 불가 (호출 실패·형식 이상). 판단은 pipeline.still_abnormal."""
    now = now or datetime.now(timezone.utc)
    svc, metrics = incident.service, list(metrics)
    window = {"from": iso(now - timedelta(seconds=window_s)), "to": iso(now)}
    series = await clients.acall("metric", "get_series", service=svc, metrics=metrics, step_s=SERIES_STEP_S, **window)
    base = await clients.acall("metric", "get_baseline", service=svc, at=iso(incident.opened_at), incident_id=incident.incident_id)
    res = parse_response(await clients.acall("trace", "get_evidence", service=svc, incident_id=incident.incident_id, **window))
    codes = [ev.ev_code for ev in res.evidence if ev.ev_code] if res is not None else None
    return {"recent": recent_medians(series, metrics), "baseline": baseline_p50(base, metrics), "trace_codes": codes}

