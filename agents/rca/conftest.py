"""레포 루트에서 `python -m pytest agents/rca`, agents/rca 에서 `pytest` 둘 다 되게.
rca·tests 는 agents/rca 기준, common 은 레포 루트 기준으로 import 한다."""
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
for p in (HERE, HERE.parents[1]):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))


@pytest.fixture(autouse=True)
def isolated_data_and_no_kubectl(tmp_path, monkeypatch):
    """테스트는 data/ 를 건드리지 않고(tmp_path), kubectl 이 깔린 PC 에서도 dry-run 은 '없음'(None) 으로 본다."""
    from rca import actuator, gate, planner
    monkeypatch.setattr(planner, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(gate, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(planner, "_default", None)
    monkeypatch.setattr(actuator.shutil, "which", lambda name: None)
    monkeypatch.delenv("RCA_EXECUTE", raising=False)
    monkeypatch.delenv("RCA_KILL_SWITCH", raising=False)
    gate.reset()
