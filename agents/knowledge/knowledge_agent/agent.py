"""Knowledge 비즈니스 로직: structured case 검색과 RCA 평가 저장."""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timezone
from typing import Any

from aiops_common.envelope import IdGen, evidence, make_card, now_utc

from .models import Incident, KnowledgeRecord
from .store import KnowledgeStore, record_search_text
from .weights import Weights

log = logging.getLogger("knowledge.agent")

CAUSES = {
    "resource_shortage", "memory_leak", "deploy_regression", "downstream_dependency",
    "connection_pool_exhaustion", "node_issue", "abnormal_traffic", "config_error",
}
INCIDENT_ID = re.compile(r"^INC-\d{8}-\d{3}$")
TOKEN = re.compile(r"\w+")  # 유니코드: RCA query는 증거 detail(한국어)을 이어 붙인 문장
# query에 이 말이 들어 있으면 해당 원인 사례에 가점. 한국어 query로 영어 symptom 사례도 찾게 한다.
CAUSE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "connection_pool_exhaustion": ("커넥션", "연결 풀", "풀 고갈", "connection pool", "pool exhaust", "hikari"),
    "memory_leak": ("메모리", "누수", "oom", "memory", "leak"),
    "resource_shortage": ("cpu", "자원 부족", "리소스 부족", "스로틀", "throttl"),
    "deploy_regression": ("배포", "롤아웃", "deploy", "rollout"),
    "downstream_dependency": ("하위", "의존", "downstream", "dependency"),
    "node_issue": ("노드", "node", "notready"),
    "abnormal_traffic": ("트래픽", "요청 급증", "traffic"),
    "config_error": ("설정", "configmap", "config"),
}
RUNBOOK_MAX = 2              # 응답에 붙일 런북 조각 수 (사례 3건과 별도)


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


def tokens(text: str) -> set[str]:
    """2글자 이상 단어. 한국어는 '고갈' '지연'처럼 2글자 핵심어가 많아 3글자 기준이면 다 빠진다."""
    return {word for word in TOKEN.findall(text.lower()) if len(word) >= 2}


def query_causes(query: str) -> set[str]:
    text = query.lower()
    return {cause for cause, words in CAUSE_KEYWORDS.items() if any(word in text for word in words)}


class KnowledgeAgent:
    def __init__(self, store: KnowledgeStore, ids: IdGen | None = None, retriever: Any = None,
                 weights: Weights | None = None):
        """retriever: hybrid.HybridRetriever. 없으면 구조화 검색만 (구현 7단계 이전과 같은 응답)."""
        self.store = store
        self.ids = ids or IdGen("knowledge")
        self.retriever = retriever
        self.weights = weights or Weights()

    def rank_cases(self, service: str, words: set[str], causes: set[str], version: str | None = None,
                   config_version: str | None = None, similarity: dict[str, float] | None = None,
                   weights: Weights | None = None) -> list[tuple[float, Incident, KnowledgeRecord]]:
        """사례 점수 순위. similarity 가 없으면 구조화 검색만 (평가 스크립트도 이 함수를 쓴다)."""
        similarity, weights = similarity or {}, weights or self.weights
        ranked: list[tuple[float, Incident, KnowledgeRecord]] = []
        for incident, record in self.store.list_cases():
            # 증상 + 원인 + 정리 자료(템플릿·전조 원문, Trace 호출 관계): 로그 문장으로 온 query도 과거 사례에 닿게
            text = f"{incident.symptom} {incident.cause} {record_search_text(record.content)}".lower()
            overlap = sum(word in text for word in words)
            cause_hit = incident.cause in causes
            score = overlap * 3 + (6 if cause_hit else 0)
            score += 5 if incident.service_id == service else 0
            score += 2 if record.validation_status == "validated" else 0
            score += 1.5 if version and incident.version == version else 0
            score += 0.5 if config_version and incident.config_version == config_version else 0
            meaning = similarity.get(incident.incident_id, 0.0)
            score += weights.case_similarity * max(meaning, 0.0)
            if overlap or cause_hit or incident.service_id == service or (similarity and meaning >= weights.case_min):
                ranked.append((score, incident, record))
        ranked.sort(key=lambda item: item[0], reverse=True)
        return ranked

    def search_cases(self, service: str, query: str, incident_id: str | None = None,
                     version: str | None = None, config_version: str | None = None,
                     msg_id: str | None = None) -> dict[str, Any]:
        started = time.perf_counter()
        if incident_id is not None and not INCIDENT_ID.fullmatch(incident_id):
            raise Rejected("invalid_value", "incident_id", "incident_id must match INC-YYYYMMDD-NNN")
        words = tokens(query)
        causes = query_causes(query)
        vector, similarity = None, {}
        if self.retriever is not None:
            try:
                vector = self.retriever.embed_query(query)
                similarity = self.retriever.case_similarity(self.store, vector)
            except Exception as error:  # 벡터 쪽이 실패해도 구조화 검색으로 답한다
                log.warning("[knowledge] 벡터 검색 실패, 구조화 검색만: %r", error)
                vector, similarity = None, {}
        ranked = self.rank_cases(service, words, causes, version, config_version, similarity)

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
                f"유사 사례 {past.incident_id}: {past.cause} → {best.action_id} outcome={best.outcome}, "
                f"{past.recovery_s or '미상'}초 회복",
                data,
                "EV-15",
            ))

        runbooks = self.runbook_evidence(query, vector, words, causes, ranked) if vector is not None else []
        items += runbooks
        return make_card(
            msg_id=self.ids.msg_id(service), reply_to=msg_id, type="none", source="knowledge",
            incident_id=incident_id, service=service, observed_at=now_utc(), basis="case",
            context={
                "matched": len(items) - len(runbooks), "runbooks": len(runbooks),
                "retrieval": "hybrid" if vector is not None else "structured",
                "latency_ms": round((time.perf_counter() - started) * 1000),
            },
            evidence=items,
        )

    def runbook_evidence(self, query: str, vector: list[float], words: set[str], causes: set[str],
                         ranked: list[tuple[float, Incident, KnowledgeRecord]]) -> list[dict[str, Any]]:
        """런북 조각 evidence. ev_code 없음(런북용 EV 코드가 없다), data.kind="runbook".

        validation_status 를 넣지 않아 RCA 원인 판단(validated 사례만 EV-15로 씀)에는 들어가지 않는다.
        """
        top = next((incident for _, incident, record in ranked if record.validation_status == "validated"), None)
        target = causes | ({top.cause} if top else set())  # query 원인 + 1위 validated 사례 원인
        try:
            hits = self.retriever.runbooks(query, vector, words, target, k=RUNBOOK_MAX, weights=self.weights)
        except Exception as error:
            log.warning("[knowledge] 런북 검색 실패: %r", error)
            return []
        items = []
        for item in hits:
            hit = item.hit
            first = next((line for line in hit.text.splitlines()[1:] if line.strip()), "").lstrip("-0123456789. ")
            items.append(evidence(
                self.ids.evidence_id(),
                f"런북 {hit.title} > {hit.section}: {first[:120]}",
                {
                    "kind": "runbook", "chunk_id": hit.chunk_id, "doc_id": hit.doc_id, "doc_type": hit.doc_type,
                    "title": hit.title, "section": hit.section, "text": hit.text,
                    "causes": hit.causes, "actions": hit.actions,
                    "score": item.score, "similarity": hit.score, "keyword": item.keyword,
                },
            ))
        return items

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
        if payload["cause"] not in CAUSES:
            raise Rejected("invalid_value", "cause", f"unsupported cause: {payload['cause']}")
        check_outcome(payload["outcome"], "outcome")
        opened = check_time(payload["opened_at"], "opened_at")
        if check_time(payload["resolved_at"], "resolved_at") < opened:
            raise Rejected("invalid_value", "resolved_at", "resolved_at must not be earlier than opened_at")
        confidence = payload.get("confidence")
        if confidence is not None and not 0 <= confidence <= 1:
            raise Rejected("invalid_value", "confidence", "confidence must be between 0 and 1")
        unknown = [cause for cause in payload.get("refuted_causes") or [] if cause not in CAUSES]
        if unknown:
            raise Rejected("invalid_value", "refuted_causes", f"unsupported cause: {unknown[0]}")
        for i, action in enumerate(payload.get("actions") or []):
            if "outcome" in action:
                check_outcome(action["outcome"], f"actions[{i}].outcome")
            if action.get("t0") is not None:
                check_time(action["t0"], f"actions[{i}].t0")
        # action_id 범위는 아직 안 본다: 명세 1차 6종 vs RCA action_catalog(A18 등) 합의 전
        knowledge_id = self.store.save_evaluation(payload)
        return {
            "accepted": True,
            "knowledge_id": knowledge_id,
            "incident_id": payload["incident_id"],
            "reply_to": payload.get("msg_id"),
        }

