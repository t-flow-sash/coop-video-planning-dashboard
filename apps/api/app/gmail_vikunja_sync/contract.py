from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any


class SyncMode(StrEnum):
    BASELINE = "baseline"
    SHADOW = "shadow"
    LIVE = "live"


class CaseShape(StrEnum):
    SINGLE = "SINGLE"
    PACKAGE = "PACKAGE"
    DELIVERABLE = "DELIVERABLE"


@dataclass(frozen=True)
class FieldState:
    value: object
    baseline: object
    local: object


@dataclass(frozen=True)
class SemanticEvent:
    source_id: str
    revision_id: str
    track_key: str
    record_key: str
    coop_id: str
    message_id: str
    thread_id: str
    observed_at: datetime
    outcome: str
    title: str
    shape: CaseShape
    fields: dict[str, FieldState]
    deliverables: tuple[str, ...]
    master_track_key: str | None
    muted: bool
    topology_known: bool


@dataclass(frozen=True)
class Operation:
    kind: str
    stable_key: str
    payload: dict[str, Any]
    task_id: int | None = None


@dataclass(frozen=True)
class SyncPlan:
    disposition: str
    checkpoint: bool
    candidate_digest: str
    operations: tuple[Operation, ...]


def event_key(source_id: str, message_id: str) -> str:
    return f"gmail:{source_id}:{message_id}"


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def _description(event: SemanticEvent) -> str:
    field_lines = tuple(
        f"field.{key}: {json.dumps(state.value, sort_keys=True, default=str)}"
        for key, state in sorted(event.fields.items())
    )
    return "\n".join(
        (
            f"case_id: coop:gmail:{event.source_id}:{event.track_key}",
            f"record_key: {event.record_key}",
            f"gmail_thread_id: {event.thread_id}",
            f"muted: {str(event.muted).lower()}",
            "Status: automatically captured from reviewed Gmail evidence.",
            "Draft: unsent; this intake worker has no outbound capability.",
            *field_lines,
        )
    )


def _candidate(event: SemanticEvent, conflicts: list[str]) -> dict[str, object]:
    return {
        "source_id": event.source_id,
        "revision_id": event.revision_id,
        "track_key": event.track_key,
        "record_key": event.record_key,
        "coop_id": event.coop_id,
        "message_id": event.message_id,
        "thread_id": event.thread_id,
        "observed_at": event.observed_at,
        "outcome": event.outcome,
        "title": event.title,
        "shape": event.shape,
        "fields": {key: state.value for key, state in sorted(event.fields.items())},
        "deliverables": event.deliverables,
        "master_track_key": event.master_track_key,
        "muted": event.muted,
        "topology_known": event.topology_known,
        "conflicts": conflicts,
    }


def _append_in(event: SemanticEvent) -> Operation:
    key = event_key(event.source_id, event.message_id)
    return Operation(
        "APPEND_IN",
        key,
        {
            "direction": "IN",
            "event_key": key,
            "message_id": event.message_id,
            "thread_id": event.thread_id,
            "observed_at": event.observed_at.isoformat(),
            "comment": "\n".join(
                (
                    f"[IN] {event.observed_at.isoformat()}",
                    f"Quelle: Gmail · Message-ID: {event.message_id} · "
                    f"Thread-ID: {event.thread_id}",
                    f"Event-Key: {key}",
                    "Zusammenfassung: Neue oder geänderte Kooperationsevidenz erfasst.",
                    "Offene Punkte: Siehe strukturierte Bewertung im Task.",
                    "Nächste Aktion: In Vikunja prüfen.",
                )
            ),
        },
    )


def build_plan(
    event: SemanticEvent, *, mode: SyncMode, existing: dict[str, Any] | None
) -> SyncPlan:
    if event.outcome not in {"CREATED", "UPDATED", "UNCHANGED", "REVIEW"}:
        raise ValueError("outbound_not_supported")
    if not event.topology_known:
        if event.shape is CaseShape.PACKAGE:
            raise ValueError("package_topology_unknown")
        raise ValueError("topology_unknown")
    if event.shape is CaseShape.PACKAGE and not event.deliverables:
        raise ValueError("package_topology_unknown")
    if event.shape is CaseShape.DELIVERABLE and not event.master_track_key:
        raise ValueError("deliverable_master_missing")

    conflicts = sorted(
        key
        for key, state in event.fields.items()
        if state.baseline is not None
        and state.local != state.baseline
        and state.value != state.local
    )
    candidate = _candidate(event, conflicts)
    candidate_digest = _digest(candidate)
    if mode is SyncMode.BASELINE:
        return SyncPlan("BASELINED", True, candidate_digest, ())
    if mode is SyncMode.SHADOW:
        verb = "CREATE" if existing is None else "UPDATE"
        if conflicts:
            verb = "REVIEW_FIELD_CONFLICT"
        return SyncPlan(f"SHADOW_{verb}", True, candidate_digest, ())

    prior_events = set(existing.get("event_keys", [])) if existing else set()
    same_revision = existing and existing.get("source_revision_id") == event.revision_id
    in_operation = (
        None if event_key(event.source_id, event.message_id) in prior_events else _append_in(event)
    )
    if same_revision and in_operation is None:
        return SyncPlan("UNCHANGED", True, candidate_digest, ())

    operations: list[Operation] = []
    task_id = int(existing["task_id"]) if existing else None
    package_update_review = (
        event.shape is CaseShape.PACKAGE and existing is not None and not same_revision
    )
    if conflicts or event.outcome == "REVIEW" or package_update_review:
        if existing is None:
            operations.append(
                Operation(
                    "CREATE_TASK",
                    f"case:{event.source_id}:{event.track_key}:create",
                    {
                        "title": event.title,
                        "description": _description(event),
                        "fields": {key: state.value for key, state in event.fields.items()},
                        "muted": event.muted,
                    },
                )
            )
        review_key = f"gmail:{event.source_id}:review:{event.revision_id}"
        operations.append(
            Operation(
                "MARK_REVIEW",
                f"case:{event.source_id}:{event.track_key}:review:{event.revision_id}",
                {
                    "conflict_fields": conflicts,
                    "preserved_fields": {key: event.fields[key].local for key in conflicts},
                    "event_key": review_key,
                    "comment": "\n".join(
                        (
                            f"[REVIEW] {event.observed_at.isoformat()}",
                            f"Event-Key: {review_key}",
                            f"Semantic outcome: {event.outcome}",
                            f"Package update review: {str(package_update_review).lower()}",
                            "Conflict fields: "
                            f"{', '.join(conflicts) if conflicts else 'semantic review'}",
                            "Keine lokalen Felder wurden überschrieben.",
                        )
                    ),
                },
                task_id,
            )
        )
        disposition = "REVIEW_FIELD_CONFLICT" if conflicts else "REVIEW_SEMANTIC"
    elif event.shape is CaseShape.PACKAGE and existing is None:
        operations.append(
            Operation(
                "CREATE_MASTER",
                f"case:{event.source_id}:{event.track_key}:master:create",
                {"title": event.title, "description": _description(event), "ha_parent": None},
            )
        )
        for deliverable in event.deliverables:
            operations.append(
                Operation(
                    "CREATE_DELIVERABLE",
                    f"case:{event.source_id}:{event.track_key}:deliverable:{deliverable}:create",
                    {
                        "title": deliverable,
                        "description": "\n".join(
                            (
                                "case_id: "
                                f"coop:gmail:{event.source_id}:{event.track_key}:"
                                f"deliverable:{deliverable}",
                                f"master_case_id: coop:gmail:{event.source_id}:{event.track_key}",
                                f"record_key: {event.record_key}",
                                "Draft: unsent; this intake worker has no outbound capability.",
                            )
                        ),
                        "master_track_key": event.track_key,
                        "ha_parent": None,
                    },
                )
            )
            operations.append(
                Operation(
                    "LINK_DELIVERABLE",
                    f"case:{event.source_id}:{event.track_key}:deliverable:{deliverable}:link",
                    {"deliverable_key": deliverable},
                )
            )
        disposition = "CREATE_PACKAGE"
    elif existing is None:
        operations.append(
            Operation(
                "CREATE_TASK",
                f"case:{event.source_id}:{event.track_key}:create",
                {
                    "title": event.title,
                    "description": _description(event),
                    "fields": {key: state.value for key, state in event.fields.items()},
                    "muted": event.muted,
                },
            )
        )
        disposition = "CREATE"
    elif not same_revision:
        operations.append(
            Operation(
                "UPDATE_TASK",
                f"case:{event.source_id}:{event.track_key}:update:{event.revision_id}",
                {
                    "title": event.title,
                    "description": _description(event),
                    "fields": {key: state.value for key, state in event.fields.items()},
                    "expected_snapshot_sha256": existing["task_snapshot_sha256"],
                    "muted": event.muted,
                },
                task_id,
            )
        )
        disposition = "UPDATE"
    else:
        disposition = "UNCHANGED"
    if in_operation is not None:
        operations.append(in_operation)
    return SyncPlan(disposition, True, candidate_digest, tuple(operations))
