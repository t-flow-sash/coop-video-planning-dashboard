"""add durable vikunja agent bridge foundation

Revision ID: d14a6b93c210
Revises: 6a8d1e42c907
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "d14a6b93c210"
down_revision: str | None = "6a8d1e42c907"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "vikunja_bridge_inbox",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("instance_key", sa.String(120), nullable=False),
        sa.Column("project_id", sa.BigInteger(), nullable=False),
        sa.Column("task_id", sa.BigInteger(), nullable=False),
        sa.Column("comment_id", sa.BigInteger(), nullable=False),
        sa.Column("actor_user_id", sa.BigInteger(), nullable=False),
        sa.Column("payload_digest", sa.String(64), nullable=False),
        sa.Column("comment_text", sa.Text(), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column(
            "received_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("lease_owner", sa.String(120)),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.CheckConstraint("source IN ('WEBHOOK','POLL')", name="ck_vikunja_bridge_inbox_source"),
        sa.CheckConstraint(
            "status IN ('SEEN','QUEUED','LEASED','IGNORED','DONE','REVIEW')",
            name="ck_vikunja_bridge_inbox_status",
        ),
        sa.CheckConstraint(
            "payload_digest ~ '^[0-9a-f]{64}$'", name="ck_vikunja_bridge_inbox_digest"
        ),
        sa.UniqueConstraint("instance_key", "comment_id", name="uq_vikunja_bridge_inbox_comment"),
        sa.UniqueConstraint(
            "id", "instance_key", "task_id", name="uq_vikunja_bridge_inbox_binding"
        ),
    )
    op.create_index(
        "ix_vikunja_bridge_inbox_fifo",
        "vikunja_bridge_inbox",
        ["instance_key", "task_id", "comment_id"],
    )
    op.create_table(
        "vikunja_task_binding",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("instance_key", sa.String(120), nullable=False),
        sa.Column("project_id", sa.BigInteger(), nullable=False),
        sa.Column("task_id", sa.BigInteger(), nullable=False),
        sa.Column("profile", sa.String(80), nullable=False),
        sa.Column("session_id", sa.String(64), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("muted", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("baseline_comment_id", sa.BigInteger()),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint("generation >= 1", name="ck_vikunja_task_binding_generation"),
        sa.UniqueConstraint("instance_key", "task_id", name="uq_vikunja_task_binding_task"),
        sa.UniqueConstraint("session_id", name="uq_vikunja_task_binding_session"),
        sa.UniqueConstraint(
            "id",
            "instance_key",
            "task_id",
            "generation",
            name="uq_vikunja_task_binding_generation",
        ),
    )
    op.create_table(
        "vikunja_bridge_run",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "inbox_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
        ),
        sa.Column(
            "binding_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
        ),
        sa.Column("instance_key", sa.String(120), nullable=False),
        sa.Column("task_id", sa.BigInteger(), nullable=False),
        sa.Column("binding_generation", sa.Integer(), nullable=False),
        sa.Column("expected_profile", sa.String(80), nullable=False),
        sa.Column("expected_session_id", sa.String(64), nullable=False),
        sa.Column("admission_key", sa.String(64), nullable=False),
        sa.Column("hermes_run_id", sa.String(160)),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("output_text", sa.Text()),
        sa.Column("output_digest", sa.String(64)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "status IN ('PENDING','SUBMITTED','RUNNING','COMPLETED','FAILED','CANCELLED','INTERRUPTED','UNKNOWN','REVIEW')",
            name="ck_vikunja_bridge_run_status",
        ),
        sa.CheckConstraint(
            "admission_key ~ '^[0-9a-f]{64}$'", name="ck_vikunja_bridge_run_admission_key"
        ),
        sa.CheckConstraint(
            "output_digest IS NULL OR output_digest ~ '^[0-9a-f]{64}$'",
            name="ck_vikunja_bridge_run_output_digest",
        ),
        sa.ForeignKeyConstraint(
            ("inbox_id", "instance_key", "task_id"),
            (
                "vikunja_bridge_inbox.id",
                "vikunja_bridge_inbox.instance_key",
                "vikunja_bridge_inbox.task_id",
            ),
            ondelete="RESTRICT",
            name="fk_vikunja_bridge_run_inbox_binding",
        ),
        sa.ForeignKeyConstraint(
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
        sa.UniqueConstraint("inbox_id", name="uq_vikunja_bridge_run_inbox"),
        sa.UniqueConstraint("admission_key", name="uq_vikunja_bridge_run_admission"),
        sa.UniqueConstraint("id", "task_id", name="uq_vikunja_bridge_run_task"),
    )
    op.create_table(
        "vikunja_bridge_outbox",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "run_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
        ),
        sa.Column("task_id", sa.BigInteger(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("body_digest", sa.String(64), nullable=False),
        sa.Column("delivery_marker", sa.String(120), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("vikunja_comment_id", sa.BigInteger()),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "status IN ('PENDING','ATTEMPTING','DELIVERED','UNCERTAIN','REVIEW')",
            name="ck_vikunja_bridge_outbox_status",
        ),
        sa.CheckConstraint("attempts >= 0", name="ck_vikunja_bridge_outbox_attempts"),
        sa.CheckConstraint(
            "body_digest ~ '^[0-9a-f]{64}$'", name="ck_vikunja_bridge_outbox_digest"
        ),
        sa.ForeignKeyConstraint(
            ("run_id", "task_id"),
            ("vikunja_bridge_run.id", "vikunja_bridge_run.task_id"),
            ondelete="RESTRICT",
            name="fk_vikunja_bridge_outbox_run_task",
        ),
        sa.UniqueConstraint("run_id", name="uq_vikunja_bridge_outbox_run"),
        sa.UniqueConstraint("delivery_marker", name="uq_vikunja_bridge_outbox_marker"),
    )
    op.create_table(
        "vikunja_bridge_poll_cursor",
        sa.Column("instance_key", sa.String(120), primary_key=True),
        sa.Column("task_id", sa.BigInteger(), primary_key=True),
        sa.Column("last_comment_id", sa.BigInteger(), nullable=False),
        sa.Column("rebaseline_generation", sa.Integer(), nullable=False, server_default="1"),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "rebaseline_generation >= 1", name="ck_vikunja_bridge_cursor_generation"
        ),
    )


def downgrade() -> None:
    op.drop_table("vikunja_bridge_poll_cursor")
    op.drop_table("vikunja_bridge_outbox")
    op.drop_table("vikunja_bridge_run")
    op.drop_table("vikunja_task_binding")
    op.drop_index("ix_vikunja_bridge_inbox_fifo", table_name="vikunja_bridge_inbox")
    op.drop_table("vikunja_bridge_inbox")
