"""조치 후보 순서. 점수표(원인 9 × 단계 5 = 45칸, 칸마다 {action_id: score} — 조치 없는 원인 network_delay 는 빈 칸)에서 그 칸의 조치를 점수순으로 낸다.

    p = planner.plan("memory_leak", 2)
    p.candidates             # [ActionCandidate(A11, 1.0), ActionCandidate(A3, 0.6)]  — 점수 높은 순
    p.excluded               # [{"action_id": "A7", "reason": "levels [3, 4]에 2 없음"}]
    planner.update("memory_leak", 2, "A11", reward=-1.0)    # score = (1-α)·score + α·reward. 이번 주엔 부르는 코드 없음

기준값은 코드에 두지 않는다 — 순서·levels·implemented_first는 rules/action_catalog.yaml,
α·초기 점수는 rules/policy.yaml(없으면 기본값으로 만든다). 점수표는 data/scoreboard.json에 저장/로드하고
(없으면 초기화), 갱신 이력은 data/score_history.jsonl에 한 줄씩 남긴다.
"""
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import yaml

from rca.incidents import iso

ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = ROOT / "rules" / "action_catalog.yaml"
POLICY_PATH = ROOT / "rules" / "policy.yaml"
DATA_DIR = ROOT / "data"
LEVELS = range(5)                       # 0~4
IMPACT_CHECK_DEFAULT = ("replicas", "cpu_ratio")    # 게이트 2 가 보는 값의 기본 (gate.IMPACT_CHECKS 와 같음 — gate 가 planner 를 import 하므로 여기 둔다)

DEFAULT_POLICY = {"alpha": 0.3, "cooldown_s": 300, "approval": {"mode": "recommend", "wait_s": 600},
                  "verification_timeout_s": 180, "scoreboard_init": {"top": 1.0, "step": 0.2}}
POLICY_TEMPLATE = """\
# RCA 학습·대기 파라미터 (planner.py · pipeline.py가 읽는다). 값은 실험으로 조정.
alpha: {alpha}              # 점수 갱신 비율: score = (1-α)·score + α·reward
cooldown_s: {cooldown_s}         # 같은 서비스에 다음 조치를 내기 전 기다리는 시간
approval:               # 승인 대기: mode recommend(추천만, auto 후보 없을 때만 대기) | wait(첫 require_approval 에서 대기). 환경변수 RCA_APPROVAL_MODE 가 우선
  mode: {mode}
  wait_s: {wait_s}           # 사람 승인을 기다리는 최대 시간
verification_timeout_s: {verification_timeout_s}   # 검증 카드를 기다리는 최대 시간
scoreboard_init:        # 점수표 초기값: main_actions 순서대로 top, top-step, top-2·step …
  top: {top}
  step: {step}
"""


@dataclass
class ActionCandidate:
    action_id: str
    score: float
    spec: dict = field(default_factory=dict, repr=False)    # action_catalog.yaml actions.<id> 그대로

    @property
    def name(self) -> str | None:
        return self.spec.get("name")

    @property
    def levels(self) -> list[int]:
        return list(self.spec.get("levels") or [])

    @property
    def reversible(self) -> bool | None:
        return self.spec.get("reversible")

    @property
    def execute(self) -> str | None:
        return self.spec.get("execute")

    @property
    def dry_run_template(self) -> str | None:
        """카탈로그 dry_run — 게이트 3에 돌릴 명령(--dry-run=server 포함). 없으면 execute + --dry-run=server 를 쓴다."""
        return self.spec.get("dry_run")

    @property
    def rollback_cmd(self) -> str | None:
        """카탈로그 rollback_cmd — 검증 outcome −1 때 돌릴 명령 템플릿. 없으면 자동 롤백 없음 (escalated)."""
        return self.spec.get("rollback_cmd")

    @property
    def cost(self) -> float:
        """카탈로그 cost (0~1) — 보상 공식의 C_res. 없으면 0."""
        return float(self.spec.get("cost") or 0.0)

    @property
    def disruption(self) -> float:
        """카탈로그 disruption (0~1) — 보상 공식의 I_dis 기본값. 없으면 0."""
        return float(self.spec.get("disruption") or 0.0)

    @property
    def parameters(self) -> dict:
        """start_verification 에 보낼 {이름: "<자리>"} 템플릿 (카탈로그 parameters). 없으면 {}."""
        return dict(self.spec.get("parameters") or {})

    @property
    def rollout_wait(self) -> bool:
        """(12/01, #62) 실제 적용 뒤 `kubectl rollout status` 로 롤아웃 완료를 기다린 다음 검증을 시작하는 조치 — 카탈로그 rollout_wait. 없으면 False."""
        return bool(self.spec.get("rollout_wait"))

    @property
    def impact_check(self) -> list[str]:
        """(11/30) 게이트 2 영향 검토가 볼 값 — 카탈로그 impact_check, 없으면 IMPACT_CHECK_DEFAULT(replicas·cpu_ratio 둘 다).
        모르는 이름이 있으면 ValueError (추측하지 않는다)."""
        raw = self.spec.get("impact_check")
        wanted = list(IMPACT_CHECK_DEFAULT) if raw is None else list(raw)
        unknown = [k for k in wanted if k not in IMPACT_CHECK_DEFAULT]
        if unknown:
            raise ValueError(f"action_catalog.yaml actions.{self.action_id}.impact_check 모르는 값 {unknown} (가능: {list(IMPACT_CHECK_DEFAULT)})")
        return wanted

    def view(self) -> dict:
        return {"action_id": self.action_id, "name": self.name, "score": self.score}


EXCLUDED_LEVEL = "level"                   # 카탈로그 levels 에 현재 단계가 없음 — 단계가 오르면 후보가 될 수 있다
EXCLUDED_UNIMPLEMENTED = "unimplemented"   # implemented_first 에 없거나 actions 에 상세가 없음 — 단계가 올라도 후보가 안 된다


@dataclass
class Plan:
    cause: str
    level: int
    candidates: list[ActionCandidate] = field(default_factory=list)    # 점수 높은 순, 제외된 것 빼고
    excluded: list[dict] = field(default_factory=list)                 # [{"action_id", "reason", "kind": EXCLUDED_LEVEL | EXCLUDED_UNIMPLEMENTED}]

    def ids(self) -> list[str]:
        return [c.action_id for c in self.candidates]

    def excluded_ids(self, kind: str) -> list[str]:
        """kind(EXCLUDED_LEVEL·EXCLUDED_UNIMPLEMENTED) 로 제외된 action_id 들 (점수 순)."""
        return [e["action_id"] for e in self.excluded if e.get("kind") == kind]


def load_catalog(path: Path = CATALOG_PATH) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def load_policy(path: Path = POLICY_PATH) -> dict:
    """rules/policy.yaml. 없으면 기본값으로 만든다. 빠진 키는 기본값으로 채운다."""
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(POLICY_TEMPLATE.format(**DEFAULT_POLICY, **DEFAULT_POLICY["scoreboard_init"],
                                               **DEFAULT_POLICY["approval"]), encoding="utf-8")
    loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    policy = {**DEFAULT_POLICY, **loaded}
    policy["scoreboard_init"] = {**DEFAULT_POLICY["scoreboard_init"], **(loaded.get("scoreboard_init") or {})}
    approval = {**DEFAULT_POLICY["approval"], **(loaded.get("approval") or {})}
    if "wait_s" not in (loaded.get("approval") or {}) and loaded.get("approval_wait_s") is not None:
        approval["wait_s"] = loaded["approval_wait_s"]          # 옛 키 (approval 절로 옮기기 전 파일)
    policy["approval"] = approval
    return policy


class Planner:
    def __init__(self, data_dir: Path | None = None, catalog_path: Path = CATALOG_PATH,
                 policy_path: Path = POLICY_PATH):
        self.catalog = load_catalog(catalog_path)
        self.policy = load_policy(policy_path)
        self.data_dir = Path(data_dir or DATA_DIR)      # 호출 시점의 모듈 DATA_DIR (테스트가 바꿔 끼운다)
        self.board_path = self.data_dir / "scoreboard.json"
        self.history_path = self.data_dir / "score_history.jsonl"
        self.board: dict[str, dict[str, dict[str, float]]] = self._load_or_init()

    # ---- 점수표 ----
    def _initial(self) -> dict:
        init = self.policy["scoreboard_init"]
        board = {}
        for cause, spec in self.catalog["causes"].items():
            cell = {a: round(max(0.0, init["top"] - init["step"] * i), 4)
                    for i, a in enumerate(spec["main_actions"])}
            board[cause] = {str(lvl): dict(cell) for lvl in LEVELS}
        return board

    def _load_or_init(self) -> dict:
        board = self._initial()
        if self.board_path.exists():
            saved = json.loads(self.board_path.read_text(encoding="utf-8"))
            for cause, levels in saved.items():                   # 저장된 값으로 덮어쓰기 (카탈로그에 없는 칸은 버림)
                for lvl, cell in levels.items():
                    if cause in board and lvl in board[cause]:
                        board[cause][lvl].update(cell)
        else:
            self._save(board)
        return board

    def _save(self, board: dict | None = None):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.board_path.write_text(json.dumps(board or self.board, ensure_ascii=False, indent=1), encoding="utf-8")

    def cell(self, cause: str, level: int) -> dict[str, float]:
        if cause not in self.board:
            raise ValueError(f"unknown cause '{cause}' (action_catalog.yaml causes)")
        if level not in LEVELS:
            raise ValueError(f"level must be in {list(LEVELS)}, got {level}")
        return self.board[cause][str(level)]

    # ---- 후보 ----
    def plan(self, cause: str, level: int) -> Plan:
        """그 칸의 조치를 점수순으로. implemented_first에 없거나 카탈로그 levels에 현재 단계가 없으면 제외(이유 기록).
        제외 항목의 kind: 구현이 없어서(EXCLUDED_UNIMPLEMENTED — 단계가 올라도 후보가 안 됨) / 단계 때문에(EXCLUDED_LEVEL)."""
        plan = Plan(cause, level)
        implemented = set(self.catalog.get("implemented_first") or [])
        actions = self.catalog["actions"]
        for action_id, score in sorted(self.cell(cause, level).items(), key=lambda kv: -kv[1]):
            spec = actions.get(action_id)
            if action_id not in implemented:
                plan.excluded.append({"action_id": action_id, "reason": "implemented_first에 없음 (1차 구현 밖)", "kind": EXCLUDED_UNIMPLEMENTED})
            elif spec is None:
                plan.excluded.append({"action_id": action_id, "reason": "action_catalog.yaml actions에 상세 없음", "kind": EXCLUDED_UNIMPLEMENTED})
            elif level not in (spec.get("levels") or []):
                plan.excluded.append({"action_id": action_id, "reason": f"levels {spec.get('levels')}에 {level} 없음", "kind": EXCLUDED_LEVEL})
            else:
                plan.candidates.append(ActionCandidate(action_id, score, spec))
        return plan

    def candidate(self, action_id: str, score: float = 0.0) -> ActionCandidate | None:
        """카탈로그 actions.<id> 로 ActionCandidate 하나 (보상 계산 등 점수표 밖에서 조치 속성이 필요할 때). 없으면 None."""
        spec = self.catalog["actions"].get(action_id)
        return ActionCandidate(action_id, score, spec) if spec is not None else None

    # ---- 학습 ----
    def update(self, cause: str, level: int, action_id: str, reward: float, now: datetime | None = None) -> float:
        """score = (1-α)·score + α·reward. 저장하고 이력에 한 줄. 새 점수를 돌려준다."""
        cell = self.cell(cause, level)
        if action_id not in cell:
            raise ValueError(f"'{action_id}' is not a main action of {cause}")
        alpha = self.policy["alpha"]
        before = cell[action_id]
        after = round((1 - alpha) * before + alpha * reward, 4)
        cell[action_id] = after
        self._save()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        with self.history_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": iso(now or datetime.now(timezone.utc)), "cause": cause, "level": level,
                                "action_id": action_id, "reward": reward, "alpha": alpha,
                                "before": before, "after": after}, ensure_ascii=False) + "\n")
        return after


_default: Planner | None = None


def default() -> Planner:
    """서버가 쓰는 하나. 처음 부를 때 data/scoreboard.json을 읽는다(없으면 만든다)."""
    global _default
    if _default is None:
        _default = Planner()
    return _default


def plan(cause: str, level: int) -> Plan:
    return default().plan(cause, level)


def update(cause: str, level: int, action_id: str, reward: float) -> float:
    return default().update(cause, level, action_id, reward)


def candidate(action_id: str, score: float = 0.0) -> ActionCandidate | None:
    return default().candidate(action_id, score)
