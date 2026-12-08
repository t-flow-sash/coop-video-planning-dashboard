from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class GmailVikunjaCaseBinding(Base):
    __tablename__ = "gmail_vikunja_case_binding"
    __table_args__ = (
        UniqueConstraint("source_id", "track_key", name="uq_gmail_vikunja_case_track"),
        UniqueConstraint("instance_key", "task_id", name="uq_gmail_vikunja_case_task"),
        CheckConstraint(
            "shape IN ('SINGLE','PACKAGE','DELIVERABLE')", name="ck_gmail_vikunja_shape"
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ingestion_source.id"), nullable=False)
    track_key: Mapped[str] = mapped_column(String(160), nullable=False)
    coop_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("coop.id"))
    instance_key: Mapped[str] = mapped_column(String(120), nullable=False)
    project_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    task_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    shape: Mapped[str] = mapped_column(String(16), nullable=False)
    master_binding_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("gmail_vikunja_case_binding.id")
    )
    source_revision_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    field_baselines: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    task_snapshot_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    muted: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class GmailVikunjaEvent(Base):
    __tablename__ = "gmail_vikunja_event"
    __table_args__ = (
        UniqueConstraint("source_id", "message_id", name="uq_gmail_vikunja_event_message"),
        UniqueConstraint("event_key", name="uq_gmail_vikunja_event_key"),
        ForeignKeyConstraint(
            ["source_id", "revision_id"],
            ["source_record_revision.source_id", "source_record_revision.id"],
            name="fk_gmail_vikunja_event_revision",
        ),
        CheckConstraint("direction = 'IN'", name="ck_gmail_vikunja_event_inbound_only"),
        CheckConstraint(
            "status IN ('PENDING','DELIVERED','UNCERTAIN','REVIEW')",
            name="ck_gmail_vikunja_event_status",
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    source_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    revision_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    binding_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("gmail_vikunja_case_binding.id")
    )
    message_id: Mapped[str] = mapped_column(String(160), nullable=False)
    thread_id: Mapped[str] = mapped_column(String(160), nullable=False)
    event_key: Mapped[str] = mapped_column(String(400), nullable=False)
    direction: Mapped[str] = mapped_column(String(3), nullable=False, default="IN")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    vikunja_comment_id: Mapped[int | None] = mapped_column(BigInteger)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class GmailVikunjaOperation(Base):
    __tablename__ = "gmail_vikunja_operation"
    __table_args__ = (
        UniqueConstraint("stable_key", name="uq_gmail_vikunja_operation_key"),
        CheckConstraint(
            "kind IN ('CREATE_TASK','UPDATE_TASK','CREATE_MASTER','CREATE_DELIVERABLE',"
            "'MARK_REVIEW','APPEND_IN','LINK_DELIVERABLE')",
            name="ck_gmail_vikunja_operation_kind",
        ),
        CheckConstraint(
            "status IN ('PENDING','ATTEMPTING','APPLIED','UNCERTAIN','REVIEW')",
            name="ck_gmail_vikunja_operation_status",
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    stable_key: Mapped[str] = mapped_column(String(500), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    candidate_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    task_id: Mapped[int | None] = mapped_column(BigInteger)
    remote_id: Mapped[int | None] = mapped_column(BigInteger)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class GmailVikunjaSyncCheckpoint(Base):
    __tablename__ = "gmail_vikunja_sync_checkpoint"
    __table_args__ = (
        CheckConstraint("mode IN ('baseline','shadow','live')", name="ck_gmail_vikunja_mode"),
        CheckConstraint("generation >= 1", name="ck_gmail_vikunja_generation"),
        CheckConstraint("shadow_consecutive_matches >= 0", name="ck_gmail_vikunja_shadow_matches"),
    )
    source_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ingestion_source.id"), primary_key=True
    )
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    baseline_revision_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    baseline_observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    generation: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    last_success_revision_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    shadow_candidate_sha256: Mapped[str | None] = mapped_column(String(64))
    shadow_candidate_count: Mapped[int | None] = mapped_column(Integer)
    shadow_consecutive_matches: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
