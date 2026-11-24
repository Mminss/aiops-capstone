"""하이브리드 검색 (구현 8단계): 구조화 조건 검색 + 벡터 유사도.

search_cases 가 쓰는 두 가지:
1. 사례 의미 유사도: 과거 사례 문장(증상·원인·정리 자료)을 임베딩해 두고 query 와의 코사인 유사도를 준다.
   agent.py 가 기존 단어·원인·서비스 점수에 더한다 → 표현이 달라도(한국어 query ↔ 영어 증상) 사례에 닿는다.
2. 런북 조각: 벡터 유사도 + 단어 일치 + 메타데이터 가점으로 다시 매겨 문서마다 하나씩 최대 k개.
   벡터만으로는 "롤백해도 되는 조건"처럼 핵심 단어 하나가 중요한 짧은 질문을 놓쳐서 단어·조치 가점으로 보완한다.

KNOWLEDGE_RETRIEVAL
  auto (기본)  임베딩 모델을 쓸 수 있으면 hybrid, 아니면 structured (fastembed 미설치·모델 로딩 실패)
  hybrid       모델을 못 쓰면 서버 시작 실패
  structured   벡터 검색을 쓰지 않음 (구현 7단계 이전과 같음)
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field

from .documents import Section, load_sections
from .embedding import build_embedder
from .store import KnowledgeStore, record_search_text
from .vectors import DocIndex, Hit
from .weights import Weights

log = logging.getLogger("knowledge.hybrid")

RUNBOOK_TYPES = {"runbook_cause", "runbook_action", "policy"}
CASE_TYPE = "case"
RUNBOOK_POOL = 50        # 다시 매기기 전에 벡터로 먼저 가져올 런북 조각 수 (시드는 101개)

# query 에 이 말이 있으면 그 조치 런북에 가점 (action_catalog.yaml 1차 구현 6종)
ACTION_KEYWORDS: dict[str, tuple[str, ...]] = {
    "A1": ("스케일 아웃", "스케일아웃", "replica", "레플리카", "scale out", "scale_out"),
    "A3": ("메모리 limit", "메모리 한도", "limit 상향", "raise_memory", "memory limit"),
    "A6": ("파드 재시작", "pod 재시작", "restart pod", "restart_pod", "delete pod"),
    "A7": ("롤링 재시작", "rolling restart", "rolling_restart", "rollout restart"),
    "A11": ("롤백", "rollback", "rollout undo", "이전 버전"),
    "A12": ("배포 중단", "pause", "rollout pause"),
}


def query_actions(query: str) -> set[str]:
    text = query.lower()
    return {action for action, words in ACTION_KEYWORDS.items() if any(word in text for word in words)}


def case_section(incident, record) -> Section:
    """과거 사례 하나를 임베딩할 문장으로. 증상 + 원인 + 조치 + 정리 자료(템플릿·전조·호출 관계)."""
    actions = [action.action_id for action in incident.actions]
    text = " · ".join(part for part in (
        incident.symptom or "",
        incident.cause.replace("_", " "),
        record_search_text(record.content),
    ) if part.strip())
    return Section(incident.incident_id, "사례", text, {
        "doc_id": incident.incident_id, "doc_type": CASE_TYPE, "title": f"{incident.incident_id} {incident.service_id}",
        "section": "사례", "causes": [incident.cause], "actions": actions, "ev_codes": [],
        "services": [incident.service_id],
    })


@dataclass
class RunbookHit:
    hit: Hit
    score: float       # 다시 매긴 점수 (벡터 + 단어 + 가점)
    keyword: float     # 단어 일치 비율


@dataclass
class Candidate:
    """런북 조각 하나의 점수 재료. 가중치와 상관없이 query 마다 한 번 계산해 둔다 (평가 때 가중치만 바꿔 다시 매김)."""

    hit: Hit
    keyword: float                                  # 단어 일치 비율 0~1
    actions: set[str] = field(default_factory=set)  # query 가 말한 조치 중 이 조각과 겹치는 것


class HybridRetriever:
    def __init__(self, index: DocIndex):
        self.index = index

    def warm_up(self, store: KnowledgeStore) -> dict[str, dict[str, int]]:
        """서버 시작 때 한 번: 런북·사례 임베딩 (모델도 이때 불러와 첫 요청이 느려지지 않게)."""
        return {"runbooks": self.index.sync(load_sections(), scope=RUNBOOK_TYPES), "cases": self.sync_cases(store)}

    def sync_cases(self, store: KnowledgeStore) -> dict[str, int]:
        """사례가 저장·정정되거나 정리 자료가 붙으면 문장이 바뀐다. 바뀐 사례만 다시 임베딩된다."""
        return self.index.sync([case_section(incident, record) for incident, record in store.list_cases()],
                               scope={CASE_TYPE})

    def embed_query(self, query: str) -> list[float]:
        return self.index.embedder.embed_query(query)

    def case_similarity(self, store: KnowledgeStore, vector: list[float]) -> dict[str, float]:
        """incident_id → query 와의 코사인 유사도 (모든 사례)."""
        self.sync_cases(store)
        hits = self.index.search("", k=10_000, doc_types=[CASE_TYPE], vector=vector)
        return {hit.doc_id: hit.score for hit in hits}

    def candidates(self, query: str, vector: list[float], words: set[str]) -> list[Candidate]:
        """벡터로 가까운 런북 조각 RUNBOOK_POOL 개와 각자의 단어 일치·조치 일치."""
        actions = query_actions(query)
        found = []
        for hit in self.index.search(query, k=RUNBOOK_POOL, doc_types=sorted(RUNBOOK_TYPES), vector=vector):
            text = hit.text.lower()
            keyword = sum(word in text for word in words) / len(words) if words else 0.0
            found.append(Candidate(hit, keyword, actions & set(hit.actions)))
        return found

    @staticmethod
    def rank(candidates: list[Candidate], causes: set[str], weights: Weights,
             k: int | None = 2) -> list[RunbookHit]:
        """점수 = 벡터 + 가중치 × 단어 일치 + 원인·조치 가점. 기준값 미만은 빼고 문서마다 하나, 최대 k개 (None 이면 전부)."""
        ranked = []
        for c in candidates:
            score = c.hit.score + weights.keyword * c.keyword
            score += weights.cause_boost if causes & set(c.hit.causes) else 0
            score += weights.action_boost if c.actions else 0
            ranked.append(RunbookHit(c.hit, round(score, 4), round(c.keyword, 4)))
        ranked.sort(key=lambda item: (-item.score, item.hit.chunk_id))
        picked: list[RunbookHit] = []
        for item in ranked:
            if item.score < weights.runbook_min or any(p.hit.doc_id == item.hit.doc_id for p in picked):
                continue
            picked.append(item)
            if k is not None and len(picked) == k:
                break
        return picked

    def runbooks(self, query: str, vector: list[float], words: set[str], causes: set[str],
                 k: int = 2, weights: Weights | None = None) -> list[RunbookHit]:
        """런북 조각 최대 k개, 문서마다 하나."""
        return self.rank(self.candidates(query, vector, words), causes, weights or Weights(), k)


def build_retriever(store: KnowledgeStore) -> HybridRetriever | None:
    """KNOWLEDGE_RETRIEVAL 에 따라 하이브리드 검색기를 만든다. 못 만들면 None (구조화 검색만)."""
    mode = os.environ.get("KNOWLEDGE_RETRIEVAL", "auto")
    if mode == "structured":
        return None
    try:
        retriever = HybridRetriever(DocIndex(store.engine, build_embedder()))
        log.info("[knowledge] 하이브리드 검색 준비: %s (%s)", retriever.warm_up(store), retriever.index.embedder.name)
        return retriever
    except Exception as error:
        if mode == "hybrid":
            raise
        log.warning("[knowledge] 벡터 검색을 쓰지 않음 (구조화 검색만): %r", error)
        return None
