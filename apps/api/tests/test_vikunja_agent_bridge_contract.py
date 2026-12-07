from __future__ import annotations

import uuid

import pytest
from sqlalchemy import CheckConstraint, ForeignKeyConstraint, UniqueConstraint

from app.vikunja_agent_bridge.contract import (
    BridgeMode,
    decide_baseline,
    effective_mute,
    plan_unmute_rebaseline,
)
from app.vikunja_agent_bridge.models import (
    VikunjaBridgeInbox,
    VikunjaBridgeOutbox,
    VikunjaBridgeRun,
    VikunjaTaskBinding,
)

pytestmark = pytest.mark.no_db


def test_bridge_schema_has_durable_idempotency_constraints() -> None:
    inbox_uniques = {
        tuple(constraint.columns.keys())
        for constraint in VikunjaBridgeInbox.__table__.constraints
        if isinstance(constraint, UniqueConstraint)
    }
    binding_uniques = {
        tuple(constraint.columns.keys())
        for constraint in VikunjaTaskBinding.__table__.constraints
        if isinstance(constraint, UniqueConstraint)
    }
    outbox_uniques = {
        tuple(constraint.columns.keys())
        for constraint in VikunjaBridgeOutbox.__table__.constraints
        if isinstance(constraint, UniqueConstraint)
    }

    assert ("instance_key", "comment_id") in inbox_uniques
    assert ("instance_key", "task_id") in binding_uniques
    assert ("delivery_marker",) in outbox_uniques


def test_task_binding_uses_random_opaque_session_id() -> None:
    first = VikunjaTaskBinding(instance_key="local", project_id=1, task_id=42, profile="coop")
    second = VikunjaTaskBinding(instance_key="local", project_id=1, task_id=43, profile="coop")

    assert uuid.UUID(first.session_id)
    assert uuid.UUID(second.session_id)
    assert first.session_id != second.session_id
    assert first.session_id != str(first.task_id)


def test_baseline_never_catches_up_existing_comments() -> None:
    decision = decide_baseline(
        mode=BridgeMode.BASELINE,
        comment_id=100,
        watermark=None,
        muted=False,
    )

    assert decision.store_as_seen is True
    assert decision.enqueue is False
    assert decision.reason == "baseline_no_catch_up"


def test_shadow_records_new_comment_without_run_or_delivery() -> None:
    decision = decide_baseline(
        mode=BridgeMode.SHADOW,
        comment_id=101,
        watermark=100,
        muted=False,
    )

    assert decision.store_as_seen is True
    assert decision.enqueue is False
    assert decision.reason == "shadow_no_execution"


def test_mute_and_unmute_require_rebaseline() -> None:
    assert effective_mute(task_muted=False, inherited_master_muted=True, topology_known=True)
    with pytest.raises(ValueError, match="mute_topology_unknown"):
        effective_mute(task_muted=False, inherited_master_muted=False, topology_known=False)

    plan = plan_unmute_rebaseline(
        current_generation=4,
        latest_comment_id=102,
    )
    assert plan.generation == 5
    assert plan.baseline_comment_id == 102
    assert plan.invalidate_pending_runs is True
    assert plan.invalidate_outbox is True
    assert plan.invalidate_approvals is True

    muted = decide_baseline(
        mode=BridgeMode.REPLY_ONLY,
        comment_id=102,
        watermark=100,
        muted=True,
    )
    unmuted_old = decide_baseline(
        mode=BridgeMode.REPLY_ONLY,
        comment_id=102,
        watermark=102,
        muted=False,
    )

    assert muted.enqueue is False
    assert muted.reason == "muted"
    assert unmuted_old.enqueue is False
    assert unmuted_old.reason == "already_baselined"


def test_run_ledger_requires_expected_profile_session_and_binding_generation() -> None:
    columns = VikunjaBridgeRun.__table__.columns
    assert columns["expected_profile"].nullable is False
    assert columns["expected_session_id"].nullable is False
    assert columns["binding_generation"].nullable is False


def test_bridge_schema_enforces_cross_ledger_bindings_and_all_digests() -> None:
    inbox_uniques = {
        tuple(constraint.columns.keys())
        for constraint in VikunjaBridgeInbox.__table__.constraints
        if isinstance(constraint, UniqueConstraint)
    }
    binding_uniques = {
        tuple(constraint.columns.keys())
        for constraint in VikunjaTaskBinding.__table__.constraints
        if isinstance(constraint, UniqueConstraint)
    }
    run_uniques = {
        tuple(constraint.columns.keys())
        for constraint in VikunjaBridgeRun.__table__.constraints
        if isinstance(constraint, UniqueConstraint)
    }
    run_foreign_keys = {
        (
            tuple(constraint.column_keys),
            tuple(element.target_fullname for element in constraint.elements),
        )
        for constraint in VikunjaBridgeRun.__table__.constraints
        if isinstance(constraint, ForeignKeyConstraint)
    }
    outbox_foreign_keys = {
        (
            tuple(constraint.column_keys),
            tuple(element.target_fullname for element in constraint.elements),
        )
        for constraint in VikunjaBridgeOutbox.__table__.constraints
        if isinstance(constraint, ForeignKeyConstraint)
    }
    run_checks = {
        str(constraint.sqltext)
        for constraint in VikunjaBridgeRun.__table__.constraints
        if isinstance(constraint, CheckConstraint)
    }

    assert ("id", "instance_key", "task_id") in inbox_uniques
    assert ("id", "instance_key", "task_id", "generation") in binding_uniques
    assert ("id", "task_id") in run_uniques
    assert (
        ("inbox_id", "instance_key", "task_id"),
        (
            "vikunja_bridge_inbox.id",
            "vikunja_bridge_inbox.instance_key",
            "vikunja_bridge_inbox.task_id",
        ),
    ) in run_foreign_keys
    assert (
        ("binding_id", "instance_key", "task_id", "binding_generation"),
        (
            "vikunja_task_binding.id",
            "vikunja_task_binding.instance_key",
            "vikunja_task_binding.task_id",
            "vikunja_task_binding.generation",
        ),
    ) in run_foreign_keys
    assert (
        ("run_id", "task_id"),
        ("vikunja_bridge_run.id", "vikunja_bridge_run.task_id"),
    ) in outbox_foreign_keys
    assert "output_digest IS NULL OR output_digest ~ '^[0-9a-f]{64}$'" in run_checks
