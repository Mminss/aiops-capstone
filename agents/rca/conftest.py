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
    from rca import actuator, gate, incidents, planner
    monkeypatch.setattr(planner, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(gate, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(incidents, "DATA_DIR", tmp_path / "data")    # INC 번호 파일(incident_seq.json)도 tmp_path 에
    monkeypatch.setattr(planner, "_default", None)
    monkeypatch.setattr(actuator.shutil, "which", lambda name: None)
    monkeypatch.setenv("RCA_LOG_FILE", str(tmp_path / "rca.log"))     # say() 의 파일 로그도 data/rca.log 가 아니라 tmp_path 로
    monkeypatch.delenv("RCA_EXECUTE", raising=False)
    monkeypatch.delenv("RCA_KUBE_CONTEXT", raising=False)       # (#59) 실제 실행 테스트는 RCA_EXECUTE=1 과 함께 setenv — 없으면 실행·롤백 거부
    monkeypatch.delenv("RCA_KILL_SWITCH", raising=False)
    monkeypatch.delenv("RCA_APPROVAL_MODE", raising=False)      # 승인 모드는 policy.yaml 기본(recommend). wait 는 테스트가 setenv
    for name in ("RCA_NAMESPACE", "RCA_HOST", "RCA_PORT"):        # 공용 서버 env.sh 가 내보내는 값 — 테스트는 기본값(-n default, 127.0.0.1:8105) 가정
        monkeypatch.delenv(name, raising=False)
    for name in ("RCA_LLM_PROVIDER", "RCA_LLM_API_KEY", "RCA_LLM_MODEL", "RCA_LLM_TIMEOUT_S"):   # LLM 은 기본 none — 테스트가 setenv
        monkeypatch.delenv(name, raising=False)
    from rca import llm
    monkeypatch.setattr(llm, "_transport", None)
    gate.reset()


@pytest.fixture
def wait_mode(monkeypatch):
    """승인 모드 wait — 첫 require_approval 에서 승인 대기. 환경변수 RCA_APPROVAL_MODE 가 policy.yaml approval.mode 보다 우선."""
    monkeypatch.setenv("RCA_APPROVAL_MODE", "wait")
