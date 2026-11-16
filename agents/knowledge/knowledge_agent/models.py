"""Knowledge structured DB: 통합 명세의 6개 테이블."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Service(Base):
    __tablename__ = "service"

    service_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    description: Mapped[str | None] = mapped_column(Text)

    resources: Mapped[list["Resource"]] = relationship(cascade="all, delete-orphan")
    incidents: Mapped[list["Incident"]] = relationship(cascade="all, delete-orphan")


class Resource(Base):
    __tablename__ = "resource"

    resource_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    service_id: Mapped[str] = mapped_column(ForeignKey("service.service_id"), index=True)
    resource_type: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(128))
    metadata_json: Mapped[dict[str, Any]] = mapped_column("metadata", JSON, default=dict)


class Incident(Base):
    __tablename__ = "incident"

    incident_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    service_id: Mapped[str] = mapped_column(ForeignKey("service.service_id"), index=True)
    symptom: Mapped[str] = mapped_column(Text, default="")
    cause: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(32), default="resolved")
    opened_at: Mapped[datetime] = mapped_column()
    resolved_at: Mapped[datetime] = mapped_column()
    version: Mapped[str | None] = mapped_column(String(64))
    config_version: Mapped[str | None] = mapped_column(String(64))
    confidence: Mapped[float | None] = mapped_column(Float)
    recovery_s: Mapped[float | None] = mapped_column(Float)
    refuted_causes: Mapped[list[str]] = mapped_column(JSON, default=list)
    evidence_refs: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    ground_truth_cause: Mapped[str | None] = mapped_column(String(64))

    actions: Mapped[list["Action"]] = relationship(cascade="all, delete-orphan")
    observations: Mapped[list["EnvironmentObservation"]] = relationship(cascade="all, delete-orphan")
    knowledge_records: Mapped[list["KnowledgeRecord"]] = relationship(cascade="all, delete-orphan")


class EnvironmentObservation(Base):
    __tablename__ = "environment_observation"

    observation_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    incident_id: Mapped[str] = mapped_column(ForeignKey("incident.incident_id"), index=True)
    observation_type: Mapped[str] = mapped_column(String(64))
    value: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    observed_at: Mapped[datetime] = mapped_column()


class Action(Base):
    __tablename__ = "action"

    action_run_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    incident_id: Mapped[str] = mapped_column(ForeignKey("incident.incident_id"), index=True)
    action_id: Mapped[str] = mapped_column(String(16))
    target: Mapped[str | None] = mapped_column(String(256))
    outcome: Mapped[int] = mapped_column(Integer)
    reward: Mapped[float | None] = mapped_column(Float)
    # Metric 검증 결과 그대로: 영향받은 서비스 목록(["ts-order-mysql"]) 또는 bool(명세 예시 false)
    side_effect: Mapped[Any] = mapped_column(JSON, nullable=True)
    executed_at: Mapped[datetime | None] = mapped_column()


class KnowledgeRecord(Base):
    __tablename__ = "knowledge_record"

    knowledge_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    incident_id: Mapped[str] = mapped_column(ForeignKey("incident.incident_id"), unique=True, index=True)
    knowledge_type: Mapped[str] = mapped_column(String(64), default="case")
    content: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    source: Mapped[str] = mapped_column(String(32), default="rca")
    validation_status: Mapped[str] = mapped_column(String(16), default="candidate")
    confidence: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column()

