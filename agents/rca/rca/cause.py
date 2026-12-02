"""원인 규칙 필터. rules/cause_rules.yaml만 읽는다 — 기준값을 코드에 두지 않는다.

    result = cause.infer(evidence_set, incident)
    result.cause         # "memory_leak" 또는 None
    result.reason        # cause가 None일 때 "원인 불명" | "신뢰도 부족"
    result.rejected      # [{"cause", "reason"}] — 평가 레코드의 refuted_causes

원인마다 ① refuting 코드가 있으면 제외 ② required가 하나라도 없으면 제외 ③ 원인별 추가 조건
④ 남은 후보는 supporting 매칭 수로 신뢰도를 매긴다 — 보강 하나당 per_supporting. 단 confidence.strong_prediction 의 코드(EV-17)는
   그 증거 data.value(예측 확률)가 min_probability 이상이면 weight 로 센다 (여러 장이면 가장 높은 확률 기준, 값이 없거나 숫자가 아니면 per_supporting).

(11/29) EV-12(구간 지연)는 data.callee 로 둘로 나눠 본다 — callee 가 장애 서비스 자신이면 "자기 구간"(이 서비스로 들어오는 길이 느림),
   다른 서비스거나 callee 가 없으면 "하위 구간"(이 서비스가 부르는 쪽이 느림). Knowledge(#41)의 EV-12s/EV-12d 와 같은 기준.
   원인 규칙의 ev12_segment: self | downstream 이 있으면 그 원인은 해당 구간의 EV-12 만 센다 (EV-13 도 callee 로 같은 쪽만).
   network_delay 는 self, downstream_dependency 는 downstream.
(12/02 #67) 원인 규칙의 refuting_ev12_segment: downstream | self 가 있으면 그 구간의 EV-12 가 하나라도 있을 때 그 원인을 제외한다 (_extra_reject).
   network_delay 는 downstream — 장애 서비스가 caller 인 하위 구간 EV-12(이 서비스가 부르는 쪽이 느림)가 있으면 자기 구간 지연은 하위 지연의 전파라
   들어오는 길의 네트워크 지연이 아니다. 이유 "하위 구간 EV-12 있음 (<svc> → <callee>) — 자기 구간 지연은 하위 지연의 전파 (downstream_dependency 쪽)".
   호출자가 1곳인 자기 구간 EV-12 의 보강은 evidence.check_single_caller 가 EV-13(basis single_caller) 으로 만들어 넣는다 — 규칙은 EV-13 코드만 본다 (fan_in 과 같은 자리, 한 번만).
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from rca.evidence import EvidenceSet
from rca.incidents import Incident

RULES_PATH = Path(__file__).resolve().parents[1] / "rules" / "cause_rules.yaml"


@dataclass
class Candidate:
    cause: str
    confidence: float
    supporting: list[str]          # 맞은 보강 증거 (EV-15는 사례 cause가 이 후보와 같을 때만)


@dataclass
class CauseResult:
    cause: str | None
    confidence: float | None
    reason: str | None = None
    candidates: list[Candidate] = field(default_factory=list)    # 신뢰도 높은 순
    rejected: list[dict] = field(default_factory=list)


def load_rules(path: Path = RULES_PATH) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _extra_reject(name: str, rule: dict, es: EvidenceSet, incident: Incident) -> str | None:
    """yaml의 required/refuting으로 표현 못 하는 조건 (cause_rules.yaml refuting_notes·주석 참고)."""
    if name == "deploy_regression":
        lead = timedelta(minutes=rule["max_deploy_lead_min"])
        times = [_parse(i.data.get("deployed_at")) for i in es.by_code("EV-14")]
        times = [t for t in times if t is not None]
        if times and all(incident.opened_at - t >= lead for t in times):
            return f"배포가 장애 {rule['max_deploy_lead_min']}분 이상 전 (EV-14 deployed_at)"
    if name == "resource_shortage":
        own, down = ev12_segments(es, incident)
        if down and not own:
            return f"병목이 하위 서비스 구간 (EV-12 callee={down[0].data.get('callee')})"
    if seg := rule.get("refuting_ev12_segment"):          # (12/02 #67) 그 구간의 EV-12 가 있으면 제외 — network_delay 는 downstream
        own, down = ev12_segments(es, incident)
        hit = down if seg == "downstream" else own
        if hit:
            callee = hit[0].data.get("callee") or "callee 없음"
            if seg == "downstream":
                return f"하위 구간 EV-12 있음 ({incident.service} → {callee}) — 자기 구간 지연은 하위 지연의 전파 (downstream_dependency 쪽)"
            return f"자기 구간 EV-12 있음 (callee={callee})"
    return None


def ev12_segments(es: EvidenceSet, incident: Incident) -> tuple[list, list]:
    """EV-12 를 (자기 구간, 하위 구간) 으로. data.callee 가 장애 서비스면 자기 구간, 다른 서비스거나 없으면 하위 구간."""
    own, down = [], []
    for item in es.by_code("EV-12"):
        (own if item.data.get("callee") == incident.service else down).append(item)
    return own, down


def _segment_codes(rule: dict, codes: set[str], es: EvidenceSet, incident: Incident) -> tuple[set[str], str | None]:
    """원인 규칙에 ev12_segment(self | downstream)가 있으면 그 구간이 아닌 EV-12·EV-13 은 없는 것으로 본 codes 와,
    그 때문에 EV-12 가 빠졌을 때의 이유(없으면 None)를 돌려준다. ev12_segment 가 없는 원인은 codes 그대로."""
    seg = rule.get("ev12_segment")
    if seg is None:
        return codes, None
    own, down = ev12_segments(es, incident)
    mine, why = (own, "EV-12 가 전부 하위 구간") if seg == "self" else (down, "EV-12 가 전부 자기 구간")
    out, reason = set(codes), None
    if not mine and "EV-12" in out:
        out.discard("EV-12")
        other = (down if seg == "self" else own)[0].data.get("callee")
        reason = f"{why} (callee={other})"
    if "EV-13" in out:                       # EV-13(전파)도 같은 쪽만 — callee 가 없으면(다른 에이전트가 준 것) 그대로 센다
        def same_side(item) -> bool:
            callee = item.data.get("callee")
            return callee is None or (callee == incident.service) == (seg == "self")
        if not any(same_side(i) for i in es.by_code("EV-13")):
            out.discard("EV-13")
    return out, reason


def _parse(ts) -> datetime | None:
    """ISO 문자열 → aware datetime. 시간대가 없으면(naive) UTC로 간주한다 — incident.opened_at(aware)과 빼기 위해."""
    if not isinstance(ts, str):
        return None
    try:
        t = datetime.fromisoformat(ts)
    except ValueError:
        return None
    return t if t.tzinfo is not None else t.replace(tzinfo=timezone.utc)


def _support_weight(code: str, es: EvidenceSet, conf: dict) -> float:
    """보강 증거 하나의 점수. strong_prediction 코드는 data.value(확률) 최대값이 min_probability 이상이면 weight, 아니면 per_supporting."""
    sp = conf.get("strong_prediction")
    if sp and code == sp["code"]:
        probs = [i.data.get("value") for i in es.by_code(code)]
        probs = [float(p) for p in probs if isinstance(p, (int, float)) and not isinstance(p, bool)]
        if probs and max(probs) >= sp["min_probability"]:
            return float(sp["weight"])
    return float(conf["per_supporting"])


def infer(es: EvidenceSet, incident: Incident, rules: dict | None = None) -> CauseResult:
    rules = rules or load_rules()
    conf = rules["confidence"]
    codes = es.codes()
    case_causes = {c.get("cause") for c in es.cases}
    candidates, rejected = [], []

    all_codes = es.codes()
    for name, rule in rules["causes"].items():
        codes, seg_why = _segment_codes(rule, all_codes, es, incident)     # ev12_segment 가 있는 원인은 그 구간의 EV-12·EV-13 만
        if hit := [c for c in rule["refuting"] if c in codes]:
            rejected.append({"cause": name, "reason": f"반증 {', '.join(hit)}"})
            continue
        if miss := [c for c in rule["required"] if c not in codes]:
            why = seg_why if seg_why and "EV-12" in miss else f"필수 {', '.join(miss)} 없음"
            rejected.append({"cause": name, "reason": why})
            continue
        if why := _extra_reject(name, rule, es, incident):
            rejected.append({"cause": name, "reason": why})
            continue
        # EV-15(Knowledge 사례)는 supporting에 있어도 코드만으로 세지 않는다 — 사례 cause가 이 후보와 같을 때만 1개
        support = [c for c in rule["supporting"] if c in codes and c != "EV-15"]
        if name in case_causes:
            support.append("EV-15")
        score = min(conf["base"] + sum(_support_weight(c, es, conf) for c in support), conf["cap"])
        score -= conf["per_silent_agent"] * len(es.silent_agents)
        candidates.append(Candidate(name, round(score, 4), support))

    candidates.sort(key=lambda c: -c.confidence)
    result = CauseResult(None, None, candidates=candidates, rejected=rejected)
    if not candidates:
        result.reason = "원인 불명"
        return result
    top = candidates[0]
    result.confidence = top.confidence
    if len(candidates) > 1 and round(top.confidence - candidates[1].confidence, 4) < conf["tie_margin"]:
        result.reason = "원인 불명"
    elif top.confidence < conf["min_to_act"]:
        result.reason = "신뢰도 부족"
    else:
        result.cause = top.cause
    return result
