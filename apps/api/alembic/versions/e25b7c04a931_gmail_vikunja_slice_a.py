"""add Gmail to Vikunja Slice A ledgers

Revision ID: e25b7c04a931
Revises: d14a6b93c210
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "e25b7c04a931"
down_revision: str | None = "d14a6b93c210"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
    DO $role$ BEGIN
      IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'gmail_vikunja_writer') THEN
        CREATE ROLE gmail_vikunja_writer NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
          NOINHERIT NOREPLICATION NOBYPASSRLS;
      END IF;
    END $role$;
    """)
    op.create_table(
        "gmail_vikunja_sync_checkpoint",
        sa.Column("source_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("baseline_revision_id", postgresql.UUID(as_uuid=True)),
        sa.Column("baseline_observed_at", sa.DateTime(timezone=True)),
        sa.Column("generation", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("last_success_revision_id", postgresql.UUID(as_uuid=True)),
        sa.Column("shadow_candidate_sha256", sa.String(64)),
        sa.Column("shadow_candidate_count", sa.Integer()),
        sa.Column("shadow_consecutive_matches", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint("mode IN ('baseline','shadow','live')", name="ck_gmail_vikunja_mode"),
        sa.CheckConstraint("generation >= 1", name="ck_gmail_vikunja_generation"),
        sa.CheckConstraint(
            "shadow_consecutive_matches >= 0", name="ck_gmail_vikunja_shadow_matches"
        ),
        sa.ForeignKeyConstraint(["source_id"], ["ingestion_source.id"]),
        sa.PrimaryKeyConstraint("source_id"),
    )
    op.create_table(
        "gmail_vikunja_case_binding",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("source_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("track_key", sa.String(160), nullable=False),
        sa.Column("coop_id", postgresql.UUID(as_uuid=True)),
        sa.Column("instance_key", sa.String(120), nullable=False),
        sa.Column("project_id", sa.BigInteger(), nullable=False),
        sa.Column("task_id", sa.BigInteger(), nullable=False),
        sa.Column("shape", sa.String(16), nullable=False),
        sa.Column("master_binding_id", postgresql.UUID(as_uuid=True)),
        sa.Column("source_revision_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("field_baselines", postgresql.JSONB(), nullable=False),
        sa.Column("task_snapshot_sha256", sa.String(64), nullable=False),
        sa.Column("muted", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "shape IN ('SINGLE','PACKAGE','DELIVERABLE')", name="ck_gmail_vikunja_shape"
        ),
        sa.ForeignKeyConstraint(["source_id"], ["ingestion_source.id"]),
        sa.ForeignKeyConstraint(["coop_id"], ["coop.id"]),
        sa.ForeignKeyConstraint(["master_binding_id"], ["gmail_vikunja_case_binding.id"]),
        sa.UniqueConstraint("source_id", "track_key", name="uq_gmail_vikunja_case_track"),
        sa.UniqueConstraint("instance_key", "task_id", name="uq_gmail_vikunja_case_task"),
    )
    op.create_table(
        "gmail_vikunja_operation",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("stable_key", sa.String(500), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("candidate_digest", sa.String(64), nullable=False),
        sa.Column("payload_digest", sa.String(64), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("task_id", sa.BigInteger()),
        sa.Column("remote_id", sa.BigInteger()),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "kind IN ('CREATE_TASK','UPDATE_TASK','CREATE_MASTER','CREATE_DELIVERABLE','MARK_REVIEW','APPEND_IN','LINK_DELIVERABLE')",
            name="ck_gmail_vikunja_operation_kind",
        ),
        sa.CheckConstraint(
            "status IN ('PENDING','ATTEMPTING','APPLIED','UNCERTAIN','REVIEW')",
            name="ck_gmail_vikunja_operation_status",
        ),
        sa.UniqueConstraint("stable_key", name="uq_gmail_vikunja_operation_key"),
    )
    op.create_table(
        "gmail_vikunja_event",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("source_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("revision_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("binding_id", postgresql.UUID(as_uuid=True)),
        sa.Column("message_id", sa.String(160), nullable=False),
        sa.Column("thread_id", sa.String(160), nullable=False),
        sa.Column("event_key", sa.String(400), nullable=False),
        sa.Column("direction", sa.String(3), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("vikunja_comment_id", sa.BigInteger()),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("direction = 'IN'", name="ck_gmail_vikunja_event_inbound_only"),
        sa.CheckConstraint(
            "status IN ('PENDING','DELIVERED','UNCERTAIN','REVIEW')",
            name="ck_gmail_vikunja_event_status",
        ),
        sa.ForeignKeyConstraint(["binding_id"], ["gmail_vikunja_case_binding.id"]),
        sa.ForeignKeyConstraint(
            ["source_id", "revision_id"],
            ["source_record_revision.source_id", "source_record_revision.id"],
            name="fk_gmail_vikunja_event_revision",
        ),
        sa.UniqueConstraint("source_id", "message_id", name="uq_gmail_vikunja_event_message"),
        sa.UniqueConstraint("event_key", name="uq_gmail_vikunja_event_key"),
    )


def downgrade() -> None:
    op.execute("""
    DO $guard$ BEGIN
      IF EXISTS (SELECT 1 FROM gmail_vikunja_sync_checkpoint LIMIT 1)
         OR EXISTS (SELECT 1 FROM gmail_vikunja_case_binding LIMIT 1)
         OR EXISTS (SELECT 1 FROM gmail_vikunja_operation LIMIT 1)
         OR EXISTS (SELECT 1 FROM gmail_vikunja_event LIMIT 1) THEN
        RAISE EXCEPTION 'refusing to drop non-empty Gmail Vikunja ledgers';
      END IF;
    END $guard$;
    """)
    op.drop_table("gmail_vikunja_event")
    op.drop_table("gmail_vikunja_operation")
    op.drop_table("gmail_vikunja_case_binding")
    op.drop_table("gmail_vikunja_sync_checkpoint")
    # Cluster-wide credentials are operator-owned and intentionally survive schema rollback.
