"""Knowledge 비즈니스 로직: structured case 검색과 RCA 평가 저장."""
from __future__ import annotations

import logging
import math
import re
import time
from datetime import datetime, timezone
from typing import Any

from aiops_common.envelope import IdGen, evidence, make_card, now_utc

from . import brief
from .models import Incident, KnowledgeRecord
from .query import ParsedQuery, evidence_overlap, parse, text_codes
from .store import KnowledgeStore, record_search_text
from .weights import Weights

log = logging.getLogger("knowledge.agent")

CAUSES = {
    "resource_shortage", "memory_leak", "deploy_regression", "downstream_dependency",
    "connection_pool_exhaustion", "node_issue", "abnormal_traffic", "config_error",
}
# store_evaluation 이 받는 원인 이름 = CAUSES(런북·평가 질문이 있는 8종) + RCA 에만 있는 원인.
# network_delay: 11/29 RCA 9번째 원인(#44 리뷰 합의). RCA 는 기각한 원인 이름을 refuted_causes 로 같이 보내므로, 여기 없으면
# 메모리 누수 같은 다른 장애의 저장까지 거절된다. 런북·평가 질문이 생기면 CAUSES 로 옮긴다.
REPORTABLE_CAUSES = CAUSES | {"network_delay"}
INCIDENT_ID = re.compile(r"^INC-\d{8}-\d{3}$")
FRAGMENT_WORD_CAP = 3        # 사례 단어 겹침은 증거 조각마다 이만큼까지만 센다 (한 조각이 점수를 몰아가지 않게)
TOTAL_WORD_CAP = 6           # 그리고 전체로도 이만큼까지만 (증거 조각이 많아도 단어 점수가 다른 점수를 압도하지 않게)
RUNBOOK_MAX = 2              # context.runbooks 런북 조각 수 (evidence 사례 3건과 별도)


class Rejected(ValueError):
    """잘못된 입력. 서버가 잡아 RCA 명세 2절 거절 모양 {accepted: false, error: {code, field, message}}로 돌려준다."""

    def __init__(self, code: str, field: str, message: str):
        super().__init__(message)
        self.code, self.field, self.message = code, field, message


def check_time(value: Any, field: str) -> datetime:
    """ISO 8601 시각. 아니면 store에서 파싱하다 isError로 나가므로 여기서 거절한다."""
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise Rejected("invalid_value", field, f"{field} must be ISO 8601 (e.g. 2026-11-09T05:20:00.000Z)") from None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def check_outcome(value: Any, field: str) -> None:
    # bool은 int라 True in (-1, 0, 1) 이 참이 된다
    if isinstance(value, bool) or value not in (-1, 0, 1):
        raise Rejected("invalid_value", field, f"{field} must be -1, 0, or 1")


def word_weights(words: frozenset[str] | set[str], texts: list[str]) -> dict[str, float]:
    """단어 → 무게 log(1 + N/df) / log(1 + N). 사례 하나에만 나오면 1.0, 많이 나올수록 작다 (안 나오면 0)."""
    n = len(texts)
    if not n:
        return {word: 0.0 for word in words}
    out = {}
    for word in words:
        df = sum(word in text for text in texts)
        out[word] = math.log(1 + n / df) / math.log(1 + n) if df else 0.0
    return out


class KnowledgeAgent:
    def __init__(self, store: KnowledgeStore, ids: IdGen | None = None, retriever: Any = None,
                 weights: Weights | None = None):
        """retriever: hybrid.HybridRetriever. 없으면 구조화 검색만 (구현 7단계 이전과 같은 응답)."""
        self.store = store
        self.ids = ids or IdGen("knowledge")
        self.retriever = retriever
        self.weights = weights or Weights()

    def rank_cases(self, service: str, query: ParsedQuery, version: str | None = None,
                   config_version: str | None = None, similarity: dict[str, float] | None = None,
                   weights: Weights | None = None) -> list[tuple[float, Incident, KnowledgeRecord]]:
        """사례 점수 순위. similarity 가 없으면 구조화 검색만 (평가 스크립트도 이 함수를 쓴다).

        원인은 추측하지 않는다. query 의 사실과 과거 사례의 사실(증상 문장 · 정리 자료)만 비교한다 (query.py 설명).
        점수 = 3 × 단어 겹침 + evidence × 증거 종류 겹침 + service(같은 서비스) + validated 2
               + 버전 1.5 + 설정 버전 0.5 + case_similarity × 의미 유사도
        증거 종류 겹침: 과거 사례 문장을 조각마다 query 와 같은 표(query.text_codes)로 나눈 증거 종류 중
          지금 query 에도 있는 비율 (query.evidence_overlap).
        단어 겹침: 조각마다 겹친 단어의 무게(IDF) 합, 조각마다 최대 FRAGMENT_WORD_CAP, 전체 최대 TOTAL_WORD_CAP.
          같은 증거 조각이 반복되면 query.fragments() 가 한 번만 남긴다.
          무게 = log(1 + N/df) / log(1 + N) — 사례 하나에만 나오는 말 1.0, 모든 사례에 나오는 말(증가 · 지연) 약 0.3.
        """
        similarity, weights = similarity or {}, weights or self.weights
        # 증상 + 정리 자료(템플릿·전조 원문, Trace 호출 관계). 원인 이름은 넣지 않는다 (사실끼리만 비교)
        cases = [(incident, record, f"{incident.symptom or ''} {record_search_text(record.content)}".lower())
                 for incident, record in self.store.list_cases()]
        idf = word_weights(query.words, [text for _, _, text in cases])
        ranked: list[tuple[float, Incident, KnowledgeRecord]] = []
        for incident, record, text in cases:
            overlap = min(sum(min(sum(idf[word] for word in words if word in text), FRAGMENT_WORD_CAP)
                              for words in query.fragment_words), TOTAL_WORD_CAP)
            kinds = evidence_overlap(query.ev_codes, text_codes(text, incident.service_id))
            score = overlap * 3 + weights.evidence * kinds
            score += weights.service if incident.service_id == service else 0
            score += 2 if record.validation_status == "validated" else 0
            score += 1.5 if version and incident.version == version else 0
            score += 0.5 if config_version and incident.config_version == config_version else 0
            meaning = similarity.get(incident.incident_id, 0.0)
            score += weights.case_similarity * max(meaning, 0.0)
            if overlap or kinds or incident.service_id == service or (similarity and meaning >= weights.case_min):
                ranked.append((score, incident, record))
        ranked.sort(key=lambda item: item[0], reverse=True)
        return ranked

    def search_cases(self, service: str, query: str, incident_id: str | None = None,
                     version: str | None = None, config_version: str | None = None,
                     msg_id: str | None = None, ev_codes: list[str] | None = None) -> dict[str, Any]:
        started = time.perf_counter()
        if incident_id is not None and not INCIDENT_ID.fullmatch(incident_id):
            raise Rejected("invalid_value", "incident_id", "incident_id must match INC-YYYYMMDD-NNN")
        parsed = parse(query, service, ev_codes)
        vector, similarity = None, {}
        if self.retriever is not None:
            try:
                vector = self.retriever.embed_query(parsed)
                similarity = self.retriever.case_similarity(self.store, vector)
            except Exception as error:  # 벡터 쪽이 실패해도 구조화 검색으로 답한다
                log.warning("[knowledge] 벡터 검색 실패, 구조화 검색만: %r", error)
                vector, similarity = None, {}
        ranked = self.rank_cases(service, parsed, version, config_version, similarity)

        items = []
        for _, past, record in ranked[:3]:
            best = max(past.actions, key=lambda action: action.outcome)
            data = {
                "knowledge_id": record.knowledge_id,
                "past_incident_id": past.incident_id,
                "validation_status": record.validation_status,
                "cause": past.cause,
                "refuted_causes": past.refuted_causes,
                "action_id": best.action_id,
                "outcome": best.outcome,
                "recovery_s": past.recovery_s,
                "template_ids": record.content.get("template_ids", []),
                "context_match": {
                    "version": bool(version and past.version == version),
                    "config_version": bool(config_version and past.config_version == config_version),
                },
            }
            items.append(evidence(
                self.ids.evidence_id(),
                brief.case_line(past.incident_id, past.symptom, data),   # 증상 → 원인 → 조치 → 결과 (RCA 합의 11/29)
                data,
                "EV-15",
            ))

        runbooks = self.runbook_context(parsed, vector) if vector is not None else []
        summary, sources = brief.build(items, runbooks)
        return make_card(
            msg_id=self.ids.msg_id(service), reply_to=msg_id, type="none", source="knowledge",
            incident_id=incident_id, service=service, observed_at=now_utc(), basis="case",
            context={
                "matched": len(items),
                "retrieval": "hybrid" if vector is not None else "structured",
                "latency_ms": round((time.perf_counter() - started) * 1000),
                "runbooks": runbooks,
                "brief": summary,        # RCA LLM 입력용 정리본 (brief.py). LLM 을 부르지 않는다
                "sources": sources,      # 라벨 → evidence id(kn-ev-N) 또는 런북 chunk_id
            },
            evidence=items,
        )

    def structured_ids(self, service: str, query: str, version: str | None = None,
                       config_version: str | None = None, ev_codes: list[str] | None = None) -> list[str]:
        """비교 로그용: 같은 요청을 정형 검색(의미 유사도 없이)으로만 매긴 상위 3건의 incident_id.

        하이브리드로 답할 때 서버가 로그 한 줄에 같이 남긴다 (#70). 응답에는 넣지 않는다.
        """
        ranked = self.rank_cases(service, parse(query, service, ev_codes), version, config_version)
        return [incident.incident_id for _, incident, _ in ranked[:3]]

    def runbook_context(self, query: ParsedQuery, vector: list[float]) -> list[dict[str, Any]]:
        """context.runbooks 에 넣을 런북 조각 (최대 RUNBOOK_MAX, 문서마다 하나).

        런북은 원인 판단 증거가 아니라 참고 문서라 evidence 에 넣지 않는다:
        evidence 는 명세대로 EV-15 사례 최대 3건. RCA 는 필요하면 context.runbooks 를 읽고,
        context.brief 정리본(brief.py)도 이걸 재료로 쓴다.
        런북도 원인 가점 없이 의미 유사도 · 단어 일치 · 증거 종류 적합도 · query 가 말한 조치로 고른다.
        """
        try:
            hits = self.retriever.runbooks(query.text, vector, set(query.words), query.ev_codes, k=RUNBOOK_MAX,
                                           weights=self.weights)
        except Exception as error:
            log.warning("[knowledge] 런북 검색 실패: %r", error)
            return []
        return [
            {
                "chunk_id": item.hit.chunk_id, "doc_id": item.hit.doc_id, "doc_type": item.hit.doc_type,
                "title": item.hit.title, "section": item.hit.section, "text": item.hit.text,
                "causes": item.hit.causes, "actions": item.hit.actions,
                "score": item.score, "similarity": item.hit.score, "keyword": item.keyword,
            }
            for item in hits
        ]

    def reject(self, error: Rejected, service: str | None, msg_id: str | None) -> dict[str, Any]:
        return {
            "accepted": False,
            "msg_id": self.ids.msg_id(service or "unknown"),
            "reply_to": msg_id,
            "error": {"code": error.code, "field": error.field, "message": error.message},
        }

    def store_evaluation(self, payload: dict[str, Any]) -> dict[str, Any]:
        required = ("incident_id", "service", "opened_at", "resolved_at", "cause", "action_id", "outcome")
        missing = next((field for field in required if payload.get(field) is None), None)
        if missing:
            raise Rejected("missing_field", missing, f"{missing} is required")
        if not INCIDENT_ID.fullmatch(payload["incident_id"]):
            raise Rejected("invalid_value", "incident_id", "incident_id must match INC-YYYYMMDD-NNN")
        if not payload["service"].strip():
            raise Rejected("invalid_value", "service", "service must not be empty")
        if payload["cause"] not in REPORTABLE_CAUSES:
            raise Rejected("invalid_value", "cause", f"unsupported cause: {payload['cause']}")
        check_outcome(payload["outcome"], "outcome")
        opened = check_time(payload["opened_at"], "opened_at")
        if check_time(payload["resolved_at"], "resolved_at") < opened:
            raise Rejected("invalid_value", "resolved_at", "resolved_at must not be earlier than opened_at")
        confidence = payload.get("confidence")
        if confidence is not None and not 0 <= confidence <= 1:
            raise Rejected("invalid_value", "confidence", "confidence must be between 0 and 1")
        unknown = [cause for cause in payload.get("refuted_causes") or [] if cause not in REPORTABLE_CAUSES]
        if unknown:
            raise Rejected("invalid_value", "refuted_causes", f"unsupported cause: {unknown[0]}")
        for i, action in enumerate(payload.get("actions") or []):
            if "outcome" in action:
                check_outcome(action["outcome"], f"actions[{i}].outcome")
            if action.get("t0") is not None:
                check_time(action["t0"], f"actions[{i}].t0")
        executed = payload.get("executed")
        if executed is not None and not isinstance(executed, bool):
            raise Rejected("invalid_value", "executed", "executed must be a boolean or null")
        if executed is not True:
            return {
                "accepted": True,
                "stored": False,
                "reason": "action_not_executed",
                "incident_id": payload["incident_id"],
                "reply_to": payload.get("msg_id"),
            }
        # action_id 범위는 아직 안 본다: 명세 1차 6종 vs RCA action_catalog(A18 등) 합의 전
        knowledge_id = self.store.save_evaluation(payload)
        return {
            "accepted": True,
            "stored": True,
            "knowledge_id": knowledge_id,
            "incident_id": payload["incident_id"],
            "reply_to": payload.get("msg_id"),
        }

