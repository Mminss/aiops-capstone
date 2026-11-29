"""조치 후보 순서. 기준값은 rules/action_catalog.yaml·rules/policy.yaml에서 읽어 비교한다. 점수표는 tmp_path에."""
import json

import pytest
import yaml

from rca import planner
from rca.planner import Planner

CATALOG = planner.load_catalog()
POLICY = planner.load_policy()


@pytest.fixture
def p(tmp_path):
    return Planner(data_dir=tmp_path / "data", policy_path=tmp_path / "policy.yaml")


def test_initial_scores_follow_main_actions_order(p):
    init = POLICY["scoreboard_init"]
    expect = {a: round(init["top"] - init["step"] * i, 4)
              for i, a in enumerate(CATALOG["causes"]["memory_leak"]["main_actions"])}
    assert p.cell("memory_leak", 2) == expect == {"A11": 1.0, "A7": 0.8, "A3": 0.6}
    assert len(p.board) == len(CATALOG["causes"]) == 9      # 11/29 network_delay 추가
    assert p.cell("network_delay", 2) == {} and p.plan("network_delay", 2).candidates == [] == p.plan("network_delay", 2).excluded   # 조치 없는 원인
    assert all(len(levels) == 5 for levels in p.board.values())
    assert p.board_path.exists()                      # 없으면 초기화해서 저장


def test_plan_memory_leak_level2(p):
    plan = p.plan("memory_leak", 2)
    assert plan.ids() == ["A11", "A3"]                # A7은 levels [3, 4]라 제외
    assert plan.candidates[0].name == "rollback" and plan.candidates[0].reversible is True
    assert plan.excluded == [{"action_id": "A7", "reason": f"levels {CATALOG['actions']['A7']['levels']}에 2 없음", "kind": "level"}]


def test_plan_memory_leak_level3_includes_a7(p):
    assert p.plan("memory_leak", 3).ids() == ["A11", "A7", "A3"]


def test_plan_excludes_actions_outside_implemented_first(p):
    plan = p.plan("resource_shortage", 2)
    assert plan.ids() == ["A1"]
    assert {e["action_id"] for e in plan.excluded} == {"A2", "A4"}
    assert all("implemented_first" in e["reason"] for e in plan.excluded)


def test_plan_level0_has_no_candidates(p):
    plan = p.plan("memory_leak", 0)
    assert plan.ids() == [] and len(plan.excluded) == 3


def test_update_reorders_and_persists(p, tmp_path):
    alpha = p.policy["alpha"]
    after = p.update("memory_leak", 2, "A11", reward=-1.0)
    assert after == round((1 - alpha) * 1.0 + alpha * -1.0, 4) == 0.4
    assert p.plan("memory_leak", 2).ids() == ["A3", "A11"]
    assert p.plan("memory_leak", 3).ids() == ["A11", "A7", "A3"]      # 다른 칸은 그대로

    again = Planner(data_dir=tmp_path / "data", policy_path=tmp_path / "policy.yaml")   # 파일에서 다시 읽기
    assert again.cell("memory_leak", 2)["A11"] == 0.4
    assert again.plan("memory_leak", 2).ids() == ["A3", "A11"]

    lines = [json.loads(l) for l in p.history_path.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 1
    assert lines[0] | {"at": None} == {"at": None, "cause": "memory_leak", "level": 2, "action_id": "A11",
                                       "reward": -1.0, "alpha": alpha, "before": 1.0, "after": 0.4}


def test_policy_file_created_with_defaults(tmp_path):
    path = tmp_path / "policy.yaml"
    assert not path.exists()
    p = Planner(data_dir=tmp_path / "data", policy_path=path)
    assert path.exists()
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert saved["alpha"] == 0.3 and saved["cooldown_s"] == 300 and saved["approval"] == {"mode": "recommend", "wait_s": 600}
    assert p.policy["alpha"] == 0.3


def test_alpha_is_read_from_policy_file(tmp_path):
    path = tmp_path / "policy.yaml"
    path.write_text("alpha: 0.5\n", encoding="utf-8")
    p = Planner(data_dir=tmp_path / "data", policy_path=path)
    assert p.policy["cooldown_s"] == 300                  # 빠진 키는 기본값
    assert p.update("memory_leak", 2, "A11", reward=0.0) == 0.5


def test_unknown_cause_or_action_raises(p):
    with pytest.raises(ValueError):
        p.plan("sunspots", 2)
    with pytest.raises(ValueError):
        p.plan("memory_leak", 5)
    with pytest.raises(ValueError):
        p.update("memory_leak", 2, "A1", reward=1.0)      # A1은 memory_leak의 main_actions가 아님


def test_repo_policy_file_matches_defaults():
    """rules/policy.yaml이 레포에 있고 PROMPT 값과 같다."""
    assert planner.POLICY_PATH.exists()
    assert POLICY["alpha"] == 0.3 and POLICY["cooldown_s"] == 300 and POLICY["approval"] == {"mode": "recommend", "wait_s": 600}
    assert "approval_wait_s" not in POLICY                       # 옛 키는 approval.wait_s 로 옮겼다


def test_legacy_approval_wait_s_key_is_still_read(tmp_path):
    """approval 절로 옮기기 전 파일(approval_wait_s 만 있음)도 읽힌다. 둘 다 있으면 approval.wait_s 가 이긴다."""
    old = tmp_path / "old.yaml"
    old.write_text("alpha: 0.3\napproval_wait_s: 42\n", encoding="utf-8")
    assert planner.load_policy(old)["approval"] == {"mode": "recommend", "wait_s": 42}
    both = tmp_path / "both.yaml"
    both.write_text("approval_wait_s: 42\napproval:\n  mode: wait\n  wait_s: 7\n", encoding="utf-8")
    assert planner.load_policy(both)["approval"] == {"mode": "wait", "wait_s": 7}
    only_mode = tmp_path / "mode.yaml"
    only_mode.write_text("approval:\n  mode: wait\n", encoding="utf-8")
    assert planner.load_policy(only_mode)["approval"] == {"mode": "wait", "wait_s": 600}


# ---- (11/29) 제외 종류: 단계 때문에(level) / 구현이 없어(unimplemented) — pipeline 이 "조치 가능 단계 대기"냐 "자동 조치 없음" 이냐를 가른다 ----
def test_excluded_entries_carry_kind(p):
    plan = p.plan("downstream_dependency", 2)
    assert plan.ids() == [] and plan.excluded_ids(planner.EXCLUDED_UNIMPLEMENTED) == ["A15", "A17", "A16"]
    assert plan.excluded_ids(planner.EXCLUDED_LEVEL) == []
    assert all(e["kind"] == "unimplemented" and "implemented_first" in e["reason"] for e in plan.excluded)
    leak = p.plan("memory_leak", 1)
    assert leak.ids() == ["A3"] and leak.excluded_ids(planner.EXCLUDED_LEVEL) == ["A11", "A7"]
    assert leak.excluded_ids(planner.EXCLUDED_UNIMPLEMENTED) == []
    mixed = p.plan("resource_shortage", 4)                 # A1 은 levels [1, 2, 3] 밖, A2·A4 는 미구현
    assert mixed.excluded_ids(planner.EXCLUDED_LEVEL) == ["A1"] and mixed.excluded_ids(planner.EXCLUDED_UNIMPLEMENTED) == ["A2", "A4"]
    assert (planner.EXCLUDED_LEVEL, planner.EXCLUDED_UNIMPLEMENTED) == ("level", "unimplemented")
