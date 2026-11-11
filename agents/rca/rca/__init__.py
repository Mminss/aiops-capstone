import sys
from pathlib import Path

# 봉투는 레포 루트의 common/envelope.py. agents/rca 에서 `python -m rca.server`로 띄워도 찾게.
_ROOT = str(Path(__file__).resolve().parents[3])
if _ROOT not in sys.path:
    sys.path.append(_ROOT)
