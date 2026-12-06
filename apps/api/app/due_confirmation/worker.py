"""Shadow-only orchestration and strict allowlisted case mapping."""

from __future__ import annotations

import hashlib
import json
from contextlib import suppress
from dataclasses import fields, replace
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from app.due_confirmation.core import (
    CaseEvidence,
    CaseMapping,
    PendingWork,
    StateStore,
    ThreadMessage,
    evaluate_thread,
    mapping_fingerprint,
    normalize_due,
)

if TYPE_CHECKING:
    from app.due_confirmation.delivery import Delivery


class ReadSource(Protocol):
    def assert_bot_identity(self, mappings: list[CaseMapping]) -> None: ...

    def case(self, mapping: CaseMapping) -> CaseEvidence: ...

    def thread(self, thread_id: str) -> list[ThreadMessage]: ...


def _normalized_evidence(evidence: CaseEvidence) -> CaseEvidence:
    observed = evidence.observation
    if observed.due_at is None:
        return evidence
    return replace(evidence, observation=replace(observed, due_at=normalize_due(observed.due_at)))


def _pending_matches(mapping: CaseMapping, evidence: CaseEvidence, pending: PendingWork) -> bool:
    observed = evidence.observation
    return (
        observed.task_id == pending.source_task_id == mapping.source_task_id
        and pending.mapping_fingerprint == mapping_fingerprint(mapping)
        and observed.related_coop_task_id == mapping.coop_task_id
        and observed.due_at == pending.new_due
        and observed.revision == pending.revision
        and observed.due_decision_proof
        and observed.approval_comment_id == pending.approval_comment_id
        and observed.approval_author_user_id
        == pending.approval_author_user_id
        == mapping.authorized_vikunja_user_id
        and observed.approval_fingerprint == pending.approval_fingerprint
        and evidence.activity_active
        and evidence.activity_fingerprint == pending.activity_fingerprint
    )


def _approval_valid(mapping: CaseMapping, evidence: CaseEvidence) -> bool:
    observed = evidence.observation
    return observed.due_at is None or (
        observed.due_decision_proof
        and observed.approval_author_user_id == mapping.authorized_vikunja_user_id
        and bool(observed.approval_fingerprint)
    )


def load_mappings(path: Path) -> list[CaseMapping]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("mapping_invalid") from error
    if not isinstance(raw, dict) or set(raw) != {"schema_version", "cases"}:
        raise ValueError("mapping_invalid")
    if raw["schema_version"] != 4 or not isinstance(raw["cases"], list):
        raise ValueError("mapping_version_invalid")
    expected = {field.name for field in fields(CaseMapping)}
    mappings: list[CaseMapping] = []
    for item in raw["cases"]:
        if not isinstance(item, dict) or set(item) != expected:
            raise ValueError("mapping_fields_invalid")
        try:
            mapping = CaseMapping(**item)
        except TypeError as error:
            raise ValueError("mapping_fields_invalid") from error
        evidence_date_valid = mapping.evidence_date is None
        if mapping.evidence_date is not None:
            try:
                evidence_date_valid = normalize_due(mapping.evidence_date) == mapping.evidence_date
            except ValueError:
                evidence_date_valid = False
        package = mapping.topology == "package_deliverable"

        def positive_int(value: object) -> bool:
            return isinstance(value, int) and not isinstance(value, bool) and value > 0

        if (
            mapping.kind not in {"dedicated", "integration"}
            or mapping.topology not in {"single", "package_deliverable"}
            or package != (mapping.master_task_id is not None)
            or type(mapping.authorized_vikunja_user_id) is not int
            or mapping.authorized_vikunja_user_id != 1
            or not positive_int(mapping.coop_project_id)
            or not positive_int(mapping.coop_view_id)
            or package != (mapping.master_project_id is not None)
            or package != (mapping.master_view_id is not None)
            or (
                mapping.master_project_id is not None
                and not positive_int(mapping.master_project_id)
            )
            or (mapping.master_view_id is not None and not positive_int(mapping.master_view_id))
            or mapping.due_date_semantics != "partner_publication_date"
            or mapping.source_task_id != mapping.ha_video_task_id
            or mapping.coop_task_id == mapping.ha_video_task_id
            or mapping.master_task_id in {mapping.coop_task_id, mapping.ha_video_task_id}
            or not mapping.provenance.startswith("sascha-approved:")
            or mapping.language not in {"de", "en"}
            or "@" not in mapping.account
            or "@" not in mapping.recipient
            or mapping.evidence_attestation_version != "gmail-thread-evidence-v1"
            or mapping.evidence_kind not in {"none", "proposal", "confirmed"}
            or not mapping.evidence_message_id
            or not mapping.evidence_latest_inbound_message_id
            or not isinstance(mapping.evidence_latest_inbound_timestamp, int)
            or mapping.evidence_latest_inbound_timestamp < 0
            or not isinstance(mapping.evidence_thread_digest, str)
            or len(mapping.evidence_thread_digest) != 64
            or any(
                character not in "0123456789abcdef" for character in mapping.evidence_thread_digest
            )
            or not evidence_date_valid
            or (mapping.evidence_kind == "none") != (mapping.evidence_date is None)
        ):
            raise ValueError("mapping_contract_invalid")
        mappings.append(mapping)
    if len({item.case_id for item in mappings}) != len(mappings):
        raise ValueError("mapping_duplicate_case")
    if len({item.coop_task_id for item in mappings}) != len(mappings):
        raise ValueError("mapping_duplicate_ledger")
    if len({item.ha_video_task_id for item in mappings}) != len(mappings):
        raise ValueError("mapping_duplicate_source")
    return mappings


def _report(mapping: CaseMapping, state: str, reason: str) -> dict[str, str]:
    return {
        "case_hash": hashlib.sha256(mapping.case_id.encode()).hexdigest()[:12],
        "state": state,
        "reason": reason,
    }


class BaselineWorker:
    """Seed trusted control-plane watermarks without creating send-capable work."""

    def __init__(self, store: StateStore, source: ReadSource) -> None:
        self._store = store
        self._source = source

    def run(self, mappings: list[CaseMapping]) -> list[dict[str, str]]:
        self._source.assert_bot_identity(mappings)
        reports: list[dict[str, str]] = []
        for mapping in mappings:
            evidence = _normalized_evidence(self._source.case(mapping))
            if not evidence.topology_valid:
                reports.append(
                    _report(
                        mapping,
                        "REVIEW_REQUIRED",
                        evidence.review_reason or "safety_evidence_invalid",
                    )
                )
                continue
            if not evidence.activity_active:
                reports.append(
                    _report(mapping, "REVIEW_REQUIRED", evidence.review_reason or "task_inactive")
                )
                continue
            # Approval is intentionally neither validated nor persisted here. Baseline is
            # send-free; only a later due/revision mutation may bind a fresh exact approval.
            result = self._store.seed_baseline(
                mapping,
                evidence.observation,
                muted=evidence.muted,
                activity_fingerprint=evidence.activity_fingerprint,
            )
            reports.append(_report(mapping, result.state, result.reason))
        return reports


class ShadowWorker:
    """Read/evaluate worker with no dispatch method by construction."""

    def __init__(self, store: StateStore, source: ReadSource) -> None:
        self._store = store
        self._source = source

    @staticmethod
    def _case_hash(case_id: str) -> str:
        return hashlib.sha256(case_id.encode()).hexdigest()[:12]

    def run(self, mappings: list[CaseMapping]) -> list[dict[str, str]]:
        self._source.assert_bot_identity(mappings)
        reports: list[dict[str, str]] = []
        for mapping in mappings:
            evidence = _normalized_evidence(self._source.case(mapping))
            if not evidence.topology_valid:
                self._store.observe(mapping, evidence.observation, muted=True)
                reports.append(
                    _report(
                        mapping,
                        "REVIEW_REQUIRED",
                        evidence.review_reason or "safety_evidence_invalid",
                    )
                )
                continue
            if not evidence.activity_active:
                self._store.block_activity(
                    mapping, evidence.observation, evidence.activity_fingerprint
                )
                reports.append(
                    _report(mapping, "REVIEW_REQUIRED", evidence.review_reason or "task_inactive")
                )
                continue
            if not _approval_valid(mapping, evidence):
                self._store.invalidate_case_approval(mapping.case_id)
                reports.append(_report(mapping, "REVIEW_REQUIRED", "approval_actor_invalid"))
                continue
            pending = self._store.pending_work(mapping.case_id)
            if evidence.muted:
                result = self._store.observe(mapping, evidence.observation, muted=True)
                reports.append(_report(mapping, result.state, result.reason))
                continue
            if pending is None:
                result = self._store.observe(
                    mapping,
                    evidence.observation,
                    activity_fingerprint=evidence.activity_fingerprint,
                )
                report = _report(mapping, result.state, result.reason)
                pending = self._store.pending_work(mapping.case_id)
            else:
                report = _report(
                    mapping, pending.outbox_state or "UNINFORMED_INTERNAL_DATE", "pending_resume"
                )
            if pending is None:
                reports.append(report)
                continue
            if not _pending_matches(mapping, evidence, pending):
                if pending.outbox_state not in {"SEND_UNCERTAIN", "SENT_VERIFIED"}:
                    self._store.invalidate_evidence(pending.transition_key)
                report.update(state="REVIEW_REQUIRED", reason="pending_source_drift")
                reports.append(report)
                continue
            if pending.action_key is not None:
                report.update(
                    state=pending.outbox_state or "SEND_INTENT_RECORDED",
                    reason="pending_outbox",
                    event_hash=hashlib.sha256(pending.action_key.encode()).hexdigest()[:12],
                )
                reports.append(report)
                continue
            decision = evaluate_thread(
                mapping,
                old_due=pending.old_due,
                new_due=pending.new_due,
                messages=self._source.thread(mapping.gmail_thread_id),
            )
            report.update(state=decision.state, reason=decision.reason)
            if decision.reason == "evidence_attestation_missing_or_invalid":
                self._store.invalidate_evidence(pending.transition_key)
            if decision.action_kind is not None:
                report["action_kind"] = decision.action_kind
                report["event_hash"] = hashlib.sha256(pending.transition_key.encode()).hexdigest()[
                    :12
                ]
            reports.append(report)
        return reports


class MutableSource(ReadSource, Protocol):
    def append_comment(self, task_id: int, comment: str, event_key: str) -> None: ...


class LiveWorker:
    """One-send-per-run worker; every attempted send is reconciliation-only."""

    def __init__(self, store: StateStore, source: MutableSource, delivery: Delivery) -> None:
        self._store = store
        self._source = source
        self._delivery = delivery

    def _finish_sent(
        self,
        mapping: CaseMapping,
        pending: PendingWork,
        action_key: str,
        action_kind: str | None,
        gmail_message_id: str,
    ) -> None:
        if not action_kind:
            return
        event_key = f"coop-due-confirmation:{action_key}"
        comment = (
            f"[OUT] Gmail verifiziert\nMessage-ID: {gmail_message_id} · "
            f"Thread-ID: {pending.thread_id or mapping.gmail_thread_id}\nEvent-Key: {event_key}\n"
            f"Action-Key: {action_key}\nTerminaktion: {action_kind} · "
            f"alt={pending.old_due or '-'} · neu={pending.new_due}"
        )
        self._source.append_comment(pending.coop_task_id, comment, event_key)
        self._store.mark_commented(action_key)

    def _gate_unattempted_dispatch(
        self,
        mapping: CaseMapping,
        pending: PendingWork,
        evidence: CaseEvidence,
    ) -> dict[str, str] | None:
        """Fail closed unless live source evidence still matches the pending snapshot."""
        if not evidence.topology_valid:
            self._store.observe(mapping, evidence.observation, muted=True)
            return _report(
                mapping,
                "REVIEW_REQUIRED",
                evidence.review_reason or "safety_evidence_invalid",
            )
        if not evidence.activity_active:
            self._store.block_activity(
                mapping,
                evidence.observation,
                evidence.activity_fingerprint,
            )
            return _report(
                mapping,
                "REVIEW_REQUIRED",
                evidence.review_reason or "task_inactive",
            )
        if evidence.muted:
            result = self._store.observe(mapping, evidence.observation, muted=True)
            return _report(mapping, result.state, result.reason)
        if _pending_matches(mapping, evidence, pending):
            return None
        if mapping_fingerprint(mapping) != pending.mapping_fingerprint:
            self._store.invalidate_evidence(pending.transition_key)
            reason = "pending_source_drift"
        elif (
            evidence.observation.approval_author_user_id != mapping.authorized_vikunja_user_id
            or evidence.observation.approval_fingerprint != pending.approval_fingerprint
        ):
            self._store.invalidate_evidence(pending.transition_key)
            reason = "approval_actor_drift"
        else:
            self._store.block_activity(
                mapping,
                evidence.observation,
                evidence.activity_fingerprint,
            )
            reason = "pending_source_drift"
        return _report(mapping, "REVIEW_REQUIRED", reason)

    def run(self, mappings: list[CaseMapping]) -> list[dict[str, str]]:
        self._source.assert_bot_identity(mappings)
        reports: list[dict[str, str]] = []
        sent_count = 0
        for mapping in mappings:
            pending = self._store.pending_work(mapping.case_id)
            if pending and pending.action_key and pending.outbox_state == "SENT_VERIFIED":
                if not pending.gmail_message_id:
                    raise ValueError("persisted_sent_receipt_missing")
                self._finish_sent(
                    mapping,
                    pending,
                    pending.action_key,
                    pending.action_kind,
                    pending.gmail_message_id,
                )
                reports.append(_report(mapping, "SENT_VERIFIED", "comment_reconciled"))
                continue
            if pending and pending.action_key and pending.outbox_state == "SEND_UNCERTAIN":
                if not pending.thread_id:
                    raise ValueError("persisted_reconciliation_thread_missing")
                messages = self._source.thread(pending.thread_id)
                receipt = self._store.reconcile(pending.action_key, messages)
                report = _report(mapping, receipt.state, "attempted_reconciliation")
                report["event_hash"] = hashlib.sha256(pending.action_key.encode()).hexdigest()[:12]
                if receipt.state == "SENT_VERIFIED" and receipt.gmail_message_id:
                    self._finish_sent(
                        mapping,
                        pending,
                        pending.action_key,
                        pending.action_kind,
                        receipt.gmail_message_id,
                    )
                reports.append(report)
                continue

            evidence = _normalized_evidence(self._source.case(mapping))
            if not evidence.topology_valid:
                self._store.observe(mapping, evidence.observation, muted=True)
                reports.append(
                    _report(
                        mapping,
                        "REVIEW_REQUIRED",
                        evidence.review_reason or "safety_evidence_invalid",
                    )
                )
                continue
            if not evidence.activity_active:
                self._store.block_activity(
                    mapping, evidence.observation, evidence.activity_fingerprint
                )
                reports.append(
                    _report(mapping, "REVIEW_REQUIRED", evidence.review_reason or "task_inactive")
                )
                continue
            if not _approval_valid(mapping, evidence):
                self._store.invalidate_case_approval(mapping.case_id)
                reports.append(_report(mapping, "REVIEW_REQUIRED", "approval_actor_invalid"))
                continue
            if evidence.muted:
                result = self._store.observe(mapping, evidence.observation, muted=True)
                reports.append(_report(mapping, result.state, result.reason))
                continue
            if pending is None:
                observed = self._store.observe(
                    mapping,
                    evidence.observation,
                    activity_fingerprint=evidence.activity_fingerprint,
                )
                report = _report(mapping, observed.state, observed.reason)
                pending = self._store.pending_work(mapping.case_id)
            else:
                report = _report(
                    mapping, pending.outbox_state or "UNINFORMED_INTERNAL_DATE", "pending_resume"
                )
            if pending is None:
                reports.append(report)
                continue
            if not _pending_matches(mapping, evidence, pending):
                if pending.outbox_state not in {"SEND_UNCERTAIN", "SENT_VERIFIED"}:
                    self._store.invalidate_evidence(pending.transition_key)
                report.update(state="REVIEW_REQUIRED", reason="pending_source_drift")
                reports.append(report)
                continue
            messages = self._source.thread(mapping.gmail_thread_id)
            action_key = pending.action_key
            action_kind = pending.action_kind
            if action_key is None:
                decision = evaluate_thread(
                    mapping, old_due=pending.old_due, new_due=pending.new_due, messages=messages
                )
                report.update(state=decision.state, reason=decision.reason)
                if decision.action_kind is None:
                    if decision.reason == "evidence_attestation_missing_or_invalid":
                        self._store.invalidate_evidence(pending.transition_key)
                    if decision.state == "ALREADY_CONFIRMED":
                        self._store.resolve_transition(pending.transition_key, decision.state)
                    reports.append(report)
                    continue
                intent = self._store.record_intent(
                    mapping, pending.transition_key, pending.new_due, decision
                )
                action_key = intent.action_key
                action_kind = decision.action_kind

            # Re-attest before the final Gmail reconciliation. A second identical gate
            # below closes source races during that network read.
            pre_dispatch = _normalized_evidence(self._source.case(mapping))
            gate_report = self._gate_unattempted_dispatch(mapping, pending, pre_dispatch)
            if gate_report is not None:
                reports.append(gate_report)
                continue
            messages = self._source.thread(mapping.gmail_thread_id)
            receipt = self._store.reconcile(action_key, messages)
            if receipt.state != "SENT_VERIFIED":
                current_decision = evaluate_thread(
                    mapping,
                    old_due=pending.old_due,
                    new_due=pending.new_due,
                    messages=messages,
                )
                if not self._store.intent_matches(
                    action_key, mapping, pending.new_due, current_decision
                ):
                    self._store.invalidate_evidence(pending.transition_key)
                    reports.append(_report(mapping, "REVIEW_REQUIRED", "gmail_thread_drift"))
                    continue

            if receipt.state != "SENT_VERIFIED":
                # Re-attest the token profile immediately before the final complete
                # control-plane read. The case read must be the last external read
                # before begin_dispatch; only local validation and CAS may follow.
                try:
                    self._source.assert_bot_identity(mappings)
                except ValueError:
                    self._store.invalidate_evidence(pending.transition_key)
                    raise
                final_dispatch = _normalized_evidence(self._source.case(mapping))
                gate_report = self._gate_unattempted_dispatch(mapping, pending, final_dispatch)
                if gate_report is not None:
                    reports.append(gate_report)
                    continue
            if (
                receipt.state != "SENT_VERIFIED"
                and sent_count == 0
                and self._store.begin_dispatch(action_key)
            ):
                sent_count += 1
                with suppress(Exception):
                    self._delivery.send(self._store.dispatch_payload(action_key))
                receipt = self._store.reconcile(
                    action_key, self._source.thread(mapping.gmail_thread_id)
                )
            report["state"] = receipt.state
            report["event_hash"] = hashlib.sha256(action_key.encode()).hexdigest()[:12]
            if receipt.state == "SENT_VERIFIED" and receipt.gmail_message_id:
                self._finish_sent(
                    mapping, pending, action_key, action_kind, receipt.gmail_message_id
                )
            reports.append(report)
        return reports
