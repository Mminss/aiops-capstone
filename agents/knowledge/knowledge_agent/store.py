"""SQLAlchemy 저장소. SQLite로 테스트하고 DATABASE URL만 바꿔 PostgreSQL을 사용한다."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import Integer, create_engine, delete, func, select
from sqlalchemy.orm import Session, selectinload, sessionmaker

from .models import Action, Base, EnvironmentObservation, Incident, KnowledgeRecord, Service

DEFAULT_DB = Path(__file__).resolve().parents[1] / "data" / "knowledge_structured.db"


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc).replace(tzinfo=None)


def digest_observations(rows: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """정리 자료에서 knowledge_record 에 남길 핵심만. 확인 불가·건너뜀은 빈 값."""
    def ok(name: str) -> Any:
        row = rows.get(name) or {}
        return row.get("result") if row.get("status") == "ok" else None

    templates = {tid: text for tid, text in (ok("log_templates") or {}).items() if text}
    precursors = [
        {key: item.get(key) for key in ("template_id", "text", "first_seen_at")}
        for item in (ok("log_weak_precursors") or {}).get("precursors") or [] if isinstance(item, dict)
    ]
    trace = (ok("trace_summary") or {})
    data = trace.get("data") or {}
    trace_digest = {
        "status": trace.get("status"),
        "association_status": data.get("association_status"),
        "dependency": [
            {key: edge.get(key) for key in ("caller", "callee", "call_count", "error_span_count")}
            for edge in data.get("dependency") or []
        ][:10],
        "request_path": [path.get("services") for path in data.get("request_path") or []][:3],
        "representative_trace_ids": (data.get("representative_trace_ids") or [])[:5],
    } if trace else None
    return {"templates": templates, "precursors": precursors, "trace_summary": trace_digest}


def record_search_text(content: dict[str, Any] | None) -> str:
    """검색 점수에 쓰는 정리 자료 문장: 템플릿 원문 · 전조 원문 · Trace 호출 관계."""
    content = content or {}
    words = list((content.get("templates") or {}).values())
    words += [item.get("text") or "" for item in content.get("precursors") or []]
    for edge in (content.get("trace_summary") or {}).get("dependency") or []:
        words += [edge.get("caller") or "", edge.get("callee") or ""]
    return " ".join(words)


class KnowledgeStore:
    def __init__(self, database_url: str):
        if database_url.startswith("sqlite:///"):
            Path(database_url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
        options = {"connect_args": {"check_same_thread": False}} if database_url.startswith("sqlite") else {}
        self.engine = create_engine(database_url, future=True, **options)
        Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(self.engine, expire_on_commit=False)

    def seed(self) -> int:
        cases = [
            {
                "incident_id": "INC-20261020-002", "service": "ts-order-service",
                "opened_at": "2026-10-20T05:00:00.000Z", "resolved_at": "2026-10-20T05:01:35.000Z",
                "symptom": "메모리 사용량 20분간 증가 후 OOMKilled · memory usage rising then OOMKilled", "cause": "memory_leak",
                "action_id": "A3", "outcome": 1, "recovery_s": 95, "confidence": 0.93,
                "version": "v1.0.0", "template_ids": ["T0311"], "refuted_causes": ["resource_shortage"],
            },
            {
                "incident_id": "INC-20261026-004", "service": "ts-order-service",
                "opened_at": "2026-10-26T05:00:00.000Z", "resolved_at": "2026-10-26T05:01:35.000Z",
                "symptom": "커넥션 풀 고갈 · p99 지연 증가 · connection pool exhausted mysql timeouts",
                "cause": "connection_pool_exhaustion", "action_id": "A1", "outcome": 1,
                "recovery_s": 95, "confidence": 0.91, "version": "v1.0.0", "config_version": "cfg-17",
                "template_ids": ["T0042"], "refuted_causes": ["resource_shortage"],
            },
            {
                "incident_id": "INC-20261022-001", "service": "ts-order-service",
                "opened_at": "2026-10-22T05:00:00.000Z", "resolved_at": "2026-10-22T05:01:15.000Z",
                "symptom": "배포 직후 오류율 증가 · error rate increased immediately after deploy", "cause": "deploy_regression",
                "action_id": "A11", "outcome": 1, "recovery_s": 75, "confidence": 0.9,
                "version": "v1.0.1", "template_ids": ["T0533"], "refuted_causes": ["config_error"],
            },
            # 원인 8종이 모두 한 번 이상 나오게. 조치는 RCA action_catalog.yaml 원인별 main_actions 를 따른다.
            {
                "incident_id": "INC-20261015-003", "service": "ts-travel-service",
                "opened_at": "2026-10-15T02:10:00.000Z", "resolved_at": "2026-10-15T02:12:10.000Z",
                "symptom": "CPU 스로틀링 · p99 지연 급증 CPU throttling high request queue",
                "cause": "resource_shortage", "action_id": "A1", "outcome": 1, "recovery_s": 130,
                "confidence": 0.88, "version": "v1.0.0", "refuted_causes": ["memory_leak"],
            },
            {
                "incident_id": "INC-20261017-001", "service": "ts-payment-service",
                "opened_at": "2026-10-17T07:30:00.000Z", "resolved_at": "2026-10-17T07:34:00.000Z",
                "symptom": "하위 서비스 타임아웃 · ts-inside-payment-service 구간 지연 upstream timeout",
                "cause": "downstream_dependency", "action_id": "A15", "outcome": 1, "recovery_s": 240,
                "confidence": 0.86, "version": "v1.0.0", "refuted_causes": ["resource_shortage"],
            },
            {
                "incident_id": "INC-20261018-002", "service": "ts-route-service",
                "opened_at": "2026-10-18T11:00:00.000Z", "resolved_at": "2026-10-18T11:06:30.000Z",
                "symptom": "노드 NotReady · 파드 Evicted 다수 node not ready pods evicted",
                "cause": "node_issue", "action_id": "A8", "outcome": 1, "recovery_s": 390,
                "confidence": 0.9, "refuted_causes": ["resource_shortage", "memory_leak"],
            },
            {
                "incident_id": "INC-20261019-004", "service": "ts-travel-service",
                "opened_at": "2026-10-19T13:20:00.000Z", "resolved_at": "2026-10-19T13:23:00.000Z",
                "symptom": "요청 급증 · 특정 IP 트래픽 폭증 request rate spike from few clients",
                "cause": "abnormal_traffic", "action_id": "A14", "outcome": 1, "recovery_s": 180,
                "confidence": 0.85, "refuted_causes": ["resource_shortage"],
            },
            {
                "incident_id": "INC-20261021-003", "service": "ts-seat-service",
                "opened_at": "2026-10-21T09:00:00.000Z", "resolved_at": "2026-10-21T09:02:40.000Z",
                "symptom": "설정 변경 직후 오류 · ConfigMap 값 오류 invalid configuration property",
                "cause": "config_error", "action_id": "A19", "outcome": 1, "recovery_s": 160,
                "confidence": 0.87, "config_version": "cfg-18", "refuted_causes": ["deploy_regression"],
            },
            {
                "incident_id": "INC-20261023-002", "service": "ts-preserve-service",
                "opened_at": "2026-10-23T04:40:00.000Z", "resolved_at": "2026-10-23T04:41:50.000Z",
                "symptom": "커넥션 풀 고갈 · DB 연결 대기 HikariPool connection is not available",
                "cause": "connection_pool_exhaustion", "action_id": "A1", "outcome": 1, "recovery_s": 110,
                "confidence": 0.9, "version": "v1.0.0", "refuted_causes": ["downstream_dependency"],
            },
            {
                "incident_id": "INC-20261024-001", "service": "ts-payment-service",
                "opened_at": "2026-10-24T06:00:00.000Z", "resolved_at": "2026-10-24T06:03:20.000Z",
                "symptom": "메모리 사용량 지속 증가 · OOMKilled 반복 memory leak restart loop",
                "cause": "memory_leak", "action_id": "A7", "outcome": 1, "recovery_s": 200,
                "confidence": 0.89, "version": "v1.0.2", "refuted_causes": ["resource_shortage"],
            },
            {
                "incident_id": "INC-20261025-002", "service": "ts-auth-service",
                "opened_at": "2026-10-25T08:15:00.000Z", "resolved_at": "2026-10-25T08:16:30.000Z",
                "symptom": "배포 직후 5xx 증가 · 새 버전 롤아웃 중 오류 errors after rollout",
                "cause": "deploy_regression", "action_id": "A12", "outcome": 1, "recovery_s": 90,
                "confidence": 0.88, "version": "v2.1.0", "refuted_causes": ["config_error"],
            },
        ]
        added = 0
        with self.sessions() as session:
            for case in cases:
                if session.get(Incident, case["incident_id"]):
                    continue
                self._upsert(session, case, source="seed", validation_status="validated")
                added += 1
            session.commit()
        return added

    def list_cases(self) -> list[tuple[Incident, KnowledgeRecord]]:
        with self.sessions() as session:
            rows = session.execute(
                select(Incident, KnowledgeRecord)
                .join(KnowledgeRecord, KnowledgeRecord.incident_id == Incident.incident_id)
                .options(selectinload(Incident.actions))
            ).all()
            return [(incident, record) for incident, record in rows]

    def save_evaluation(self, payload: dict[str, Any]) -> str:
        status = "validated" if payload["outcome"] == 1 and (payload.get("confidence") or 0) >= 0.8 else "candidate"
        with self.sessions() as session:
            record = self._upsert(session, payload, source="rca", validation_status=status)
            session.commit()
            return record.knowledge_id

    def _upsert(self, session: Session, payload: dict[str, Any], *, source: str,
                validation_status: str) -> KnowledgeRecord:
        service_id = payload["service"]
        if session.get(Service, service_id) is None:
            session.add(Service(service_id=service_id, name=service_id))
            session.flush()

        incident = session.get(Incident, payload["incident_id"])
        if incident is None:
            incident = Incident(incident_id=payload["incident_id"], service_id=service_id)
            session.add(incident)
        incident.service_id = service_id
        incident.symptom = payload.get("symptom") or incident.symptom or ""
        incident.cause = payload["cause"]
        incident.status = payload.get("status", "resolved")
        incident.opened_at = parse_time(payload["opened_at"])
        incident.resolved_at = parse_time(payload["resolved_at"])
        incident.version = payload.get("version")
        incident.config_version = payload.get("config_version")
        incident.confidence = payload.get("confidence")
        incident.recovery_s = payload.get("recovery_s")
        incident.refuted_causes = payload.get("refuted_causes") or []
        incident.evidence_refs = payload.get("evidence_refs") or []
        incident.ground_truth_cause = payload.get("ground_truth_cause")

        incident.actions.clear()
        actions = payload.get("actions") or [{"action_id": payload["action_id"], "outcome": payload["outcome"]}]
        for action in actions:
            incident.actions.append(Action(
                action_id=action["action_id"], target=action.get("target"),
                outcome=action.get("outcome", payload["outcome"]), reward=action.get("reward"),
                side_effect=action.get("side_effect"),
                executed_at=parse_time(action["t0"]) if action.get("t0") else None,
            ))

        record = session.scalar(select(KnowledgeRecord).where(KnowledgeRecord.incident_id == incident.incident_id))
        if record is None:
            max_number = session.scalar(
                select(func.max(func.cast(func.substr(KnowledgeRecord.knowledge_id, 4), Integer)))
            ) or 0
            record = KnowledgeRecord(knowledge_id=f"KN-{max_number + 1:04d}", incident_id=incident.incident_id)
            session.add(record)
        record.knowledge_type = "case"
        record.content = {
            "symptom": incident.symptom,
            "template_ids": payload.get("template_ids") or self._template_ids(incident.evidence_refs),
        }
        record.source = source
        record.validation_status = validation_status
        record.confidence = incident.confidence
        record.created_at = record.created_at or utcnow()
        session.flush()
        return record

    def incident_window(self, incident_id: str) -> dict[str, Any] | None:
        """정리 자료 수집에 필요한 값. 시각은 UTC aware datetime."""
        with self.sessions() as session:
            incident = session.get(Incident, incident_id)
            if incident is None:
                return None
            record = session.scalar(select(KnowledgeRecord).where(KnowledgeRecord.incident_id == incident_id))
            return {
                "incident_id": incident.incident_id, "service": incident.service_id,
                "opened_at": incident.opened_at.replace(tzinfo=timezone.utc),
                "resolved_at": incident.resolved_at.replace(tzinfo=timezone.utc),
                "template_ids": list((record.content or {}).get("template_ids", [])) if record else [],
            }

    def replace_observations(self, incident_id: str, rows: dict[str, dict[str, Any]]) -> None:
        """이 장애의 정리 자료를 통째로 바꾼다 (store_evaluation 정정 때 다시 모으므로).

        원본은 environment_observation 에, 다음 검색에 쓸 핵심(템플릿 원문 · 전조 · Trace 요약)은
        knowledge_record.content 에 합친다 (Knowledge 연동 명세 4절 저장 구조).
        """
        with self.sessions() as session:
            session.execute(delete(EnvironmentObservation).where(EnvironmentObservation.incident_id == incident_id))
            now = utcnow()
            for observation_type, value in rows.items():
                session.add(EnvironmentObservation(
                    incident_id=incident_id, observation_type=observation_type, value=value, observed_at=now,
                ))
            record = session.scalar(select(KnowledgeRecord).where(KnowledgeRecord.incident_id == incident_id))
            if record is not None:
                record.content = {**(record.content or {}), **digest_observations(rows)}
            session.commit()

    def observations(self, incident_id: str) -> dict[str, dict[str, Any]]:
        with self.sessions() as session:
            rows = session.scalars(
                select(EnvironmentObservation).where(EnvironmentObservation.incident_id == incident_id)
            ).all()
            return {row.observation_type: row.value for row in rows}

    @staticmethod
    def _template_ids(refs: list[dict[str, Any]]) -> list[str]:
        return list(dict.fromkeys(ref["template_id"] for ref in refs if ref.get("template_id")))

