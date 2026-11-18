"""Knowledge 비즈니스 로직: structured case 검색과 RCA 평가 저장."""
from __future__ import annotations

import re
import time
from typing import Any

from aiops_common.envelope import IdGen, evidence, make_card, now_utc

from .models import Incident, KnowledgeRecord
from .store import KnowledgeStore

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


class Rejected(ValueError):
    """잘못된 입력. 서버가 잡아 RCA 명세 2절 거절 모양 {accepted: false, error: {code, field, message}}로 돌려준다."""

    def __init__(self, code: str, field: str, message: str):
        super().__init__(message)
        self.code, self.field, self.message = code, field, message


def tokens(text: str) -> set[str]:
    """2글자 이상 단어. 한국어는 '고갈' '지연'처럼 2글자 핵심어가 많아 3글자 기준이면 다 빠진다."""
    return {word for word in TOKEN.findall(text.lower()) if len(word) >= 2}


def query_causes(query: str) -> set[str]:
    text = query.lower()
    return {cause for cause, words in CAUSE_KEYWORDS.items() if any(word in text for word in words)}


class KnowledgeAgent:
    def __init__(self, store: KnowledgeStore, ids: IdGen | None = None):
        self.store = store
        self.ids = ids or IdGen("knowledge")

    def search_cases(self, service: str, query: str, incident_id: str | None = None,
                     version: str | None = None, config_version: str | None = None,
                     msg_id: str | None = None) -> dict[str, Any]:
        started = time.perf_counter()
        if incident_id is not None and not INCIDENT_ID.fullmatch(incident_id):
            raise Rejected("invalid_value", "incident_id", "incident_id must match INC-YYYYMMDD-NNN")
        words = tokens(query)
        causes = query_causes(query)
        ranked: list[tuple[float, Incident, KnowledgeRecord]] = []
        for incident, record in self.store.list_cases():
            text = f"{incident.symptom} {incident.cause}".lower()
            overlap = sum(word in text for word in words)
            cause_hit = incident.cause in causes
            score = overlap * 3 + (6 if cause_hit else 0)
            score += 5 if incident.service_id == service else 0
            score += 2 if record.validation_status == "validated" else 0
            score += 1.5 if version and incident.version == version else 0
            score += 0.5 if config_version and incident.config_version == config_version else 0
            if overlap or cause_hit or incident.service_id == service:
                ranked.append((score, incident, record))
        ranked.sort(key=lambda item: item[0], reverse=True)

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

        return make_card(
            msg_id=self.ids.msg_id(service), reply_to=msg_id, type="none", source="knowledge",
            incident_id=incident_id, service=service, observed_at=now_utc(), basis="case",
            context={
                "matched": len(items), "retrieval": "structured",
                "latency_ms": round((time.perf_counter() - started) * 1000),
            },
            evidence=items,
        )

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
        if payload["cause"] not in CAUSES:
            raise Rejected("invalid_value", "cause", f"unsupported cause: {payload['cause']}")
        if payload["outcome"] not in (-1, 0, 1):
            raise Rejected("invalid_value", "outcome", "outcome must be -1, 0, or 1")
        knowledge_id = self.store.save_evaluation(payload)
        return {
            "accepted": True,
            "knowledge_id": knowledge_id,
            "incident_id": payload["incident_id"],
            "reply_to": payload.get("msg_id"),
        }

