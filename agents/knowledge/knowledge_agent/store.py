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
                "symptom": "memory usage rising for 20 minutes then OOMKilled", "cause": "memory_leak",
                "action_id": "A3", "outcome": 1, "recovery_s": 95, "confidence": 0.93,
                "version": "v1.0.0", "template_ids": ["T0311"], "refuted_causes": ["resource_shortage"],
            },
            {
                "incident_id": "INC-20261026-004", "service": "ts-order-service",
                "opened_at": "2026-10-26T05:00:00.000Z", "resolved_at": "2026-10-26T05:01:35.000Z",
                "symptom": "connection pool exhausted p99 latency increase mysql timeouts",
                "cause": "connection_pool_exhaustion", "action_id": "A1", "outcome": 1,
                "recovery_s": 95, "confidence": 0.91, "version": "v1.0.0", "config_version": "cfg-17",
                "template_ids": ["T0042"], "refuted_causes": ["resource_shortage"],
            },
            {
                "incident_id": "INC-20261022-001", "service": "ts-order-service",
                "opened_at": "2026-10-22T05:00:00.000Z", "resolved_at": "2026-10-22T05:01:15.000Z",
                "symptom": "error rate increased immediately after deploy", "cause": "deploy_regression",
                "action_id": "A11", "outcome": 1, "recovery_s": 75, "confidence": 0.9,
                "version": "v1.0.1", "template_ids": ["T0533"], "refuted_causes": ["config_error"],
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
        """이 장애의 정리 자료를 통째로 바꾼다 (store_evaluation 정정 때 다시 모으므로)."""
        with self.sessions() as session:
            session.execute(delete(EnvironmentObservation).where(EnvironmentObservation.incident_id == incident_id))
            now = utcnow()
            for observation_type, value in rows.items():
                session.add(EnvironmentObservation(
                    incident_id=incident_id, observation_type=observation_type, value=value, observed_at=now,
                ))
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

