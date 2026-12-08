from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from app.gmail_vikunja_sync.contract import SyncMode, build_plan
from app.gmail_vikunja_sync.worker import (
    ensure_candidate_window_complete,
    initial_checkpoint_mode,
    operation_dispatch_allowed,
    operation_dispatch_identity_gate,
    semantic_event_from_rows,
    validate_mode_transition,
)
from app.models import Coop, SemanticMessageState, SemanticTrackRoute, SourceRecordRevision

pytestmark = pytest.mark.no_db


def _rows(*, outcome: str = "CREATED", labels: list[str] | None = None) -> tuple[object, ...]:
    source_id = uuid.uuid4()
    revision = SourceRecordRevision(
        id=uuid.uuid4(),
        source_id=source_id,
        source_record_id=uuid.uuid4(),
        content_hash="a" * 64,
        metadata_json={
            "message_id": "message-1",
            "thread_id": "thread-1",
            "label_ids": labels or ["INBOX"],
        },
        observed_at=datetime(2026, 12, 8, 8, 0, tzinfo=UTC),
    )
    route = SemanticTrackRoute(
        thread_record_id=uuid.uuid4(),
        source_id=source_id,
        track_key="track.safe-1",
        record_key="coop.safe-1",
        title="Reviewed cooperation",
    )
    coop = Coop(
        id=uuid.uuid4(),
        record_key="coop.safe-1",
        title="Reviewed cooperation",
        status="NEW",
        priority="P1",
        needs_review=False,
        deliverables=None,
    )
    state = SemanticMessageState(
        revision_id=revision.id,
        source_record_id=revision.source_record_id,
        source_id=source_id,
        outcome=outcome,
        reason_code="mutual_evidence",
        provenance={
            "route": {
                "thread_record_id": str(route.thread_record_id),
                "track_key": route.track_key,
                "record_key": route.record_key,
                "expected_coop_id": None,
            },
            "applied_fields": {"status": "NEW", "deadline": None},
            "conflict_fields": [],
        },
    )
    return state, revision, route, coop


def test_semantic_created_row_becomes_inbound_single_event() -> None:
    event = semantic_event_from_rows(*_rows())

    assert event is not None
    assert event.outcome == "CREATED"
    assert event.message_id == "message-1"
    assert event.thread_id == "thread-1"
    assert event.track_key == "track.safe-1"
    assert event.shape.value == "SINGLE"


def test_sent_and_draft_messages_are_never_imported() -> None:
    assert semantic_event_from_rows(*_rows(labels=["SENT"])) is None
    assert semantic_event_from_rows(*_rows(labels=["DRAFT"])) is None


def test_conflicts_carry_current_local_value_without_overwrite() -> None:
    state, revision, route, coop = _rows(outcome="UPDATED")
    state.provenance = {
        **state.provenance,
        "applied_fields": {},
        "conflict_fields": ["status"],
        "proposed_fields": {"status": "CONFIRMED"},
        "field_baselines": {"status": "NEW"},
    }
    coop.status = "NEGOTIATING"

    event = semantic_event_from_rows(state, revision, route, coop)

    assert event is not None
    assert event.fields["status"].baseline == "NEW"
    assert event.fields["status"].local == "NEGOTIATING"
    assert event.fields["status"].value == "CONFIRMED"


def test_explicit_mute_evidence_is_preserved_without_enabling_outbound() -> None:
    state, revision, route, coop = _rows()
    state.provenance = {**state.provenance, "muted": True}

    event = semantic_event_from_rows(state, revision, route, coop)

    assert event is not None
    assert event.muted is True
    plan = build_plan(event, mode=SyncMode.LIVE, existing=None)
    assert "muted: true" in plan.operations[0].payload["description"]
    assert not any("OUT" in operation.kind for operation in plan.operations)


def test_uncertain_operation_is_never_dispatched_again() -> None:
    assert operation_dispatch_allowed("PENDING") is True
    assert operation_dispatch_allowed("UNCERTAIN") is False
    assert operation_dispatch_allowed("ATTEMPTING") is False
    assert operation_dispatch_allowed("APPLIED") is False


def test_first_run_is_always_no_catch_up_baseline() -> None:
    assert initial_checkpoint_mode(SyncMode.LIVE) is SyncMode.BASELINE
    assert initial_checkpoint_mode(SyncMode.SHADOW) is SyncMode.BASELINE


def test_existing_checkpoint_cannot_rebaseline_or_skip_shadows() -> None:
    with pytest.raises(ValueError, match="baseline_reentry_forbidden"):
        validate_mode_transition(SyncMode.SHADOW, SyncMode.BASELINE)
    with pytest.raises(ValueError, match="shadow_gate_not_satisfied"):
        validate_mode_transition(SyncMode.BASELINE, SyncMode.LIVE)
    validate_mode_transition(SyncMode.BASELINE, SyncMode.SHADOW)


def test_shadow_candidate_window_must_be_complete() -> None:
    ensure_candidate_window_complete(25)
    with pytest.raises(ValueError, match="candidate_window_incomplete"):
        ensure_candidate_window_complete(26)


def test_dispatch_re_attests_identity_and_control_plane() -> None:
    class Client:
        calls = 0

        def attest(self) -> None:
            self.calls += 1

    client = Client()
    operation_dispatch_identity_gate(client)  # type: ignore[arg-type]
    assert client.calls == 1


def test_changed_route_or_followup_is_rejected_at_writer_handoff() -> None:
    state, revision, route, coop = _rows()
    state.provenance = {
        **state.provenance,
        "route": {**state.provenance["route"], "record_key": "changed"},
    }
    with pytest.raises(ValueError, match="semantic_route_changed"):
        semantic_event_from_rows(state, revision, route, coop)

    state, revision, route, coop = _rows()
    state.provenance = {**state.provenance, "followup": {"reason_code": "changed"}}
    with pytest.raises(ValueError, match="semantic_followup_pending"):
        semantic_event_from_rows(state, revision, route, coop)


def test_package_deliverables_are_exact_and_empty_package_is_review() -> None:
    state, revision, route, coop = _rows()
    coop.deliverables = [
        {"key": "video-1", "title": "Video 1", "fulfilled": False},
        {"key": "old", "title": "Historic", "fulfilled": True},
    ]
    event = semantic_event_from_rows(state, revision, route, coop)
    assert event is not None
    assert event.shape.value == "PACKAGE"
    assert event.deliverables == ("video-1",)

    coop.deliverables = [{"title": "missing stable key", "fulfilled": False}]
    with pytest.raises(ValueError, match="deliverables_invalid"):
        semantic_event_from_rows(state, revision, route, coop)
