from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class VikunjaBridgeInbox(Base):
    __tablename__ = "vikunja_bridge_inbox"
    __table_args__ = (
        UniqueConstraint("instance_key", "comment_id", name="uq_vikunja_bridge_inbox_comment"),
        UniqueConstraint("id", "instance_key", "task_id", name="uq_vikunja_bridge_inbox_binding"),
        CheckConstraint("source IN ('WEBHOOK','POLL')", name="ck_vikunja_bridge_inbox_source"),
        CheckConstraint(
            "status IN ('SEEN','QUEUED','LEASED','IGNORED','DONE','REVIEW')",
            name="ck_vikunja_bridge_inbox_status",
        ),
        CheckConstraint(
            "payload_digest ~ '^[0-9a-f]{64}$'",
            name="ck_vikunja_bridge_inbox_digest",
        ),
        Index("ix_vikunja_bridge_inbox_fifo", "instance_key", "task_id", "comment_id"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    instance_key: Mapped[str] = mapped_column(String(120), nullable=False)
    project_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    task_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    comment_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    actor_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    payload_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    comment_text: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="SEEN")
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    lease_owner: Mapped[str | None] = mapped_column(String(120))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class VikunjaTaskBinding(Base):
    __tablename__ = "vikunja_task_binding"
    __table_args__ = (
        UniqueConstraint("instance_key", "task_id", name="uq_vikunja_task_binding_task"),
        UniqueConstraint("session_id", name="uq_vikunja_task_binding_session"),
        UniqueConstraint(
            "id",
            "instance_key",
            "task_id",
            "generation",
            name="uq_vikunja_task_binding_generation",
        ),
        CheckConstraint("generation >= 1", name="ck_vikunja_task_binding_generation"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    instance_key: Mapped[str] = mapped_column(String(120), nullable=False)
    project_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    task_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    profile: Mapped[str] = mapped_column(String(80), nullable=False)
    session_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=lambda: str(uuid.uuid4())
    )
    generation: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    muted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    baseline_comment_id: Mapped[int | None] = mapped_column(BigInteger)
    active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    def __init__(self, **kwargs: object) -> None:
        kwargs.setdefault("session_id", str(uuid.uuid4()))
        super().__init__(**kwargs)


class VikunjaBridgeRun(Base):
    __tablename__ = "vikunja_bridge_run"
    __table_args__ = (
        UniqueConstraint("inbox_id", name="uq_vikunja_bridge_run_inbox"),
        UniqueConstraint("admission_key", name="uq_vikunja_bridge_run_admission"),
        UniqueConstraint("id", "task_id", name="uq_vikunja_bridge_run_task"),
        ForeignKeyConstraint(
            ("inbox_id", "instance_key", "task_id"),
            (
                "vikunja_bridge_inbox.id",
                "vikunja_bridge_inbox.instance_key",
                "vikunja_bridge_inbox.task_id",
            ),
            ondelete="RESTRICT",
            name="fk_vikunja_bridge_run_inbox_binding",
        ),
        ForeignKeyConstraint(
            ("binding_id", "instance_key", "task_id", "binding_generation"),
            (
                "vikunja_task_binding.id",
                "vikunja_task_binding.instance_key",
                "vikunja_task_binding.task_id",
                "vikunja_task_binding.generation",
            ),
            ondelete="RESTRICT",
            name="fk_vikunja_bridge_run_task_binding",
        ),
        CheckConstraint(
            "status IN ('PENDING','SUBMITTED','RUNNING','COMPLETED','FAILED',"
            "'CANCELLED','INTERRUPTED','UNKNOWN','REVIEW')",
            name="ck_vikunja_bridge_run_status",
        ),
        CheckConstraint(
            "admission_key ~ '^[0-9a-f]{64}$'",
            name="ck_vikunja_bridge_run_admission_key",
        ),
        CheckConstraint(
            "output_digest IS NULL OR output_digest ~ '^[0-9a-f]{64}$'",
            name="ck_vikunja_bridge_run_output_digest",
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    inbox_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    binding_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    instance_key: Mapped[str] = mapped_column(String(120), nullable=False)
    task_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    binding_generation: Mapped[int] = mapped_column(Integer, nullable=False)
    expected_profile: Mapped[str] = mapped_column(String(80), nullable=False)
    expected_session_id: Mapped[str] = mapped_column(String(64), nullable=False)
    admission_key: Mapped[str] = mapped_column(String(64), nullable=False)
    hermes_run_id: Mapped[str | None] = mapped_column(String(160))
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    output_text: Mapped[str | None] = mapped_column(Text)
    output_digest: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class VikunjaBridgeOutbox(Base):
    __tablename__ = "vikunja_bridge_outbox"
    __table_args__ = (
        UniqueConstraint("run_id", name="uq_vikunja_bridge_outbox_run"),
        UniqueConstraint("delivery_marker", name="uq_vikunja_bridge_outbox_marker"),
        ForeignKeyConstraint(
            ("run_id", "task_id"),
            ("vikunja_bridge_run.id", "vikunja_bridge_run.task_id"),
            ondelete="RESTRICT",
            name="fk_vikunja_bridge_outbox_run_task",
        ),
        CheckConstraint(
            "status IN ('PENDING','ATTEMPTING','DELIVERED','UNCERTAIN','REVIEW')",
            name="ck_vikunja_bridge_outbox_status",
        ),
        CheckConstraint("attempts >= 0", name="ck_vikunja_bridge_outbox_attempts"),
        CheckConstraint(
            "body_digest ~ '^[0-9a-f]{64}$'",
            name="ck_vikunja_bridge_outbox_digest",
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    task_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    body_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    delivery_marker: Mapped[str] = mapped_column(String(120), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    vikunja_comment_id: Mapped[int | None] = mapped_column(BigInteger)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class VikunjaBridgePollCursor(Base):
    __tablename__ = "vikunja_bridge_poll_cursor"
    __table_args__ = (
        CheckConstraint(
            "rebaseline_generation >= 1",
            name="ck_vikunja_bridge_cursor_generation",
        ),
    )
    instance_key: Mapped[str] = mapped_column(String(120), primary_key=True)
    task_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    last_comment_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    rebaseline_generation: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
