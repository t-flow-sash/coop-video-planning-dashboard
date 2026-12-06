from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from app.due_confirmation.core import (
    CaseEvidence,
    CaseMapping,
    DispatchPayload,
    DueObservation,
    StateStore,
    ThreadMessage,
    evaluate_thread,
    thread_evidence_digest,
)
from app.due_confirmation.worker import BaselineWorker, LiveWorker, ShadowWorker, load_mappings

pytestmark = pytest.mark.no_db


class Source:
    def __init__(self, due: str | None = "2026-03-10", revision: str = "r1") -> None:
        self.due: str | None = due
        self.revision = revision
        self.comments: list[tuple[int, str, str]] = []
        self.identity_checks = 0
        self.thread_messages = [
            ThreadMessage(
                "inbound-id",
                "thread-1",
                "partner@example.test",
                "creator@example.test",
                "Hallo Sascha",
                ("INBOX",),
                1,
                False,
                "de",
                "<inbound@example.test>",
                "Video cooperation",
            )
        ]

    def task(self, task_id: int) -> DueObservation:
        return DueObservation(
            task_id, self.due, self.revision, "sascha", "human", 101, True, 7, 1, "approval-v1"
        )

    def assert_bot_identity(self, mappings: list[CaseMapping]) -> None:
        self.identity_checks += 1
        assert all(mapping.authorized_vikunja_user_id != 2 for mapping in mappings)

    def case(self, mapping: object) -> CaseEvidence:
        return CaseEvidence(self.task(202), muted=False, topology_valid=True)

    def thread(self, thread_id: str) -> list[ThreadMessage]:
        del thread_id
        return self.thread_messages

    def append_comment(self, task_id: int, comment: str, event_key: str) -> None:
        self.comments.append((task_id, comment, event_key))


class MutableApprovalSource(Source):
    def __init__(self) -> None:
        super().__init__()
        self.approval_comment_id: int | None = None
        self.approval_author_user_id: int | None = None
        self.approval_fingerprint = ""

    def task(self, task_id: int) -> DueObservation:
        approved = (
            self.approval_comment_id is not None
            and self.approval_author_user_id == 1
            and bool(self.approval_fingerprint)
        )
        return DueObservation(
            task_id,
            self.due,
            self.revision,
            "",
            "human" if approved else "unknown",
            101,
            approved,
            self.approval_comment_id,
            self.approval_author_user_id,
            self.approval_fingerprint,
        )

    def approve(self, comment_id: int, author_user_id: int = 1) -> None:
        self.approval_comment_id = comment_id
        self.approval_author_user_id = author_user_id
        self.approval_fingerprint = f"approval-{comment_id}-{author_user_id}"


class DueClearedImmediatelyBeforeDispatchSource(Source):
    def __init__(self) -> None:
        super().__init__()
        self.case_reads = 0

    def case(self, mapping: object) -> CaseEvidence:
        self.case_reads += 1
        if self.case_reads == 3:
            self.due, self.revision = None, "r3"
        return super().case(mapping)


class ThreadDriftImmediatelyBeforeDispatchSource(Source):
    def __init__(self) -> None:
        super().__init__()
        self.thread_reads = 0

    def thread(self, thread_id: str) -> list[ThreadMessage]:
        self.thread_reads += 1
        messages = super().thread(thread_id)
        if self.thread_reads == 2:
            messages.append(
                ThreadMessage(
                    "new-risk",
                    "thread-1",
                    "partner@example.test",
                    "creator@example.test",
                    "Der 2026-03-11 gilt nur falls das Budget bestätigt wird.",
                    ("INBOX",),
                    9,
                    False,
                    "de",
                    "<new-risk@example.test>",
                    "Re: Video cooperation",
                )
            )
        return messages


class ApprovalDriftImmediatelyBeforeDispatchSource(Source):
    def __init__(self) -> None:
        super().__init__()
        self.case_reads = 0

    def case(self, mapping: object) -> CaseEvidence:
        self.case_reads += 1
        evidence = super().case(mapping)
        if self.case_reads >= 3:
            return CaseEvidence(
                replace(
                    evidence.observation,
                    approval_author_user_id=77,
                    approval_fingerprint="approval-wrong",
                ),
                evidence.muted,
                evidence.topology_valid,
                evidence.review_reason,
                evidence.activity_active,
                evidence.activity_fingerprint,
            )
        return evidence


class BotProfileDriftImmediatelyBeforeDispatchSource(Source):
    def assert_bot_identity(self, mappings: list[CaseMapping]) -> None:
        super().assert_bot_identity(mappings)
        if self.identity_checks >= 3:
            raise ValueError("vikunja_bot_identity_invalid")


class ControlPlaneDriftDuringFinalIdentitySource(Source):
    def __init__(self) -> None:
        super().__init__()
        self.case_reads = 0

    def assert_bot_identity(self, mappings: list[CaseMapping]) -> None:
        super().assert_bot_identity(mappings)
        if self.identity_checks >= 3:
            self.due, self.revision = None, "r3"

    def case(self, mapping: object) -> CaseEvidence:
        self.case_reads += 1
        return super().case(mapping)


class TerminalImmediatelyBeforeDispatchSource(Source):
    def __init__(self) -> None:
        super().__init__()
        self.case_reads = 0

    def case(self, mapping: object) -> CaseEvidence:
        self.case_reads += 1
        evidence = super().case(mapping)
        if self.case_reads >= 3:
            return replace(
                evidence,
                activity_active=False,
                activity_fingerprint="terminal",
                review_reason="coop_task_terminal",
            )
        return evidence


class TerminalAfterAttemptSource(Source):
    def __init__(self) -> None:
        super().__init__()
        self.case_reads = 0
        self.terminal = False

    def case(self, mapping: object) -> CaseEvidence:
        self.case_reads += 1
        evidence = super().case(mapping)
        return (
            replace(
                evidence,
                activity_active=False,
                activity_fingerprint="terminal-after-attempt",
                review_reason="coop_task_terminal",
            )
            if self.terminal
            else evidence
        )


class DriftDuringFinalGmailReadSource(Source):
    def __init__(self, drift: str) -> None:
        super().__init__()
        self.drift = drift
        self.case_reads = 0
        self.thread_reads = 0
        self.drifted = False
        self.mapping: CaseMapping | None = None

    def thread(self, thread_id: str) -> list[ThreadMessage]:
        self.thread_reads += 1
        messages = super().thread(thread_id)
        if self.thread_reads == 2:
            self.drifted = True
        return messages

    def case(self, mapping: object) -> CaseEvidence:
        self.case_reads += 1
        evidence = super().case(mapping)
        if not self.drifted:
            return evidence
        if self.drift == "mapping":
            assert self.mapping is not None
            object.__setattr__(self.mapping, "template_version", "drifted-template")
            return evidence
        if self.drift == "terminal":
            return replace(
                evidence,
                activity_active=False,
                activity_fingerprint="coop-terminal-during-gmail-read",
                review_reason="coop_task_terminal",
            )
        if self.drift == "mute":
            return replace(evidence, muted=True, review_reason="coop_task_muted")
        if self.drift == "approval_author":
            return replace(
                evidence,
                observation=replace(evidence.observation, approval_author_user_id=77),
            )
        if self.drift == "approval_fingerprint":
            return replace(
                evidence,
                observation=replace(evidence.observation, approval_fingerprint="approval-v2"),
            )
        if self.drift == "approval_comment":
            return replace(
                evidence,
                observation=replace(evidence.observation, approval_comment_id=99),
            )
        if self.drift == "topology":
            return replace(
                evidence,
                topology_valid=False,
                review_reason="master_task_terminal",
            )
        return evidence


class OrderedSource(Source):
    def __init__(self, events: list[str]) -> None:
        super().__init__()
        self.events = events

    def assert_bot_identity(self, mappings: list[CaseMapping]) -> None:
        self.events.append("identity")
        super().assert_bot_identity(mappings)

    def case(self, mapping: object) -> CaseEvidence:
        self.events.append("case")
        return super().case(mapping)

    def thread(self, thread_id: str) -> list[ThreadMessage]:
        self.events.append("thread")
        return super().thread(thread_id)


class OrderedStateStore(StateStore):
    def __init__(self, path: Path, events: list[str]) -> None:
        super().__init__(path)
        self.events = events

    def begin_dispatch(self, action_key: str) -> bool:
        self.events.append("begin_dispatch")
        return super().begin_dispatch(action_key)


class LostAckDelivery:
    def __init__(self) -> None:
        self.payload: DispatchPayload | None = None

    def send(self, payload: DispatchPayload) -> None:
        self.payload = payload
        raise RuntimeError("ack_lost")


class FlakyCommentSource(Source):
    def __init__(self) -> None:
        super().__init__()
        self.reject_comment = True

    def append_comment(self, task_id: int, comment: str, event_key: str) -> None:
        if self.reject_comment:
            raise RuntimeError("vikunja_temporarily_unavailable")
        super().append_comment(task_id, comment, event_key)


class SuccessfulDelivery:
    def __init__(self, source: Source) -> None:
        self.source = source
        self.calls = 0

    def send(self, payload: DispatchPayload) -> None:
        self.calls += 1
        self.source.thread_messages.append(
            ThreadMessage(
                f"sent-{self.calls}",
                payload.thread_id,
                payload.account,
                payload.recipient,
                payload.body,
                ("SENT",),
                2,
                False,
                payload.language,
                payload.rfc_message_id,
                payload.reply_subject,
            )
        )


class OrderedDelivery(SuccessfulDelivery):
    def __init__(self, source: Source, events: list[str]) -> None:
        super().__init__(source)
        self.events = events

    def send(self, payload: DispatchPayload) -> None:
        self.events.append("send")
        super().send(payload)


def mapping_file(path: Path) -> Path:
    snapshot = Source().thread_messages
    path.write_text(
        json.dumps(
            {
                "schema_version": 4,
                "cases": [
                    {
                        "case_id": "case-1",
                        "mapping_version": "v1",
                        "topology": "single",
                        "coop_task_id": 101,
                        "master_task_id": None,
                        "ha_video_task_id": 202,
                        "kind": "dedicated",
                        "source_task_id": 202,
                        "gmail_thread_id": "thread-1",
                        "account": "creator@example.test",
                        "recipient": "partner@example.test",
                        "language": "de",
                        "template_version": "due-confirmation-v1",
                        "signature": "Viele Grüße\\nSascha",
                        "due_date_semantics": "partner_publication_date",
                        "provenance": "sascha-approved:decision-42",
                        "authorized_vikunja_user_id": 1,
                        "coop_project_id": 10,
                        "coop_view_id": 20,
                        "master_project_id": None,
                        "master_view_id": None,
                        "evidence_attestation_version": "gmail-thread-evidence-v1",
                        "evidence_kind": "none",
                        "evidence_message_id": "inbound-id",
                        "evidence_date": None,
                        "evidence_latest_inbound_message_id": "inbound-id",
                        "evidence_latest_inbound_timestamp": 1,
                        "evidence_thread_digest": thread_evidence_digest(snapshot),
                    }
                ],
            }
        )
    )
    return path


def package_mapping_file(path: Path) -> Path:
    mapping_file(path)
    payload = json.loads(path.read_text())
    payload["cases"][0].update(
        topology="package_deliverable",
        master_task_id=300,
        master_project_id=10,
        master_view_id=20,
    )
    path.write_text(json.dumps(payload))
    return path


def test_mapping_is_explicit_versioned_and_rejects_unknown_fields(tmp_path: Path) -> None:
    path = mapping_file(tmp_path / "mapping.json")
    mappings = load_mappings(path)
    assert mappings[0].source_task_id == 202

    payload = json.loads(path.read_text())
    payload["cases"][0]["fuzzy_route"] = True
    path.write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="mapping_fields_invalid"):
        load_mappings(path)


@pytest.mark.parametrize("actor_id", [None, "1", True, 0, -1, 2, 42])
def test_mapping_rejects_authorized_actor_id_other_than_exact_int_one(
    tmp_path: Path, actor_id: object
) -> None:
    path = mapping_file(tmp_path / "mapping.json")
    payload = json.loads(path.read_text())
    payload["cases"][0]["authorized_vikunja_user_id"] = actor_id
    path.write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="mapping_contract_invalid"):
        load_mappings(path)


def test_actor_id_drift_immediately_before_dispatch_invalidates_intent(tmp_path: Path) -> None:
    mappings = load_mappings(mapping_file(tmp_path / "mapping.json"))
    store = StateStore(tmp_path / "state.sqlite3")
    source = ApprovalDriftImmediatelyBeforeDispatchSource()
    ShadowWorker(store, source).run(mappings)
    source.due, source.revision = "2026-03-11", "r2"
    delivery = LostAckDelivery()
    result = LiveWorker(store, source, delivery).run(mappings)
    assert result[0]["state"] == "REVIEW_REQUIRED"
    assert result[0]["reason"] == "approval_actor_drift"
    assert delivery.payload is None
    assert store.pending_work("case-1") is None


def test_bot_profile_drift_immediately_before_dispatch_fails_closed(tmp_path: Path) -> None:
    mappings = load_mappings(mapping_file(tmp_path / "mapping.json"))
    store = StateStore(tmp_path / "state.sqlite3")
    source = BotProfileDriftImmediatelyBeforeDispatchSource()
    ShadowWorker(store, source).run(mappings)
    source.due, source.revision = "2026-03-11", "r2"
    delivery = LostAckDelivery()

    with pytest.raises(ValueError, match="vikunja_bot_identity_invalid"):
        LiveWorker(store, source, delivery).run(mappings)

    assert delivery.payload is None
    assert source.identity_checks == 3


def test_final_case_recheck_blocks_control_plane_drift_during_identity_check(
    tmp_path: Path,
) -> None:
    mappings = load_mappings(mapping_file(tmp_path / "mapping.json"))
    store = StateStore(tmp_path / "state.sqlite3")
    source = ControlPlaneDriftDuringFinalIdentitySource()
    ShadowWorker(store, source).run(mappings)
    source.due, source.revision = "2026-03-11", "r2"
    delivery = LostAckDelivery()

    result = LiveWorker(store, source, delivery).run(mappings)

    assert result[0]["state"] == "REVIEW_REQUIRED"
    assert result[0]["reason"] == "pending_source_drift"
    assert source.identity_checks == 3
    assert source.case_reads == 4
    assert delivery.payload is None
    assert store.pending_work("case-1") is None


def test_terminal_transition_immediately_before_dispatch_invalidates_intent(tmp_path: Path) -> None:
    mappings = load_mappings(mapping_file(tmp_path / "mapping.json"))
    store = StateStore(tmp_path / "state.sqlite3")
    source = TerminalImmediatelyBeforeDispatchSource()
    ShadowWorker(store, source).run(mappings)
    source.due, source.revision = "2026-03-11", "r2"
    delivery = LostAckDelivery()
    result = LiveWorker(store, source, delivery).run(mappings)
    assert result[0]["state"] == "REVIEW_REQUIRED"
    assert result[0]["reason"] == "coop_task_terminal"
    assert delivery.payload is None
    assert store.pending_work("case-1") is None


@pytest.mark.parametrize(
    ("drift", "reason"),
    [
        ("terminal", "coop_task_terminal"),
        ("approval_author", "approval_actor_drift"),
        ("approval_fingerprint", "approval_actor_drift"),
        ("approval_comment", "pending_source_drift"),
        ("topology", "master_task_terminal"),
        ("mapping", "pending_source_drift"),
    ],
)
def test_final_gate_blocks_drift_that_occurs_during_last_gmail_read(
    tmp_path: Path, drift: str, reason: str
) -> None:
    mapping_path = tmp_path / "mapping.json"
    mappings = load_mappings(
        package_mapping_file(mapping_path) if drift == "topology" else mapping_file(mapping_path)
    )
    store = StateStore(tmp_path / "state.sqlite3")
    source = DriftDuringFinalGmailReadSource(drift)
    source.mapping = mappings[0]
    ShadowWorker(store, source).run(mappings)
    source.due, source.revision = "2026-03-11", "r2"
    delivery = LostAckDelivery()

    result = LiveWorker(store, source, delivery).run(mappings)

    assert result[0]["state"] == "REVIEW_REQUIRED"
    assert result[0]["reason"] == reason
    assert source.case_reads == 4
    assert source.thread_reads == 2
    assert delivery.payload is None
    assert store.pending_work("case-1") is None


def test_final_gate_blocks_inherited_mute_set_during_last_gmail_read(tmp_path: Path) -> None:
    mappings = load_mappings(package_mapping_file(tmp_path / "mapping.json"))
    store = StateStore(tmp_path / "state.sqlite3")
    source = DriftDuringFinalGmailReadSource("mute")
    ShadowWorker(store, source).run(mappings)
    source.due, source.revision = "2026-03-11", "r2"
    delivery = LostAckDelivery()

    result = LiveWorker(store, source, delivery).run(mappings)

    assert result[0]["state"] == "MUTED_BASELINE"
    assert source.case_reads == 4
    assert source.thread_reads == 2
    assert delivery.payload is None
    assert store.pending_work("case-1") is None


def test_final_gate_is_immediately_adjacent_to_dispatch_without_external_read(
    tmp_path: Path,
) -> None:
    mappings = load_mappings(mapping_file(tmp_path / "mapping.json"))
    events: list[str] = []
    store = OrderedStateStore(tmp_path / "state.sqlite3", events)
    source = OrderedSource(events)
    ShadowWorker(store, source).run(mappings)
    source.due, source.revision = "2026-03-11", "r2"
    delivery = OrderedDelivery(source, events)

    result = LiveWorker(store, source, delivery).run(mappings)

    assert result[0]["state"] == "SENT_VERIFIED"
    assert delivery.calls == 1
    dispatch = events.index("begin_dispatch")
    assert events[dispatch - 2 : dispatch + 2] == ["identity", "case", "begin_dispatch", "send"]


def test_terminal_before_candidate_rebaselines_without_transition(tmp_path: Path) -> None:
    mappings = load_mappings(mapping_file(tmp_path / "mapping.json"))
    store = StateStore(tmp_path / "state.sqlite3")
    source = Source()
    evidence = source.case(mappings[0])
    source.case = lambda _mapping: replace(  # type: ignore[method-assign]
        evidence,
        activity_active=False,
        activity_fingerprint="terminal",
        review_reason="coop_task_terminal",
    )
    result = ShadowWorker(store, source).run(mappings)
    assert result[0]["state"] == "REVIEW_REQUIRED"
    assert store.count("transitions") == 0


def test_attempted_send_after_terminal_transition_is_reconciliation_only(tmp_path: Path) -> None:
    mappings = load_mappings(mapping_file(tmp_path / "mapping.json"))
    store = StateStore(tmp_path / "state.sqlite3")
    source = Source()
    ShadowWorker(store, source).run(mappings)
    source.due, source.revision = "2026-03-11", "r2"
    first_delivery = LostAckDelivery()
    assert LiveWorker(store, source, first_delivery).run(mappings)[0]["state"] == "SEND_UNCERTAIN"
    evidence = source.case(mappings[0])
    source.case = lambda _mapping: replace(  # type: ignore[method-assign]
        evidence, activity_active=False, review_reason="coop_task_terminal"
    )
    second_delivery = LostAckDelivery()
    result = LiveWorker(store, source, second_delivery).run(mappings)
    assert result[0]["state"] == "SEND_UNCERTAIN"
    assert second_delivery.payload is None


def test_mapping_rejects_duplicate_canonical_ledger(tmp_path: Path) -> None:
    path = mapping_file(tmp_path / "mapping.json")
    payload = json.loads(path.read_text())
    duplicate = dict(payload["cases"][0])
    duplicate["case_id"] = "case-2"
    duplicate["source_task_id"] = 303
    duplicate["ha_video_task_id"] = 303
    payload["cases"].append(duplicate)
    path.write_text(json.dumps(payload))

    with pytest.raises(ValueError, match="mapping_duplicate_ledger"):
        load_mappings(path)


def test_lost_ack_is_reconciled_on_unchanged_repoll_without_second_send(tmp_path: Path) -> None:
    mappings = load_mappings(mapping_file(tmp_path / "mapping.json"))
    store = StateStore(tmp_path / "state.sqlite3")
    source = Source()
    delivery = LostAckDelivery()
    ShadowWorker(store, source).run(mappings)
    source.due = "2026-03-11"
    source.revision = "r2"

    first = LiveWorker(store, source, delivery).run(mappings)

    assert first[0]["state"] == "SEND_UNCERTAIN"
    assert delivery.payload is not None
    payload = delivery.payload
    source.thread_messages.append(
        ThreadMessage(
            "sent-1",
            payload.thread_id,
            payload.account,
            payload.recipient,
            payload.body,
            ("SENT",),
            2,
            False,
            payload.language,
            payload.rfc_message_id,
            payload.reply_subject,
        )
    )

    second_delivery = LostAckDelivery()
    second = LiveWorker(store, source, second_delivery).run(mappings)

    assert second[0]["state"] == "SENT_VERIFIED"
    assert second_delivery.payload is None
    assert len(source.comments) == 1


def test_attempted_send_reconciles_without_rereading_new_terminal_state(tmp_path: Path) -> None:
    mappings = load_mappings(mapping_file(tmp_path / "mapping.json"))
    store = StateStore(tmp_path / "state.sqlite3")
    source = TerminalAfterAttemptSource()
    ShadowWorker(store, source).run(mappings)
    source.due, source.revision = "2026-03-11", "r2"
    first_delivery = LostAckDelivery()

    first = LiveWorker(store, source, first_delivery).run(mappings)
    reads_after_attempt = source.case_reads
    source.terminal = True
    second_delivery = LostAckDelivery()
    second = LiveWorker(store, source, second_delivery).run(mappings)

    assert first[0]["state"] == second[0]["state"] == "SEND_UNCERTAIN"
    assert second[0]["reason"] == "attempted_reconciliation"
    assert source.case_reads == reads_after_attempt
    assert second_delivery.payload is None


def test_verified_send_comment_recovers_before_due_drift_gate(tmp_path: Path) -> None:
    mappings = load_mappings(mapping_file(tmp_path / "mapping.json"))
    store = StateStore(tmp_path / "state.sqlite3")
    source = FlakyCommentSource()
    ShadowWorker(store, source).run(mappings)
    source.due, source.revision = "2026-03-11", "r2"

    with pytest.raises(RuntimeError, match="vikunja_temporarily_unavailable"):
        LiveWorker(store, source, SuccessfulDelivery(source)).run(mappings)

    pending = store.pending_work("case-1")
    assert pending is not None
    assert pending.outbox_state == "SENT_VERIFIED"
    source.due, source.revision = "2026-03-12", "r3"
    source.reject_comment = False

    result = LiveWorker(store, source, LostAckDelivery()).run(mappings)

    assert result[0]["state"] == "SENT_VERIFIED"
    assert result[0]["reason"] == "comment_reconciled"
    assert len(source.comments) == 1
    assert store.pending_work("case-1") is None


def test_lost_ack_mapping_drift_uses_persisted_ledger_and_thread(tmp_path: Path) -> None:
    mappings = load_mappings(mapping_file(tmp_path / "mapping.json"))
    store = StateStore(tmp_path / "state.sqlite3")
    source = Source()
    delivery = LostAckDelivery()
    ShadowWorker(store, source).run(mappings)
    source.due, source.revision = "2026-03-11", "r2"
    first = LiveWorker(store, source, delivery).run(mappings)
    assert first[0]["state"] == "SEND_UNCERTAIN"
    assert delivery.payload is not None
    payload = delivery.payload
    source.thread_messages.append(
        ThreadMessage(
            "sent-mapping-drift",
            payload.thread_id,
            payload.account,
            payload.recipient,
            payload.body,
            ("SENT",),
            3,
            False,
            payload.language,
            payload.rfc_message_id,
            payload.reply_subject,
        )
    )
    changed = CaseMapping(
        **{
            **mappings[0].__dict__,
            "coop_task_id": 999,
            "gmail_thread_id": "different-thread",
        }
    )

    second = LiveWorker(store, source, LostAckDelivery()).run([changed])

    assert second[0]["state"] == "SENT_VERIFIED"
    assert source.comments[0][0] == 101


def test_recorded_intent_resumes_after_pre_dispatch_crash(tmp_path: Path) -> None:
    mappings = load_mappings(mapping_file(tmp_path / "mapping.json"))
    mapping = mappings[0]
    store = StateStore(tmp_path / "state.sqlite3")
    source = Source()
    ShadowWorker(store, source).run(mappings)
    source.due, source.revision = "2026-03-11", "r2"
    observed = store.observe(mapping, source.task(mapping.source_task_id))
    assert observed.transition_key is not None
    old_due, new_due = store.transition_dates(observed.transition_key)
    decision = evaluate_thread(
        mapping,
        old_due=old_due,
        new_due=new_due,
        messages=source.thread(mapping.gmail_thread_id),
    )
    store.record_intent(mapping, observed.transition_key, new_due, decision)
    delivery = SuccessfulDelivery(source)

    result = LiveWorker(store, source, delivery).run(mappings)

    assert result[0]["state"] == "SENT_VERIFIED"
    assert delivery.calls == 1
    assert len(source.comments) == 1


def test_due_clear_blocks_existing_pending_candidate(tmp_path: Path) -> None:
    mappings = load_mappings(mapping_file(tmp_path / "mapping.json"))
    store = StateStore(tmp_path / "state.sqlite3")
    source = Source()
    shadow = ShadowWorker(store, source)
    shadow.run(mappings)
    source.due, source.revision = "2026-03-11", "r2"
    shadow.run(mappings)
    source.due, source.revision = None, "r3"
    delivery = LostAckDelivery()

    result = LiveWorker(store, source, delivery).run(mappings)

    assert result[0]["state"] == "REVIEW_REQUIRED"
    assert result[0]["reason"] == "pending_source_drift"
    assert delivery.payload is None
    assert store.count("transitions") == 1


def test_due_clear_immediately_before_dispatch_invalidates_intent(tmp_path: Path) -> None:
    mappings = load_mappings(mapping_file(tmp_path / "mapping.json"))
    store = StateStore(tmp_path / "state.sqlite3")
    source = DueClearedImmediatelyBeforeDispatchSource()
    ShadowWorker(store, source).run(mappings)
    source.due, source.revision = "2026-03-11", "r2"
    delivery = LostAckDelivery()

    result = LiveWorker(store, source, delivery).run(mappings)

    assert result[0]["state"] == "REVIEW_REQUIRED"
    assert result[0]["reason"] == "pending_source_drift"
    assert delivery.payload is None
    assert store.pending_work("case-1") is None


def test_gmail_thread_drift_immediately_before_dispatch_invalidates_intent(
    tmp_path: Path,
) -> None:
    mappings = load_mappings(mapping_file(tmp_path / "mapping.json"))
    store = StateStore(tmp_path / "state.sqlite3")
    source = ThreadDriftImmediatelyBeforeDispatchSource()
    ShadowWorker(store, source).run(mappings)
    source.due, source.revision = "2026-03-11", "r2"
    delivery = LostAckDelivery()

    result = LiveWorker(store, source, delivery).run(mappings)

    assert result[0]["state"] == "REVIEW_REQUIRED"
    assert result[0]["reason"] == "gmail_thread_drift"
    assert delivery.payload is None
    assert store.pending_work("case-1") is None
    with sqlite3.connect(tmp_path / "state.sqlite3") as connection:
        assert connection.execute("SELECT state FROM outbox").fetchone() == (
            "INVALIDATED_EVIDENCE",
        )


def test_new_inbound_invalidates_shadow_candidate_without_reattestation(tmp_path: Path) -> None:
    mappings = load_mappings(mapping_file(tmp_path / "mapping.json"))
    store = StateStore(tmp_path / "state.sqlite3")
    source = Source()
    shadow = ShadowWorker(store, source)
    shadow.run(mappings)
    source.due, source.revision = "2026-03-11", "r2"
    assert shadow.run(mappings)[0]["state"] == "SEND_READY_INITIAL"

    source.thread_messages.append(
        ThreadMessage(
            "new-inbound",
            "thread-1",
            "partner@example.test",
            "creator@example.test",
            "Noch eine Nachricht ohne automatische Re-Attestation.",
            (),
            2,
            False,
            "de",
            "<new-inbound@example.test>",
            "Re: Kooperation",
        )
    )

    result = shadow.run(mappings)

    assert result[0]["state"] == "REVIEW_REQUIRED"
    assert result[0]["reason"] == "evidence_attestation_missing_or_invalid"
    assert store.pending_work("case-1") is None
    assert store.count("outbox") == 0


def test_shadow_repolls_pending_and_blocks_second_transition(tmp_path: Path) -> None:
    mappings = load_mappings(mapping_file(tmp_path / "mapping.json"))
    store = StateStore(tmp_path / "state.sqlite3")
    source = Source()
    shadow = ShadowWorker(store, source)
    shadow.run(mappings)
    source.due, source.revision = "2026-03-11", "r2"

    first = shadow.run(mappings)
    same = shadow.run(mappings)
    source.due, source.revision = "2026-03-12", "r3"
    drift = shadow.run(mappings)

    assert first[0]["state"] == same[0]["state"] == "SEND_READY_INITIAL"
    assert drift[0]["state"] == "REVIEW_REQUIRED"
    assert drift[0]["reason"] == "pending_source_drift"
    assert store.count("transitions") == 1


def test_shadow_baseline_and_candidate_are_redacted_without_send_capability(tmp_path: Path) -> None:
    cases = load_mappings(mapping_file(tmp_path / "mapping.json"))
    store = StateStore(tmp_path / "state.sqlite3")
    source = Source()
    worker = ShadowWorker(store, source)

    baseline = worker.run(cases)
    source.due, source.revision = "2026-03-11", "r2"
    candidate = worker.run(cases)

    assert baseline == [
        {
            "case_hash": baseline[0]["case_hash"],
            "state": "DATE_OBSERVED",
            "reason": "baseline_created",
        }
    ]
    assert candidate[0]["state"] == "SEND_READY_INITIAL"
    assert candidate[0]["action_kind"] == "initial"
    assert "body" not in candidate[0]
    assert "recipient" not in candidate[0]
    assert not hasattr(worker, "send")
    assert store.count("outbox") == 0


def test_baseline_without_approval_seeds_watermark_without_work(tmp_path: Path) -> None:
    mappings = load_mappings(mapping_file(tmp_path / "mapping.json"))
    store = StateStore(tmp_path / "state.sqlite3")
    source = MutableApprovalSource()

    result = BaselineWorker(store, source).run(mappings)

    assert result[0]["state"] == "DATE_OBSERVED"
    assert result[0]["reason"] == "baseline_created"
    assert source.identity_checks == 1
    with sqlite3.connect(store.path) as connection:
        watermark = connection.execute(
            "SELECT source_task_id, due_at, revision, mapping_fingerprint, muted, "
            "activity_fingerprint FROM observations"
        ).fetchone()
    assert watermark is not None
    assert watermark[:3] == (202, "2026-03-10", "r1")
    assert watermark[3]
    assert watermark[4:] == (0, "fixture-active")
    assert store.count("observations") == 1
    assert store.count("transitions") == 0
    assert store.count("outbox") == 0


def test_baseline_rerun_refreshes_current_send_free_watermarks(tmp_path: Path) -> None:
    mappings = load_mappings(mapping_file(tmp_path / "mapping.json"))
    store = StateStore(tmp_path / "state.sqlite3")
    source = MutableApprovalSource()
    BaselineWorker(store, source).run(mappings)
    source.due, source.revision = "2026-03-12", "r3"

    result = BaselineWorker(store, source).run(mappings)

    assert result[0]["state"] == "DATE_OBSERVED"
    assert result[0]["reason"] == "baseline_refreshed"
    with sqlite3.connect(store.path) as connection:
        assert connection.execute(
            "SELECT due_at, revision FROM observations WHERE case_id='case-1'"
        ).fetchone() == ("2026-03-12", "r3")
    assert store.count("transitions") == 0
    assert store.count("outbox") == 0


def test_baseline_ignores_preexisting_approval_identity_and_fingerprint(tmp_path: Path) -> None:
    mappings = load_mappings(mapping_file(tmp_path / "mapping.json"))
    store = StateStore(tmp_path / "state.sqlite3")
    source = MutableApprovalSource()
    source.approve(41)

    BaselineWorker(store, source).run(mappings)

    with sqlite3.connect(store.path) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(observations)")}
    assert "approval_comment_id" not in columns
    assert "approval_author_user_id" not in columns
    assert "approval_fingerprint" not in columns
    assert store.count("transitions") == 0
    assert store.count("outbox") == 0


def test_bot_approval_is_never_accepted_after_baseline(tmp_path: Path) -> None:
    mappings = load_mappings(mapping_file(tmp_path / "mapping.json"))
    store = StateStore(tmp_path / "state.sqlite3")
    source = MutableApprovalSource()
    BaselineWorker(store, source).run(mappings)
    source.due, source.revision = "2026-03-11", "r2"
    source.approve(42, author_user_id=2)

    result = ShadowWorker(store, source).run(mappings)

    assert result[0]["state"] == "REVIEW_REQUIRED"
    assert result[0]["reason"] == "approval_actor_invalid"
    assert store.count("transitions") == 0
    assert store.count("outbox") == 0


def test_approval_added_after_baseline_without_due_change_does_not_catch_up(
    tmp_path: Path,
) -> None:
    mappings = load_mappings(mapping_file(tmp_path / "mapping.json"))
    store = StateStore(tmp_path / "state.sqlite3")
    source = MutableApprovalSource()
    BaselineWorker(store, source).run(mappings)
    source.approve(43)

    result = ShadowWorker(store, source).run(mappings)

    assert result[0]["state"] == "NOOP"
    assert result[0]["reason"] == "unchanged"
    assert store.count("transitions") == 0
    assert store.count("outbox") == 0


def test_post_baseline_due_change_with_new_human_approval_is_eligible(tmp_path: Path) -> None:
    mappings = load_mappings(mapping_file(tmp_path / "mapping.json"))
    store = StateStore(tmp_path / "state.sqlite3")
    source = MutableApprovalSource()
    BaselineWorker(store, source).run(mappings)
    source.due, source.revision = "2026-03-11", "r2"
    source.approve(44)

    result = ShadowWorker(store, source).run(mappings)

    assert result[0]["state"] == "SEND_READY_INITIAL"
    pending = store.pending_work("case-1")
    assert pending is not None
    assert pending.approval_comment_id == 44
    assert pending.approval_author_user_id == 1
    assert pending.approval_fingerprint == "approval-44-1"
    assert store.count("transitions") == 1
    assert store.count("outbox") == 0
