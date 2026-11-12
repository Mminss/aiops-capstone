"""레포 루트에서 `python -m pytest agents/rca`, agents/rca 에서 `pytest` 둘 다 되게.
rca·tests 는 agents/rca 기준, common 은 레포 루트 기준으로 import 한다."""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
for p in (HERE, HERE.parents[1]):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))
