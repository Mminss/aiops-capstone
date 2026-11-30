"""안전 게이트 5단계. 순서대로 보고, 하나라도 막히면 거기서 멈춘다.

    d = gate.check(incident, cause_result, candidate, State(replicas=3, cpu_ratio=0.41))
    d.result      # "auto" | "require_approval" | "block" | "hold"
    d.gate, d.gate_name, d.reason     # 멈춘(또는 마지막) 게이트
    d.checks      # 게이트마다 {gate, name, result, reason}

1 단계 허용: 카탈로그 levels
2 영향 검토: Trace 도구가 없으므로 RCA 대체 규칙 — replicas·cpu_ratio 를 rules/policy.yaml impact_check 와 비교.
             (11/30) 어떤 값을 볼지는 조치별 카탈로그 actions.<id>.impact_check (없으면 둘 다). A3 는 [replicas] — cpu_ratio 는 안 본다
             (reason 에 "cpu_ratio 조건 제외"). 보는 값이 없으면 insufficient_data 로 보류 — 안 보는 값은 None 이어도 보류하지 않는다.
             **2차에 trace.check_action_impact 로 교체**
3 dry-run:  actuator.dry_run. ok None(kubectl 없음)은 경고로 통과
4 반복 제한: action_policy.yaml global_rules.repeat_limit 과 같은 규칙 — 같은 서비스·같은 조치 N분 안 n번째면 승인
5 정책:     action_policy.yaml global_rules 위에서부터 → actions.<id>.auto_if 전부 만족하면 auto, 아니면 defaults.otherwise.
            조건 키는 비교만 한다. 값은 catalog·incident·state 에서 온다. 모르는 값(stateless·schema_changed)은 state 에 없으면
            조건 불만족 → 승인 필요 쪽.
모든 판정은 data/gate_decisions.jsonl 에 한 줄씩 (incident_id, action_id, gate, result, reason, at).
승인 대기의 시작·승인·거절·시간 초과는 data/approvals.jsonl 에 한 줄씩 (record_approval — pipeline 이 부른다).
"""
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from rca import actuator
from rca.cause import CauseResult
from rca.incidents import Incident, iso
from rca.planner import ROOT, ActionCandidate, load_policy

ACTION_POLICY_PATH = ROOT / "rules" / "action_policy.yaml"
DATA_DIR = ROOT / "data"                      # planner.DATA_DIR 와 같은 곳. 테스트가 바꿔 끼운다
GATE_NAMES = {1: "level", 2: "impact", 3: "dry_run", 4: "repeat", 5: "policy"}
REPEAT_KEY = re.compile(r"same_action_same_service_within_(\d+)min_gte")
IMPACT_CHECKS = ("replicas", "cpu_ratio")                       # 게이트 2 가 볼 수 있는 값 (카탈로그 impact_check 의 허용 목록, planner 가 검사)
ASSUMED_FOR = {"replicas": "replicas", "cpu_limit_cores": "cpu_ratio"}   # state.assumed 항목 → 그 가정값이 들어가는 조건


@dataclass
class State:
    """게이트가 보는 현재 값. 파이프라인이 metric.get_series 등에서 만든다."""
    replicas: int | None = None
    cpu_ratio: float | None = None
    stateless: bool | None = None          # 모르면 None → 승인 필요 쪽
    schema_changed: bool | None = None     # 모르면 None → 승인 필요 쪽
    kill_switch_on: bool = False
    source: str | None = None              # 값을 어디서 가져왔는지 (기록용)
    assumed: list[str] = field(default_factory=list)   # policy.yaml 가정값으로 채운 것 ("replicas", "cpu_limit_cores") → reason 에 표시


@dataclass
class GateDecision:
    action_id: str
    result: str
    gate: int
    gate_name: str
    reason: str
    checks: list[dict] = field(default_factory=list)
    dry_run: dict | None = None

    def view(self) -> dict:
        return {"action_id": self.action_id, "result": self.result, "gate": self.gate, "gate_name": self.gate_name,
                "reason": self.reason, "checks": self.checks, "dry_run": self.dry_run}


def load_action_policy(path: Path = ACTION_POLICY_PATH) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


# ---- 반복 제한용 시도 기록 (메모리) ----
_attempts: list[tuple[str, str, datetime]] = []


def record_attempt(service: str, action_id: str, now: datetime | None = None):
    _attempts.append((service, action_id, now or datetime.now(timezone.utc)))


def reset():
    _attempts.clear()


def recent_attempts(service: str, action_id: str, minutes: int, now: datetime) -> int:
    cutoff = now - timedelta(minutes=minutes)
    return sum(1 for s, a, t in _attempts if s == service and a == action_id and t >= cutoff)


def repeat_rule(ap: dict) -> tuple[int, int]:
    """global_rules 의 repeat_limit 에서 (분, 횟수). 없으면 (10, 3)이 아니라 오류 — 값은 파일에 있어야 한다."""
    for rule in ap.get("global_rules") or []:
        for key, want in (rule.get("if") or {}).items():
            if m := REPEAT_KEY.fullmatch(key):
                return int(m.group(1)), int(want)
    raise ValueError("action_policy.yaml global_rules 에 same_action_same_service_within_<N>min_gte 규칙이 없음")


# ---- 정책 조건 비교 ----
def _satisfied(key: str, want, incident: Incident, result: CauseResult, cand: ActionCandidate, state: State,
               attempt_no: int, now: datetime) -> bool:
    """조건 하나를 현재 값과 비교만 한다. 판단은 하지 않는다."""
    if key == "kill_switch_on":
        return bool(state.kill_switch_on) == bool(want)
    if key == "level_in_catalog_levels":
        return (incident.level in cand.levels) == bool(want)
    if key == "level":
        return incident.level == want
    if key == "level_gte":
        return incident.level >= want
    if key == "reversible":
        return cand.reversible == want
    if key == "min_confidence":
        return (result.confidence or 0) >= want
    if key == "replicas_gte":
        return state.replicas is not None and state.replicas >= want
    if key == "stateless":
        return state.stateless is not None and state.stateless == want
    if key == "schema_changed":
        return state.schema_changed is not None and state.schema_changed == want
    if REPEAT_KEY.fullmatch(key):
        return attempt_no >= want
    raise ValueError(f"action_policy.yaml 모르는 조건 키 '{key}'")


STATE_KEYS = {"stateless": "stateless", "schema_changed": "schema_changed", "replicas_gte": "replicas"}  # 조건 키 → State 필드


def _why_failed(key: str, want, state: State) -> str:
    """불만족 이유 한 조각. state 에 값이 없어서 못 비교한 것은 '알 수 없음'으로 구분한다."""
    if key in STATE_KEYS and getattr(state, STATE_KEYS[key]) is None:
        return f"{key} 알 수 없음(state에 없음)"
    return f"{key}={want}"


def _policy(ap: dict, incident, result, cand, state, attempt_no, now) -> tuple[str, str]:
    args = (incident, result, cand, state, attempt_no, now)
    for rule in ap.get("global_rules") or []:
        if all(_satisfied(k, v, *args) for k, v in (rule.get("if") or {}).items()):
            return rule["then"], f"global_rules.{rule['name']}"
    otherwise = ap["defaults"]["otherwise"]
    spec = (ap.get("actions") or {}).get(cand.action_id)
    if spec is None:
        return otherwise, f"actions.{cand.action_id} 없음 → defaults.otherwise"
    if "always" in spec:
        return spec["always"], f"actions.{cand.action_id}.always"
    failed = [_why_failed(k, v, state) for k, v in (spec.get("auto_if") or {}).items() if not _satisfied(k, v, *args)]
    if failed:
        return otherwise, f"auto_if 불만족: {', '.join(failed)}"
    return "auto", f"auto_if 전부 만족: {', '.join(f'{k}={v}' for k, v in spec['auto_if'].items())}"


# ---- 게이트 ----
def check(incident: Incident, result: CauseResult, cand: ActionCandidate, state: State, now: datetime | None = None,
          target: dict | None = None, data_dir: Path | None = None, action_policy: dict | None = None,
          policy: dict | None = None) -> GateDecision:
    now = now or datetime.now(timezone.utc)
    ap = action_policy or load_action_policy()
    pol = policy or load_policy()
    checks: list[dict] = []
    dry = None

    def passed(gate: int, reason: str):
        checks.append({"gate": gate, "name": GATE_NAMES[gate], "result": "pass", "reason": reason})

    def stop(gate: int, res: str, reason: str) -> GateDecision:
        checks.append({"gate": gate, "name": GATE_NAMES[gate], "result": res, "reason": reason})
        d = GateDecision(cand.action_id, res, gate, GATE_NAMES[gate], reason, checks, dry)
        _record(incident.incident_id, d, now, Path(data_dir or DATA_DIR))
        return d

    # 1 단계 허용 (planner 에서 걸렀지만 다시)
    if incident.level not in cand.levels:
        return stop(1, "block", f"levels {cand.levels}에 {incident.level} 없음")
    passed(1, f"levels {cand.levels}에 {incident.level} 있음")

    # 2 영향 검토 — RCA 대체 규칙. 2차에 trace.check_action_impact 로 교체
    #   (11/30) 보는 값은 조치별 — 카탈로그 impact_check (기본 replicas·cpu_ratio 둘 다). A3(메모리 한도 상향)는 replicas 만:
    #   cpu_ratio 조건은 남은 파드가 부하를 떠안는 조치(스케일·재시작)를 위한 것이라, OOM 뒤 JVM 재시작으로 CPU 가 높은 A3 에는 맞지 않는다
    ic = pol["impact_check"]
    wanted = cand.impact_check
    missing = {k: getattr(state, k) for k in wanted if getattr(state, k) is None}
    if missing:
        return stop(2, "hold", "insufficient_data: " + " ".join(f"{k}={v}" for k, v in missing.items()))
    parts, ok = [], True
    if "replicas" in wanted:
        parts.append(f"replicas {state.replicas} ≥ {ic['min_replicas']}")
        ok = ok and state.replicas >= ic["min_replicas"]
    if "cpu_ratio" in wanted:
        parts.append(f"cpu_ratio {state.cpu_ratio:.2f} < {ic['max_cpu_ratio']}")
        ok = ok and state.cpu_ratio < ic["max_cpu_ratio"]
    assumed = [a for a in state.assumed if ASSUMED_FOR.get(a) in wanted]      # 안 보는 값의 가정값은 표시하지 않는다
    cond = ", ".join(parts) + (" (가정값)" if assumed else "")
    skipped = [k for k in IMPACT_CHECKS if k not in wanted]
    cond += "".join(f", {k} 조건 제외" for k in skipped) + (f" ({cand.action_id} impact_check)" if skipped else "")
    if not ok:
        return stop(2, "hold", f"대체 규칙 불만족: {cond}")
    passed(2, f"대체 규칙 만족: {cond}")

    # 3 dry-run
    dry = actuator.dry_run(cand, target or {"name": incident.service})
    why = dry.get("reason", dry["output"])          # 한 줄 요약. 원문 전체는 dry["output"] 에
    if dry["ok"] is False:
        return stop(3, "block", f"dry-run 실패: {why}")
    passed(3, "dry-run ok" if dry["ok"] else f"경고로 통과 ({why})")

    # 4 반복 제한
    minutes, limit = repeat_rule(ap)
    attempt_no = recent_attempts(incident.service, cand.action_id, minutes, now) + 1    # 이번이 n번째
    if attempt_no >= limit:
        return stop(4, "require_approval", f"같은 서비스·같은 조치 {minutes}분 안 {attempt_no}번째 (≥ {limit})")
    passed(4, f"{minutes}분 안 {attempt_no}번째 (< {limit})")

    # 5 정책
    res, reason = _policy(ap, incident, result, cand, state, attempt_no, now)
    return stop(5, res, reason)


def _record(incident_id: str, d: GateDecision, now: datetime, data_dir: Path):
    data_dir.mkdir(parents=True, exist_ok=True)
    with (data_dir / "gate_decisions.jsonl").open("a", encoding="utf-8") as f:
        for c in d.checks:
            f.write(json.dumps({"incident_id": incident_id, "action_id": d.action_id, "gate": c["gate"],
                                "gate_name": c["name"], "result": c["result"], "reason": c["reason"],
                                "at": iso(now)}, ensure_ascii=False) + "\n")


APPROVAL_EVENTS = ("requested", "approve", "reject", "timeout")


def record_approval(incident_id: str, action_id: str, event: str, approver: str | None = None, note: str | None = None,
                    gate: int | None = None, reason: str | None = None, expires_at: str | None = None,
                    now: datetime | None = None, data_dir: Path | None = None) -> dict:
    """승인 대기 한 사건을 data/approvals.jsonl 에 한 줄로. event ∈ requested(대기 시작) · approve · reject · timeout.
    requested 줄에는 gate·reason·expires_at, approve·reject 줄에는 approver·note 가 들어간다 (없는 칸은 null)."""
    if event not in APPROVAL_EVENTS:
        raise ValueError(f"approval event must be one of {APPROVAL_EVENTS}, got {event!r}")
    line = {"incident_id": incident_id, "action_id": action_id, "event": event, "approver": approver, "note": note,
            "gate": gate, "reason": reason, "expires_at": expires_at, "at": iso(now or datetime.now(timezone.utc))}
    d = Path(data_dir or DATA_DIR)
    d.mkdir(parents=True, exist_ok=True)
    with (d / "approvals.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(line, ensure_ascii=False) + "\n")
    return line
