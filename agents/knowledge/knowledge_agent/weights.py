"""하이브리드 검색 가중치 (agent.py·hybrid.py 가 같이 쓴다. 다른 모듈을 import 하지 않아 순환이 없다)."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Weights:
    """하이브리드 점수 가중치. 값과 근거는 eval/weights.json (eval/questions.json 개발셋 16문항에서 탐색, knowledge_agent.evaluate)."""

    case_similarity: float = 8.0   # 사례: 의미 유사도(0~1)에 곱해 단어·원인·서비스 점수에 더한다
    case_min: float = 0.5          # 사례: 단어·원인·서비스가 안 맞아도 이 이상 비슷하면 후보에 넣는다
    keyword: float = 1.0           # 런북: 단어 일치 비율(0~1)에 곱한다 (초기 0.5 → dev 탐색 1.0)
    cause_boost: float = 0.15      # 런북: 조각의 원인이 query 원인·1위 validated 사례 원인과 겹칠 때
    action_boost: float = 0.2      # 런북: 조각의 조치가 query 가 말한 조치와 겹칠 때
    runbook_min: float = 0.45      # 런북: 이 아래는 관련 없는 조각으로 보고 내지 않는다


# 탐색 전에 손으로 정한 시작값. 탐색의 출발점·동률 기준·weights.json 의 initial_weights 에 쓴다.
# Weights() 기본값은 탐색 결과로 바뀌므로 따로 고정해 둔다 (기본값을 기준으로 삼으면 다시 돌릴 때 이전 결과에 끌려간다).
INITIAL = Weights(case_similarity=8.0, case_min=0.5, keyword=0.5, cause_boost=0.15, action_boost=0.2, runbook_min=0.45)
