"""Scheduled Gmail evidence to Vikunja intake worker.

The metadata and semantic workers remain the only Gmail clients. This worker
consumes their durable database decisions and can call Vikunja only.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from dataclasses import replace
from functools import partial
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy import and_, or_, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.db import engine as default_engine
from app.gmail_vikunja_sync.contract import (
    CaseShape,
    FieldState,
    SemanticEvent,
    SyncMode,
    build_plan,
)
from app.gmail_vikunja_sync.models import (
    GmailVikunjaCaseBinding,
    GmailVikunjaEvent,
    GmailVikunjaOperation,
    GmailVikunjaSyncCheckpoint,
)
from app.gmail_vikunja_sync.runtime import (
    RuntimeConfig,
    VikunjaIntakeClient,
    classify_cli_preflight,
)
from app.models import (
    Coop,
    ReviewedDomainTrack,
    SemanticMessageState,
    SemanticTrackRoute,
    SourceRecord,
    SourceRecordRevision,
)

_MAX_BATCH = 25


def operation_dispatch_allowed(status: str) -> bool:
    """Only a never-attempted operation may cause an external mutation."""
    return status == "PENDING"


def _stable_deliverables(raw: list[dict[str, Any]] | None) -> tuple[str, ...]:
    if not raw:
        return ()
    result: list[str] = []
    for item in raw:
        if item.get("fulfilled") is True:
            continue
        key = item.get("key")
        if not isinstance(key, str) or not key or len(key) > 160:
            raise ValueError("deliverables_invalid")
        result.append(key)
    if len(set(result)) != len(result):
        raise ValueError("deliverables_invalid")
    return tuple(result)


def semantic_event_from_rows(
    state: SemanticMessageState,
    revision: SourceRecordRevision,
    route: SemanticTrackRoute,
    coop: Coop,
) -> SemanticEvent | None:
    metadata = revision.metadata_json
    labels = metadata.get("label_ids")
    if not isinstance(labels, list) or not all(isinstance(item, str) for item in labels):
        raise ValueError("revision_labels_invalid")
    if {item.upper() for item in labels}.intersection({"SENT", "DRAFT"}):
        return None
    message_id = metadata.get("message_id")
    thread_id = metadata.get("thread_id")
    if (
        not isinstance(message_id, str)
        or not message_id
        or not isinstance(thread_id, str)
        or not thread_id
        or state.source_id != revision.source_id
        or route.source_id != revision.source_id
        or route.record_key != coop.record_key
    ):
        raise ValueError("revision_identity_invalid")
    provenance = state.provenance
    if "followup" in provenance:
        raise ValueError("semantic_followup_pending")
    expected_route = {
        "thread_record_id": str(route.thread_record_id),
        "track_key": route.track_key,
        "record_key": route.record_key,
        "expected_coop_id": str(route.expected_coop_id) if route.expected_coop_id else None,
    }
    if provenance.get("route") != expected_route or (
        route.expected_coop_id is not None and route.expected_coop_id != coop.id
    ):
        raise ValueError("semantic_route_changed")
    muted = provenance.get("muted", False)
    if not isinstance(muted, bool):
        raise ValueError("semantic_mute_invalid")
    applied = provenance.get("applied_fields", {})
    proposed = provenance.get("proposed_fields", {})
    baselines = provenance.get("field_baselines", {})
    conflict_fields = provenance.get("conflict_fields", [])
    if not all(
        isinstance(value, dict) for value in (applied, proposed, baselines)
    ) or not isinstance(conflict_fields, list):
        raise ValueError("semantic_provenance_invalid")
    fields: dict[str, FieldState] = {}
    for key in sorted(set(applied) | set(proposed) | set(conflict_fields)):
        if not isinstance(key, str) or not hasattr(coop, key):
            raise ValueError("semantic_field_invalid")
        value = proposed[key] if key in proposed else applied.get(key)
        fields[key] = FieldState(value=value, baseline=baselines.get(key), local=getattr(coop, key))
    deliverables = _stable_deliverables(coop.deliverables)
    shape = CaseShape.PACKAGE if deliverables else CaseShape.SINGLE
    observed_at = revision.observed_at
    if observed_at.tzinfo is None:
        raise ValueError("revision_time_invalid")
    return SemanticEvent(
        source_id=str(revision.source_id),
        revision_id=str(revision.id),
        track_key=route.track_key,
        record_key=route.record_key,
        coop_id=str(coop.id),
        message_id=message_id,
        thread_id=thread_id,
        observed_at=observed_at,
        outcome=state.outcome,
        title=route.title,
        shape=shape,
        fields=fields,
        deliverables=deliverables,
        master_track_key=None,
        muted=muted,
        topology_known=True,
    )


def _config_from_env() -> RuntimeConfig:
    return RuntimeConfig(
        mode=os.environ.get("GMAIL_VIKUNJA_MODE", ""),
        armed=os.environ.get("GMAIL_VIKUNJA_ARMED") == "true",
        base_url=os.environ.get("VIKUNJA_URL", ""),
        base_url_sha256=os.environ.get("VIKUNJA_URL_SHA256", ""),
        token=os.environ.get("VIKUNJA_TOKEN", ""),
        bot_user_id=int(os.environ.get("VIKUNJA_BOT_USER_ID", "0")),
        bot_username_sha256=os.environ.get("VIKUNJA_BOT_USERNAME_SHA256", ""),
        project_id=int(os.environ.get("VIKUNJA_PROJECT_ID", "0")),
        view_id=int(os.environ.get("VIKUNJA_VIEW_ID", "0")),
        default_bucket_id=int(os.environ.get("VIKUNJA_DEFAULT_BUCKET_ID", "0")),
        review_label_id=int(os.environ.get("VIKUNJA_REVIEW_LABEL_ID", "0")),
        instance_key=os.environ.get("VIKUNJA_INSTANCE_KEY", ""),
        source_id=os.environ.get("GMAIL_VIKUNJA_SOURCE_ID", ""),
        source_revision=os.environ.get("GMAIL_VIKUNJA_SOURCE_REVISION", ""),
        approved_source_revision=os.environ.get("GMAIL_VIKUNJA_APPROVED_SOURCE_REVISION", ""),
    )


def _existing(binding: GmailVikunjaCaseBinding | None, events: list[str]) -> dict[str, Any] | None:
    if binding is None:
        return None
    return {
        "task_id": binding.task_id,
        "shape": binding.shape,
        "task_snapshot_sha256": binding.task_snapshot_sha256,
        "fields": binding.field_baselines,
        "source_revision_id": str(binding.source_revision_id),
        "event_keys": events,
    }


def _payload_digest(payload: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def _rows(
    session: Session, source_id: UUID, checkpoint: GmailVikunjaSyncCheckpoint
) -> list[tuple[Any, ...]]:
    statement = (
        select(SemanticMessageState, SourceRecordRevision)
        .join(SourceRecordRevision, SourceRecordRevision.id == SemanticMessageState.revision_id)
        .where(
            SemanticMessageState.source_id == source_id,
            SemanticMessageState.outcome.in_(("CREATED", "UPDATED", "UNCHANGED", "REVIEW")),
        )
        .order_by(SourceRecordRevision.observed_at, SourceRecordRevision.id)
        .limit(_MAX_BATCH + 1)
    )
    cursor_id = checkpoint.last_success_revision_id or checkpoint.baseline_revision_id
    cursor_observed_at = checkpoint.baseline_observed_at
    if checkpoint.last_success_revision_id is not None:
        cursor_observed_at = session.scalar(
            select(SourceRecordRevision.observed_at).where(
                SourceRecordRevision.id == checkpoint.last_success_revision_id,
                SourceRecordRevision.source_id == source_id,
            )
        )
        if cursor_observed_at is None:
            raise ValueError("checkpoint_cursor_invalid")
    if cursor_observed_at is not None and cursor_id is not None:
        statement = statement.where(
            or_(
                SourceRecordRevision.observed_at > cursor_observed_at,
                and_(
                    SourceRecordRevision.observed_at == cursor_observed_at,
                    SourceRecordRevision.id > cursor_id,
                ),
            )
        )
    return list(session.execute(statement).all())


def _resolve(
    session: Session, state: SemanticMessageState, revision: SourceRecordRevision
) -> tuple[SemanticTrackRoute, Coop] | None:
    thread_id = revision.metadata_json.get("thread_id")
    if not isinstance(thread_id, str):
        return None
    thread = session.scalar(
        select(SourceRecord).where(
            SourceRecord.source_id == revision.source_id,
            SourceRecord.record_type == "GMAIL_THREAD",
            SourceRecord.external_id == thread_id,
        )
    )
    route = session.get(SemanticTrackRoute, thread.id) if thread else None
    if route is None:
        return None
    link = session.get(ReviewedDomainTrack, route.track_key)
    coop = session.get(Coop, link.coop_id) if link and link.coop_id else None
    if coop is None:
        return None
    return route, coop


def _stage(session: Session, plan_digest: str, operation: Any) -> GmailVikunjaOperation:
    row = session.scalar(
        select(GmailVikunjaOperation).where(
            GmailVikunjaOperation.stable_key == operation.stable_key
        )
    )
    payload = json.loads(json.dumps(operation.payload, sort_keys=True, default=str))
    payload_digest = _payload_digest(payload)
    if row is not None:
        if row.kind != operation.kind:
            raise ValueError("operation_key_collision")
        if row.status not in {"ATTEMPTING", "UNCERTAIN"} and (
            row.payload_digest != payload_digest or row.candidate_digest != plan_digest
        ):
            raise ValueError("operation_key_collision")
        if row.payload_digest != _payload_digest(row.payload):
            raise ValueError("operation_commitment_invalid")
        return row
    row = GmailVikunjaOperation(
        stable_key=operation.stable_key,
        kind=operation.kind,
        candidate_digest=plan_digest,
        payload_digest=payload_digest,
        payload=payload,
        status="PENDING",
        task_id=operation.task_id,
    )
    session.add(row)
    session.flush()
    return row


def _mark_operation_local(
    session: Session,
    stable_key: str,
    *,
    task_id: int | None,
    remote_id: int | None = None,
    review: bool = False,
) -> None:
    row = session.scalar(
        select(GmailVikunjaOperation).where(GmailVikunjaOperation.stable_key == stable_key)
    )
    if row is None:
        raise ValueError("operation_missing")
    row.status = "REVIEW" if review else "APPLIED"
    row.task_id = task_id
    row.remote_id = remote_id


def initial_checkpoint_mode(requested: SyncMode) -> SyncMode:
    del requested
    return SyncMode.BASELINE


def validate_mode_transition(stored: SyncMode, requested: SyncMode) -> None:
    if requested is SyncMode.BASELINE:
        raise ValueError("baseline_reentry_forbidden")
    if stored is SyncMode.BASELINE and requested is not SyncMode.SHADOW:
        raise ValueError("shadow_gate_not_satisfied")
    if stored is SyncMode.LIVE and requested is not SyncMode.LIVE:
        raise ValueError("mode_regression_forbidden")


def ensure_candidate_window_complete(row_count: int) -> None:
    if row_count > _MAX_BATCH:
        raise ValueError("candidate_window_incomplete")


def operation_dispatch_identity_gate(client: VikunjaIntakeClient) -> None:
    client.attest()


def _persist_operation_remote_id(engine: Engine, stable_key: str, remote_id: int) -> None:
    with Session(engine) as session, session.begin():
        row = session.scalar(
            select(GmailVikunjaOperation).where(GmailVikunjaOperation.stable_key == stable_key)
        )
        if row is None or row.status not in {"ATTEMPTING", "UNCERTAIN"}:
            raise ValueError("operation_claim_invalid")
        if row.remote_id is not None and row.remote_id != remote_id:
            raise ValueError("operation_remote_id_conflict")
        row.remote_id = remote_id


def _handoff_digest(*rows: Any) -> str:
    snapshot = [
        {column.key: getattr(row, column.key) for column in row.__table__.columns} for row in rows
    ]
    return hashlib.sha256(
        json.dumps(snapshot, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def _revalidate_planned_event(
    session: Session, event: SemanticEvent, expected_handoff_digest: str
) -> None:
    revision_id = UUID(event.revision_id)
    state = session.get(SemanticMessageState, revision_id)
    revision = session.get(SourceRecordRevision, revision_id)
    if state is None or revision is None:
        raise ValueError("writer_handoff_changed")
    resolved = _resolve(session, state, revision)
    if resolved is None:
        raise ValueError("writer_handoff_changed")
    route, coop = resolved
    current = semantic_event_from_rows(state, revision, route, coop)
    if current != event or _handoff_digest(state, revision, route, coop) != expected_handoff_digest:
        raise ValueError("writer_handoff_changed")


def _reconcile_committed_operation(
    operation: GmailVikunjaOperation, client: VikunjaIntakeClient, engine: Engine
) -> None:
    if operation.payload_digest != _payload_digest(operation.payload):
        raise ValueError("operation_commitment_invalid")
    payload = operation.payload
    if operation.kind in {"CREATE_TASK", "CREATE_MASTER", "CREATE_DELIVERABLE"}:
        client.reconcile_created_task(
            title=str(payload["title"]),
            description=str(payload["description"]),
            remote_id=operation.remote_id,
            persist_remote_id=partial(_persist_operation_remote_id, engine, operation.stable_key),
        )
        return
    if operation.task_id is None:
        raise ValueError("operation_target_missing")
    if operation.kind == "UPDATE_TASK":
        client.reconcile_updated_task(
            operation.task_id,
            title=str(payload["title"]),
            description=str(payload["description"]),
        )
    elif operation.kind in {"APPEND_IN", "MARK_REVIEW"}:
        client.reconcile_comment(
            operation.task_id,
            comment=str(payload["comment"]),
            key=str(payload["event_key"]),
        )
    elif operation.kind == "LINK_DELIVERABLE":
        client.reconcile_relation(int(payload["parent_task_id"]), int(payload["child_task_id"]))
    else:
        raise ValueError("operation_not_reconcilable")


def _reconcile_open_operations(engine: Engine, client: VikunjaIntakeClient) -> None:
    with Session(engine) as session:
        operations = list(
            session.scalars(
                select(GmailVikunjaOperation)
                .where(GmailVikunjaOperation.status.in_(("ATTEMPTING", "UNCERTAIN")))
                .order_by(GmailVikunjaOperation.created_at, GmailVikunjaOperation.id)
            )
        )
        for operation in operations:
            _reconcile_committed_operation(operation, client, engine)


def run_once(engine: Engine, config: RuntimeConfig, client: VikunjaIntakeClient) -> dict[str, Any]:
    with engine.connect() as lock_connection:
        lock_connection.execute(
            text("SELECT pg_advisory_lock(hashtext('gmail-vikunja-slice-a-v1'))")
        )
        try:
            return _run_once_locked(engine, config, client)
        finally:
            lock_connection.execute(
                text("SELECT pg_advisory_unlock(hashtext('gmail-vikunja-slice-a-v1'))")
            )


def _run_once_locked(
    engine: Engine, config: RuntimeConfig, client: VikunjaIntakeClient
) -> dict[str, Any]:
    mode = SyncMode(config.mode)
    _reconcile_open_operations(engine, client)
    with Session(engine) as session, session.begin():
        source_id = UUID(config.source_id)
        source_exists = session.scalar(
            select(SemanticMessageState.source_id)
            .where(SemanticMessageState.source_id == source_id)
            .limit(1)
        )
        if source_exists is None:
            return {"processed": 0, "created": 0, "updated": 0, "review": 0}
        checkpoint = session.get(GmailVikunjaSyncCheckpoint, source_id)
        if checkpoint is None:
            latest = session.execute(
                select(SourceRecordRevision.id, SourceRecordRevision.observed_at)
                .where(SourceRecordRevision.source_id == source_id)
                .order_by(SourceRecordRevision.observed_at.desc(), SourceRecordRevision.id.desc())
                .limit(1)
            ).first()
            checkpoint = GmailVikunjaSyncCheckpoint(
                source_id=source_id,
                mode=initial_checkpoint_mode(mode).value,
                baseline_revision_id=latest[0] if latest else None,
                baseline_observed_at=latest[1] if latest else None,
            )
            session.add(checkpoint)
            return {"processed": 0, "created": 0, "updated": 0, "review": 0}
        stored_mode = SyncMode(checkpoint.mode)
        validate_mode_transition(stored_mode, mode)
        candidates = _rows(session, source_id, checkpoint)
        ensure_candidate_window_complete(len(candidates))
        plans: list[tuple[SemanticEvent, Any, GmailVikunjaCaseBinding | None, str]] = []
        planned_tracks: set[str] = set()
        for state, revision in candidates:
            resolved = _resolve(session, state, revision)
            if resolved is None:
                raise ValueError("route_review_required")
            route, coop = resolved
            if route.track_key in planned_tracks:
                raise ValueError("multiple_pending_revisions_for_track")
            planned_tracks.add(route.track_key)
            event = semantic_event_from_rows(state, revision, route, coop)
            if event is None:
                checkpoint.last_success_revision_id = revision.id
                continue
            binding = session.scalar(
                select(GmailVikunjaCaseBinding).where(
                    GmailVikunjaCaseBinding.source_id == source_id,
                    GmailVikunjaCaseBinding.track_key == route.track_key,
                )
            )
            event_keys = list(
                session.scalars(
                    select(GmailVikunjaEvent.event_key).where(
                        GmailVikunjaEvent.source_id == source_id,
                        GmailVikunjaEvent.binding_id == (binding.id if binding else None),
                    )
                )
            )
            open_operations = list(
                session.scalars(
                    select(GmailVikunjaOperation).where(
                        GmailVikunjaOperation.status.in_(("ATTEMPTING", "UNCERTAIN"))
                    )
                )
            )
            replay_full_create = any(
                row.stable_key.startswith(f"case:{source_id}:{route.track_key}:")
                and row.kind
                in {"CREATE_TASK", "CREATE_MASTER", "CREATE_DELIVERABLE", "LINK_DELIVERABLE"}
                for row in open_operations
            )
            existing = None if replay_full_create else _existing(binding, event_keys)
            plan = build_plan(event, mode=mode, existing=existing)
            plans.append((event, plan, binding, _handoff_digest(state, revision, route, coop)))
            if mode is SyncMode.BASELINE:
                checkpoint.last_success_revision_id = revision.id
        candidate_digest = hashlib.sha256(
            "\n".join(sorted(plan.candidate_digest for _, plan, _, _ in plans)).encode()
        ).hexdigest()
        if mode is SyncMode.SHADOW:
            if (
                checkpoint.shadow_candidate_sha256 == candidate_digest
                and checkpoint.shadow_candidate_count == len(plans)
            ):
                checkpoint.shadow_consecutive_matches += 1
            else:
                checkpoint.shadow_candidate_sha256 = candidate_digest
                checkpoint.shadow_candidate_count = len(plans)
                checkpoint.shadow_consecutive_matches = 1
        if mode is SyncMode.LIVE:
            if stored_mode is not SyncMode.LIVE and (
                stored_mode is not SyncMode.SHADOW
                or checkpoint.shadow_consecutive_matches < 2
                or checkpoint.shadow_candidate_sha256 != candidate_digest
                or checkpoint.shadow_candidate_count != len(plans)
            ):
                raise ValueError("shadow_gate_not_satisfied")
            for _event, plan, _binding, _handoff in plans:
                for operation in plan.operations:
                    if operation.kind != "LINK_DELIVERABLE":
                        _stage(session, plan.candidate_digest, operation)
        checkpoint.mode = mode.value
    if mode is not SyncMode.LIVE:
        return {
            "processed": len(plans),
            "created": 0,
            "updated": 0,
            "review": 0,
            "candidate_digest": candidate_digest,
        }

    counts = {
        "processed": len(plans),
        "created": 0,
        "updated": 0,
        "review": 0,
    }
    for event, plan, binding, handoff_digest in plans:
        task_id = binding.task_id if binding else None
        master_binding_id = binding.id if binding else None
        deliverable_task_ids: dict[str, int] = {}
        for operation in plan.operations:
            if operation.kind == "LINK_DELIVERABLE":
                linked_task_id = deliverable_task_ids.get(str(operation.payload["deliverable_key"]))
                if task_id is None or linked_task_id is None:
                    raise ValueError("deliverable_binding_missing")
                operation = replace(
                    operation,
                    payload={
                        **operation.payload,
                        "parent_task_id": task_id,
                        "child_task_id": linked_task_id,
                    },
                    task_id=task_id,
                )
                with Session(engine) as session, session.begin():
                    _stage(session, plan.candidate_digest, operation)
            with Session(engine) as session, session.begin():
                staged = session.scalar(
                    select(GmailVikunjaOperation).where(
                        GmailVikunjaOperation.stable_key == operation.stable_key
                    )
                )
                if staged is None:
                    raise ValueError("operation_missing")
                if staged.payload_digest != _payload_digest(staged.payload):
                    raise ValueError("operation_commitment_invalid")
                operation = replace(
                    operation,
                    payload=staged.payload,
                    task_id=staged.task_id if staged.task_id is not None else operation.task_id,
                )
                if staged.status in {"APPLIED", "REVIEW"}:
                    if operation.kind in {"CREATE_TASK", "CREATE_MASTER"}:
                        task_id = staged.task_id
                    elif operation.kind == "CREATE_DELIVERABLE" and staged.task_id is not None:
                        deliverable_task_ids[str(operation.payload["title"])] = staged.task_id
                    continue
                reconcile_only = staged.status in {"UNCERTAIN", "ATTEMPTING"}
                if not operation_dispatch_allowed(staged.status) and not reconcile_only:
                    raise ValueError("operation_requires_reconciliation")
                if not reconcile_only:
                    operation_dispatch_identity_gate(client)
                    _revalidate_planned_event(session, event, handoff_digest)
                    if staged.task_id is None and task_id is not None:
                        staged.task_id = task_id
                    elif task_id is not None and staged.task_id != task_id:
                        raise ValueError("operation_target_conflict")
                    staged.status = "ATTEMPTING"
                    staged.attempts += 1
            operation_result_task_id = task_id
            operation_result_remote_id = staged.remote_id
            try:
                if operation.kind in {"CREATE_TASK", "CREATE_MASTER"}:
                    if reconcile_only:
                        created_task_id = client.reconcile_created_task(
                            title=str(operation.payload["title"]),
                            description=str(operation.payload["description"]),
                            remote_id=staged.remote_id,
                            persist_remote_id=partial(
                                _persist_operation_remote_id, engine, operation.stable_key
                            ),
                        )
                    else:
                        created_task_id = client.create_task(
                            stable_key=operation.stable_key,
                            title=str(operation.payload["title"]),
                            description=str(operation.payload["description"]),
                            persist_remote_id=partial(
                                _persist_operation_remote_id, engine, operation.stable_key
                            ),
                        )
                    task_id = created_task_id
                    operation_result_task_id = created_task_id
                    operation_result_remote_id = created_task_id
                    snapshot = hashlib.sha256(
                        f"{operation.payload['title']}\x1f{operation.payload['description']}".encode()
                    ).hexdigest()
                    with Session(engine) as session, session.begin():
                        current = session.scalar(
                            select(GmailVikunjaCaseBinding).where(
                                GmailVikunjaCaseBinding.source_id == UUID(event.source_id),
                                GmailVikunjaCaseBinding.track_key == event.track_key,
                            )
                        )
                        if current is None:
                            current = GmailVikunjaCaseBinding(
                                source_id=UUID(event.source_id),
                                track_key=event.track_key,
                                coop_id=UUID(event.coop_id),
                                instance_key=config.instance_key,
                                project_id=config.project_id,
                                task_id=created_task_id,
                                shape=event.shape.value,
                                source_revision_id=UUID(event.revision_id),
                                field_baselines={
                                    key: state.value for key, state in event.fields.items()
                                },
                                task_snapshot_sha256=snapshot,
                                muted=event.muted,
                            )
                            session.add(current)
                            session.flush()
                        elif current.task_id != created_task_id:
                            raise ValueError("binding_task_conflict")
                        master_binding_id = current.id
                        _mark_operation_local(
                            session,
                            operation.stable_key,
                            task_id=created_task_id,
                            remote_id=created_task_id,
                        )
                    counts["created"] += 1
                elif operation.kind == "CREATE_DELIVERABLE" and task_id is not None:
                    if reconcile_only:
                        deliverable_task_id = client.reconcile_created_task(
                            title=str(operation.payload["title"]),
                            description=str(operation.payload["description"]),
                            remote_id=staged.remote_id,
                            persist_remote_id=partial(
                                _persist_operation_remote_id, engine, operation.stable_key
                            ),
                        )
                    else:
                        deliverable_task_id = client.create_task(
                            stable_key=operation.stable_key,
                            title=str(operation.payload["title"]),
                            description=str(operation.payload["description"]),
                            persist_remote_id=partial(
                                _persist_operation_remote_id, engine, operation.stable_key
                            ),
                        )
                    snapshot = hashlib.sha256(
                        f"{operation.payload['title']}\x1f{operation.payload['description']}".encode()
                    ).hexdigest()
                    deliverable_key = f"{event.track_key}#deliverable:{operation.payload['title']}"
                    with Session(engine) as session, session.begin():
                        current = session.scalar(
                            select(GmailVikunjaCaseBinding).where(
                                GmailVikunjaCaseBinding.source_id == UUID(event.source_id),
                                GmailVikunjaCaseBinding.track_key == deliverable_key,
                            )
                        )
                        if current is None:
                            session.add(
                                GmailVikunjaCaseBinding(
                                    source_id=UUID(event.source_id),
                                    track_key=deliverable_key,
                                    coop_id=UUID(event.coop_id),
                                    instance_key=config.instance_key,
                                    project_id=config.project_id,
                                    task_id=deliverable_task_id,
                                    shape=CaseShape.DELIVERABLE.value,
                                    master_binding_id=master_binding_id,
                                    source_revision_id=UUID(event.revision_id),
                                    field_baselines={},
                                    task_snapshot_sha256=snapshot,
                                    muted=event.muted,
                                )
                            )
                        elif current.task_id != deliverable_task_id:
                            raise ValueError("deliverable_binding_conflict")
                        _mark_operation_local(
                            session,
                            operation.stable_key,
                            task_id=deliverable_task_id,
                            remote_id=deliverable_task_id,
                        )
                    deliverable_task_ids[str(operation.payload["title"])] = deliverable_task_id
                    operation_result_task_id = deliverable_task_id
                    operation_result_remote_id = deliverable_task_id
                    counts["created"] += 1
                elif operation.kind == "LINK_DELIVERABLE" and task_id is not None:
                    linked_task_id = deliverable_task_ids.get(
                        str(operation.payload["deliverable_key"])
                    )
                    if linked_task_id is None:
                        raise ValueError("deliverable_binding_missing")
                    if reconcile_only:
                        client.reconcile_relation(task_id, linked_task_id)
                    else:
                        client.link_subtask(task_id, linked_task_id)
                    operation_result_remote_id = linked_task_id
                elif (
                    operation.kind == "UPDATE_TASK" and task_id is not None and binding is not None
                ):
                    if reconcile_only:
                        snapshot = client.reconcile_updated_task(
                            task_id,
                            title=str(operation.payload["title"]),
                            description=str(operation.payload["description"]),
                        )
                    else:
                        snapshot = client.update_task(
                            task_id,
                            title=str(operation.payload["title"]),
                            description=str(operation.payload["description"]),
                            expected_snapshot_sha256=str(
                                operation.payload["expected_snapshot_sha256"]
                            ),
                        )
                    with Session(engine) as session, session.begin():
                        current = session.get(GmailVikunjaCaseBinding, binding.id)
                        if current is None:
                            raise ValueError("binding_missing")
                        current.task_snapshot_sha256 = snapshot
                        current.source_revision_id = UUID(event.revision_id)
                        current.field_baselines = {
                            key: state.value for key, state in event.fields.items()
                        }
                        _mark_operation_local(
                            session,
                            operation.stable_key,
                            task_id=task_id,
                            remote_id=task_id,
                        )
                    counts["updated"] += 1
                    operation_result_remote_id = task_id
                elif operation.kind == "APPEND_IN" and task_id is not None:
                    if reconcile_only:
                        comment_id = client.reconcile_comment(
                            task_id,
                            comment=str(operation.payload["comment"]),
                            key=str(operation.payload["event_key"]),
                        )
                    else:
                        comment_id = client.append_in_comment(
                            task_id,
                            str(operation.payload["comment"]),
                            str(operation.payload["event_key"]),
                        )
                    with Session(engine) as session, session.begin():
                        current_binding = session.scalar(
                            select(GmailVikunjaCaseBinding).where(
                                GmailVikunjaCaseBinding.source_id == UUID(event.source_id),
                                GmailVikunjaCaseBinding.track_key == event.track_key,
                            )
                        )
                        if current_binding is None:
                            raise ValueError("binding_missing")
                        existing_event = session.scalar(
                            select(GmailVikunjaEvent).where(
                                GmailVikunjaEvent.event_key == str(operation.payload["event_key"])
                            )
                        )
                        if existing_event is None:
                            session.add(
                                GmailVikunjaEvent(
                                    source_id=UUID(event.source_id),
                                    revision_id=UUID(event.revision_id),
                                    binding_id=current_binding.id,
                                    message_id=event.message_id,
                                    thread_id=event.thread_id,
                                    event_key=str(operation.payload["event_key"]),
                                    direction="IN",
                                    status="DELIVERED",
                                    vikunja_comment_id=comment_id,
                                    observed_at=event.observed_at,
                                )
                            )
                        _mark_operation_local(
                            session,
                            operation.stable_key,
                            task_id=task_id,
                            remote_id=comment_id,
                        )
                    operation_result_remote_id = comment_id
                elif operation.kind == "MARK_REVIEW" and task_id is not None:
                    if reconcile_only:
                        comment_id = client.reconcile_comment(
                            task_id,
                            comment=str(operation.payload["comment"]),
                            key=str(operation.payload["event_key"]),
                        )
                    else:
                        comment_id = client.append_in_comment(
                            task_id,
                            str(operation.payload["comment"]),
                            str(operation.payload["event_key"]),
                        )
                    operation_result_remote_id = comment_id
                    counts["review"] += 1
                else:
                    raise ValueError("operation_not_executable")
            except Exception:
                with Session(engine) as session, session.begin():
                    failed = session.scalar(
                        select(GmailVikunjaOperation).where(
                            GmailVikunjaOperation.stable_key == operation.stable_key
                        )
                    )
                    if failed is not None:
                        failed.status = "UNCERTAIN"
                raise
            with Session(engine) as session, session.begin():
                applied = session.scalar(
                    select(GmailVikunjaOperation).where(
                        GmailVikunjaOperation.stable_key == operation.stable_key
                    )
                )
                if applied is None:
                    raise ValueError("operation_missing")
                applied.status = "REVIEW" if operation.kind == "MARK_REVIEW" else "APPLIED"
                applied.task_id = operation_result_task_id
                applied.remote_id = operation_result_remote_id
        with Session(engine) as session, session.begin():
            checkpoint = session.get(GmailVikunjaSyncCheckpoint, UUID(event.source_id))
            if checkpoint is None:
                raise ValueError("checkpoint_missing")
            checkpoint.last_success_revision_id = UUID(event.revision_id)
    return counts


def main() -> int:
    try:
        config = _config_from_env()
        preflight = classify_cli_preflight(config)
    except (TypeError, ValueError):
        print(json.dumps({"outcome": "CONFIG_INVALID"}), file=sys.stderr)
        return 2
    if preflight != "OK":
        print(json.dumps({"outcome": preflight}), file=sys.stderr)
        return 2
    try:
        with httpx.Client(timeout=30, follow_redirects=False) as transport:
            client = VikunjaIntakeClient(config, transport)
            summary = run_once(default_engine, config, client)
    except Exception:
        print(json.dumps({"outcome": "FAILED"}), file=sys.stderr)
        return 2
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
