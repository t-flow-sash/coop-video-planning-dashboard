from __future__ import annotations

import ast
import hashlib
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import CheckConstraint, UniqueConstraint

from app.gmail_vikunja_database_access import (
    INSERT_TABLES as WRITER_INSERT_TABLES,
)
from app.gmail_vikunja_database_access import (
    READ_TABLES as WRITER_READ_TABLES,
)
from app.gmail_vikunja_database_access import (
    UPDATE_TABLES as WRITER_UPDATE_TABLES,
)
from app.gmail_vikunja_database_access import writer_password_from_urls
from app.gmail_vikunja_sync.contract import (
    CaseShape,
    FieldState,
    SemanticEvent,
    SyncMode,
    build_plan,
    event_key,
)
from app.gmail_vikunja_sync.models import (
    GmailVikunjaCaseBinding,
    GmailVikunjaEvent,
    GmailVikunjaOperation,
    GmailVikunjaSyncCheckpoint,
)

pytestmark = pytest.mark.no_db


def _event(**overrides: object) -> SemanticEvent:
    values: dict[str, object] = {
        "source_id": "11111111-1111-1111-1111-111111111111",
        "revision_id": "22222222-2222-2222-2222-222222222222",
        "track_key": "track.safe-1",
        "record_key": "coop.safe-1",
        "coop_id": "33333333-3333-3333-3333-333333333333",
        "message_id": "gmail-message-1",
        "thread_id": "gmail-thread-1",
        "observed_at": datetime(2026, 12, 8, 8, 0, tzinfo=UTC),
        "outcome": "CREATED",
        "title": "Reviewed cooperation",
        "shape": CaseShape.SINGLE,
        "fields": {
            "status": FieldState(value="NEW", baseline=None, local=None),
            "deadline": FieldState(value=None, baseline=None, local=None),
        },
        "deliverables": (),
        "master_track_key": None,
        "muted": False,
        "topology_known": True,
    }
    values.update(overrides)
    return SemanticEvent(**values)  # type: ignore[arg-type]


def test_baseline_marks_current_event_seen_without_task_or_comment_write() -> None:
    plan = build_plan(_event(), mode=SyncMode.BASELINE, existing=None)

    assert plan.checkpoint is True
    assert plan.operations == ()
    assert plan.disposition == "BASELINED"


def test_shadow_produces_the_same_candidate_without_writes() -> None:
    live = build_plan(_event(), mode=SyncMode.LIVE, existing=None)
    shadow = build_plan(_event(), mode=SyncMode.SHADOW, existing=None)

    assert shadow.candidate_digest == live.candidate_digest
    assert shadow.operations == ()
    assert shadow.disposition == "SHADOW_CREATE"


def test_stable_case_identity_binds_the_ingestion_source() -> None:
    first = build_plan(_event(), mode=SyncMode.LIVE, existing=None)
    second = build_plan(
        _event(source_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
        mode=SyncMode.LIVE,
        existing=None,
    )

    assert first.operations[0].stable_key != second.operations[0].stable_key
    assert _event().source_id in first.operations[0].stable_key
    assert f"case_id: coop:gmail:{_event().source_id}:track.safe-1" in str(
        first.operations[0].payload["description"]
    )


def test_new_single_case_creates_one_task_and_one_inbound_event() -> None:
    plan = build_plan(_event(), mode=SyncMode.LIVE, existing=None)

    assert [operation.kind for operation in plan.operations] == ["CREATE_TASK", "APPEND_IN"]
    assert (
        plan.operations[0].stable_key
        == "case:11111111-1111-1111-1111-111111111111:track.safe-1:create"
    )
    assert plan.operations[1].stable_key == event_key(
        "11111111-1111-1111-1111-111111111111", "gmail-message-1"
    )
    assert "unsent" in plan.operations[0].payload["description"].casefold()
    assert plan.operations[1].payload["direction"] == "IN"


def test_existing_case_updates_same_task_and_replay_is_stable() -> None:
    existing = {
        "task_id": 44,
        "shape": "SINGLE",
        "task_snapshot_sha256": hashlib.sha256(b"old").hexdigest(),
        "fields": {"status": "NEW", "deadline": None},
        "source_revision_id": "older-revision",
    }
    plan = build_plan(_event(outcome="UPDATED"), mode=SyncMode.LIVE, existing=existing)
    replay = build_plan(_event(outcome="UPDATED"), mode=SyncMode.LIVE, existing=existing)

    assert [operation.kind for operation in plan.operations] == ["UPDATE_TASK", "APPEND_IN"]
    assert plan.operations[0].task_id == 44
    assert plan.candidate_digest == replay.candidate_digest
    assert plan.operations == replay.operations


def test_identical_source_revision_is_a_zero_mutation_replay() -> None:
    existing = {
        "task_id": 44,
        "shape": "SINGLE",
        "task_snapshot_sha256": hashlib.sha256(b"same").hexdigest(),
        "fields": {"status": "NEW", "deadline": None},
        "source_revision_id": "22222222-2222-2222-2222-222222222222",
        "event_keys": [event_key("11111111-1111-1111-1111-111111111111", "gmail-message-1")],
    }

    plan = build_plan(_event(), mode=SyncMode.LIVE, existing=existing)

    assert plan.operations == ()
    assert plan.disposition == "UNCHANGED"


def test_local_field_conflict_preserves_local_value_and_requires_review() -> None:
    event = _event(
        outcome="UPDATED",
        fields={"status": FieldState(value="CONFIRMED", baseline="NEW", local="NEGOTIATING")},
    )
    existing = {
        "task_id": 44,
        "shape": "SINGLE",
        "task_snapshot_sha256": hashlib.sha256(b"local").hexdigest(),
        "fields": {"status": "NEGOTIATING"},
        "source_revision_id": "older-revision",
    }

    plan = build_plan(event, mode=SyncMode.LIVE, existing=existing)

    assert plan.disposition == "REVIEW_FIELD_CONFLICT"
    assert [operation.kind for operation in plan.operations] == ["MARK_REVIEW", "APPEND_IN"]
    assert plan.operations[0].payload["conflict_fields"] == ["status"]
    assert plan.operations[0].payload["preserved_fields"] == {"status": "NEGOTIATING"}


def test_package_requires_exact_master_and_deliverables() -> None:
    ambiguous = _event(shape=CaseShape.PACKAGE, deliverables=(), topology_known=False)
    with pytest.raises(ValueError, match="package_topology_unknown"):
        build_plan(ambiguous, mode=SyncMode.LIVE, existing=None)

    package = _event(
        shape=CaseShape.PACKAGE,
        deliverables=("video-1", "short-1"),
        topology_known=True,
    )
    plan = build_plan(package, mode=SyncMode.LIVE, existing=None)
    assert [operation.kind for operation in plan.operations] == [
        "CREATE_MASTER",
        "CREATE_DELIVERABLE",
        "LINK_DELIVERABLE",
        "CREATE_DELIVERABLE",
        "LINK_DELIVERABLE",
        "APPEND_IN",
    ]
    assert all(
        operation.payload.get("ha_parent") is None
        for operation in plan.operations
        if operation.kind in {"CREATE_MASTER", "CREATE_DELIVERABLE"}
    )
    deliverable_operations = [
        operation for operation in plan.operations if operation.kind == "CREATE_DELIVERABLE"
    ]
    assert all(
        "master_case_id:" in operation.payload["description"]
        for operation in deliverable_operations
    )


def test_semantic_review_creates_actionable_task_and_review_comment() -> None:
    plan = build_plan(_event(outcome="REVIEW"), mode=SyncMode.LIVE, existing=None)

    assert [operation.kind for operation in plan.operations] == [
        "CREATE_TASK",
        "MARK_REVIEW",
        "APPEND_IN",
    ]
    assert plan.operations[1].payload["event_key"].startswith("gmail:")
    assert "[REVIEW]" in plan.operations[1].payload["comment"]


def test_candidate_digest_binds_title_and_timestamp() -> None:
    original = _event()
    renamed = replace(original, title="A different reviewed title")
    later = replace(original, observed_at=datetime(2026, 12, 8, 11, 0, tzinfo=UTC))

    original_digest = build_plan(original, mode=SyncMode.SHADOW, existing=None).candidate_digest

    assert (
        build_plan(renamed, mode=SyncMode.SHADOW, existing=None).candidate_digest != original_digest
    )
    assert (
        build_plan(later, mode=SyncMode.SHADOW, existing=None).candidate_digest != original_digest
    )


def test_package_plan_links_each_deliverable_to_master() -> None:
    plan = build_plan(
        _event(shape=CaseShape.PACKAGE, deliverables=("Video", "Short")),
        mode=SyncMode.LIVE,
        existing=None,
    )

    assert [operation.kind for operation in plan.operations].count("LINK_DELIVERABLE") == 2
    assert [
        operation.payload["deliverable_key"]
        for operation in plan.operations
        if operation.kind == "LINK_DELIVERABLE"
    ] == [
        "Video",
        "Short",
    ]


def test_mute_does_not_block_inbound_but_no_outbound_operation_exists() -> None:
    plan = build_plan(_event(muted=True), mode=SyncMode.LIVE, existing=None)

    assert "APPEND_IN" in {operation.kind for operation in plan.operations}
    assert not any(
        "OUT" in operation.kind or "DRAFT" in operation.kind for operation in plan.operations
    )


def test_outbound_semantic_events_are_rejected() -> None:
    with pytest.raises(ValueError, match="outbound_not_supported"):
        build_plan(_event(outcome="SENT"), mode=SyncMode.LIVE, existing=None)


def test_schema_has_stable_case_event_operation_and_checkpoint_uniqueness() -> None:
    def uniques(model: type[object]) -> set[tuple[str, ...]]:
        return {
            tuple(constraint.columns.keys())
            for constraint in model.__table__.constraints  # type: ignore[attr-defined]
            if isinstance(constraint, UniqueConstraint)
        }

    assert ("source_id", "track_key") in uniques(GmailVikunjaCaseBinding)
    assert ("source_id", "message_id") in uniques(GmailVikunjaEvent)
    assert ("stable_key",) in uniques(GmailVikunjaOperation)
    assert tuple(column.name for column in GmailVikunjaSyncCheckpoint.__table__.primary_key) == (
        "source_id",
    )
    event_checks = {
        str(constraint.sqltext)
        for constraint in GmailVikunjaEvent.__table__.constraints
        if isinstance(constraint, CheckConstraint)
    }
    assert "direction = 'IN'" in event_checks
    assert hasattr(GmailVikunjaOperation, "payload")
    assert hasattr(GmailVikunjaSyncCheckpoint, "shadow_consecutive_matches")


def test_runtime_module_has_no_gmail_calendar_discord_or_outbound_capability() -> None:
    root = Path(__file__).parents[1] / "app" / "gmail_vikunja_sync"
    forbidden_imports = {"smtplib", "googleapiclient", "discord", "app.ingestion.gmail"}
    forbidden_calls = {"send", "send_message", "create_event", "draft"}
    for path in root.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        imported = {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.Import, ast.ImportFrom))
            for alias in node.names
        }
        calls = {
            node.func.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        }
        assert not forbidden_imports.intersection(imported), path
        assert not forbidden_calls.intersection(calls), path


def test_dedicated_writer_role_is_allowlisted_and_has_no_transport_tables() -> None:
    assert set(WRITER_INSERT_TABLES) == {
        "gmail_vikunja_case_binding",
        "gmail_vikunja_event",
        "gmail_vikunja_operation",
        "gmail_vikunja_sync_checkpoint",
    }
    assert set(WRITER_UPDATE_TABLES) == {
        "gmail_vikunja_sync_checkpoint",
        "gmail_vikunja_case_binding",
        "gmail_vikunja_operation",
    }
    assert "source_record_revision" in WRITER_READ_TABLES
    assert all("gmail" not in table or "vikunja" in table for table in WRITER_INSERT_TABLES)
    assert (
        writer_password_from_urls(
            "postgresql+psycopg://coop:admin@postgres:5432/coop",
            "postgresql+psycopg://gmail_vikunja_writer:writer@postgres:5432/coop",
        )
        == "writer"
    )
    with pytest.raises(RuntimeError, match="writer database URL"):
        writer_password_from_urls(
            "postgresql+psycopg://coop:shared@postgres:5432/coop",
            "postgresql+psycopg://gmail_vikunja_writer:shared@postgres:5432/coop",
        )
