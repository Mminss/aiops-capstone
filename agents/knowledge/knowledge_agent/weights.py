"""하이브리드 검색 가중치 (agent.py·hybrid.py 가 같이 쓴다. 다른 모듈을 import 하지 않아 순환이 없다)."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Weights:
    """하이브리드 점수 가중치. 값과 근거는 eval/weights.json (questions.json + rca_queries.json 개발셋에서 탐색, knowledge_agent.evaluate)."""

    evidence: float = 9.0          # 사례: 증거 종류 겹침(0~1, query.evidence_overlap)에 곱한다 (초기 6 → dev 탐색 9)
    service: float = 3.5           # 사례: 같은 서비스 (초기 5 → 3.5)
    case_similarity: float = 4.0   # 사례: 의미 유사도(0~1)에 곱해 더한다 (초기 8 → 4)
    case_min: float = 0.5          # 사례: 단어·증거 종류·서비스가 안 맞아도 이 이상 비슷하면 후보에 넣는다
    keyword: float = 0.5           # 런북: 단어 일치 비율(0~1)에 곱한다 (EV 가점을 넣어도 시작값 아래로 내리지 않음)
    evidence_boost: float = 0.5    # 런북: 증거 종류 적합도(0~1, hybrid.document_fit)에 곱한다. 보조 신호라 벡터보다 작게 (상한 0.5)
    action_boost: float = 0.2      # 런북: 조각의 조치가 query 가 말한 조치와 겹칠 때
    runbook_min: float = 0.45      # 런북: 이 아래는 관련 없는 조각으로 보고 내지 않는다


# 탐색 전에 손으로 정한 시작값. 탐색의 출발점·동률 기준·weights.json 의 initial_weights 에 쓴다.
# Weights() 기본값은 탐색 결과로 바뀌므로 따로 고정해 둔다 (기본값을 기준으로 삼으면 다시 돌릴 때 이전 결과에 끌려간다).
INITIAL = Weights(evidence=6.0, service=5.0, case_similarity=8.0, case_min=0.5, keyword=0.5,
                  evidence_boost=0.5, action_boost=0.2, runbook_min=0.45)
