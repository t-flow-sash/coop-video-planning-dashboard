from __future__ import annotations

import concurrent.futures
import random
import sqlite3
import string
from dataclasses import replace
from pathlib import Path

import pytest

from app.due_confirmation.core import (
    CaseMapping,
    DueObservation,
    StateStore,
    ThreadMessage,
    normalize_due,
    thread_evidence_digest,
)
from app.due_confirmation.core import evaluate_thread as evaluate_thread_production

pytestmark = pytest.mark.no_db


def mapping() -> CaseMapping:
    return CaseMapping(
        case_id="case-1",
        mapping_version="v1",
        coop_task_id=101,
        ha_video_task_id=202,
        kind="dedicated",
        source_task_id=202,
        gmail_thread_id="thread-1",
        account="creator@example.test",
        recipient="partner@example.test",
        language="de",
        template_version="due-confirmation-v1",
        signature="Viele Grüße\nSascha",
        due_date_semantics="partner_publication_date",
        provenance="sascha-approved:decision-42",
        authorized_vikunja_user_id=42,
        coop_project_id=10,
        coop_view_id=20,
        evidence_attestation_version="gmail-thread-evidence-v1",
        evidence_kind="none",
        evidence_message_id="unattested",
        evidence_date=None,
        evidence_latest_inbound_message_id="unattested",
        evidence_latest_inbound_timestamp=0,
        evidence_thread_digest="0" * 64,
    )


def observation(due: str | None = "2026-03-10", revision: str = "r1") -> DueObservation:
    return DueObservation(
        task_id=202,
        due_at=due,
        revision=revision,
        actor="sascha",
        actor_kind="human",
        related_coop_task_id=101,
        due_decision_proof=True,
        approval_comment_id=7,
        approval_author_user_id=42,
        approval_fingerprint="approval-v1",
    )


def test_first_observation_is_baseline_without_event(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.sqlite3")

    result = store.observe(mapping(), observation())

    assert result.state == "DATE_OBSERVED"
    assert result.reason == "baseline_created"
    assert result.transition_key is None
    assert store.count("transitions") == 0
    assert store.count("outbox") == 0
    with sqlite3.connect(tmp_path / "state.sqlite3") as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert connection.execute("PRAGMA synchronous").fetchone()[0] == 2
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 6
        transition_columns = {
            str(row[1]) for row in connection.execute("PRAGMA table_info('transitions')")
        }
        assert {
            "evidence_attestation_version",
            "evidence_kind",
            "evidence_message_id",
            "evidence_date",
            "evidence_latest_inbound_message_id",
            "evidence_latest_inbound_timestamp",
            "evidence_thread_digest",
        } <= transition_columns


def test_mapping_fingerprint_drift_blocks_existing_baseline(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.sqlite3")
    original = mapping()
    store.observe(original, observation("2026-03-10", "r1"))
    changed = CaseMapping(**{**original.__dict__, "recipient": "other@example.test"})

    result = store.observe(changed, observation("2026-03-11", "r2"))

    assert result.state == "REVIEW_REQUIRED"
    assert result.reason == "mapping_drift"
    assert store.count("transitions") == 0


def test_authorized_actor_id_drift_blocks_existing_baseline(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.sqlite3")
    original = mapping()
    store.observe(original, observation())
    store.observe(original, observation("2026-03-11", "r2"))
    assert store.pending_work(original.case_id) is not None
    changed = replace(original, authorized_vikunja_user_id=77)
    result = store.observe(
        changed,
        replace(
            observation("2026-03-11", "r2"),
            approval_author_user_id=77,
            approval_fingerprint="approval-v2",
        ),
    )
    assert result.state == "REVIEW_REQUIRED"
    assert result.reason == "mapping_drift"
    assert store.pending_work(original.case_id) is None


def test_approval_invalidation_removes_candidate_and_cannot_revive(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.sqlite3")
    case = mapping()
    store.observe(case, observation())
    store.observe(case, observation("2026-03-11", "r2"))
    assert store.pending_work(case.case_id) is not None

    store.invalidate_case_approval(case.case_id)
    assert store.pending_work(case.case_id) is None

    result = store.observe(case, observation("2026-03-11", "r2"))
    assert result.state == "NOOP"
    assert store.pending_work(case.case_id) is None


def test_unversioned_existing_sqlite_is_rejected(tmp_path: Path) -> None:
    state = tmp_path / "state.sqlite3"
    with sqlite3.connect(state) as connection:
        connection.execute("CREATE TABLE legacy(value TEXT)")

    with pytest.raises(ValueError, match="state_schema_version_invalid"):
        StateStore(state)


def test_empty_v5_ledger_migrates_to_activity_watermark_schema(tmp_path: Path) -> None:
    state = tmp_path / "state.sqlite3"
    StateStore(state)
    with sqlite3.connect(state) as connection:
        connection.execute("ALTER TABLE observations DROP COLUMN activity_fingerprint")
        connection.execute("PRAGMA user_version=5")

    StateStore(state)

    with sqlite3.connect(state) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 6
        columns = {row[1] for row in connection.execute("PRAGMA table_info(observations)")}
    assert "activity_fingerprint" in columns


def test_nonempty_v5_ledger_requires_explicit_rebaseline_migration(tmp_path: Path) -> None:
    state = tmp_path / "state.sqlite3"
    store = StateStore(state)
    store.observe(mapping(), observation())
    with sqlite3.connect(state) as connection:
        connection.execute("ALTER TABLE observations DROP COLUMN activity_fingerprint")
        connection.execute("PRAGMA user_version=5")

    with pytest.raises(ValueError, match="state_schema_migration_requires_empty"):
        StateStore(state)


def test_versioned_sqlite_with_missing_column_is_rejected(tmp_path: Path) -> None:
    state = tmp_path / "state.sqlite3"
    StateStore(state)
    with sqlite3.connect(state) as connection:
        connection.execute("ALTER TABLE observations DROP COLUMN revision")

    with pytest.raises(ValueError, match="state_schema_drift"):
        StateStore(state)


def test_versioned_sqlite_with_removed_unique_constraint_is_rejected(tmp_path: Path) -> None:
    state = tmp_path / "state.sqlite3"
    StateStore(state)
    with sqlite3.connect(state) as connection:
        ddl = str(
            connection.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'outbox'"
            ).fetchone()[0]
        )
        connection.execute("ALTER TABLE outbox RENAME TO old_outbox")
        connection.execute(
            ddl.replace("transition_key TEXT NOT NULL UNIQUE", "transition_key TEXT NOT NULL")
        )
        connection.execute("DROP TABLE old_outbox")

    with pytest.raises(ValueError, match="state_schema_drift"):
        StateStore(state)


def test_due_change_creates_one_transition_and_repoll_is_noop(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.sqlite3")
    store.observe(mapping(), observation())

    changed = store.observe(mapping(), observation("2026-03-11", "r2"))
    repeated = store.observe(mapping(), observation("2026-03-11", "r2"))

    assert changed.state == "UNINFORMED_INTERNAL_DATE"
    assert changed.transition_key is not None
    assert repeated == type(repeated)("NOOP", "unchanged")
    assert store.count("transitions") == 1


def test_clear_and_unrelated_task_never_create_transition(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.sqlite3")
    store.observe(mapping(), observation())

    cleared = store.observe(mapping(), observation(None, "r2"))
    unrelated = store.observe(
        mapping(), DueObservation(999, "2026-03-12", "r3", "sascha", "human", None, True)
    )

    assert cleared.state == "NOOP"
    assert cleared.reason == "due_cleared"
    assert unrelated.state == "INELIGIBLE"
    assert store.count("transitions") == 0


def test_mapping_source_and_provenance_are_fail_closed(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.sqlite3")
    invalid_parent = observation()
    invalid_parent = DueObservation(**{**invalid_parent.__dict__, "related_coop_task_id": 999})
    integration = CaseMapping(
        **{**mapping().__dict__, "kind": "integration", "source_task_id": 202}
    )

    relation = store.observe(integration, invalid_parent)
    automated = store.observe(
        mapping(), DueObservation(202, "2026-03-10", "r1", "bot", "automation", 101, False)
    )

    assert relation.state == "REVIEW_REQUIRED"
    assert relation.reason == "mapping_or_relation_drift"
    assert automated.state == "REVIEW_REQUIRED"
    assert automated.reason == "actor_not_human"


def test_parent_child_mirror_converges_on_one_commitment(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.sqlite3")
    case = CaseMapping(**{**mapping().__dict__, "kind": "integration"})
    store.observe(case, observation())

    child = store.observe(
        case, replace(observation("2026-03-11", "r2"), task_id=101, related_coop_task_id=202)
    )
    parent = store.observe(case, observation("2026-03-11", "r2"))

    assert child.state == "INELIGIBLE"
    assert parent.state == "UNINFORMED_INTERNAL_DATE"
    assert store.count("transitions") == 1


def message(
    message_id: str,
    sender: str,
    recipient: str,
    text: str,
    *,
    sent: bool = False,
    attachments: bool = False,
    timestamp: int = 1,
) -> ThreadMessage:
    return ThreadMessage(
        message_id=message_id,
        thread_id="thread-1",
        sender=sender,
        recipient=recipient,
        text=text,
        labels=("SENT",) if sent else ("INBOX",),
        internal_date=timestamp,
        has_attachments=attachments,
        language="de",
        rfc_message_id=f"<{message_id}@example.test>",
        subject="Video cooperation",
    )


def evaluate_thread(
    case: CaseMapping,
    *,
    old_due: str | None,
    new_due: str,
    messages: list[ThreadMessage],
):
    """Keep legacy classifier tests explicit while production requires an attestation."""
    if case.evidence_thread_digest != thread_evidence_digest(messages):
        sent_with_new = next(
            (
                item
                for item in messages
                if "SENT" in item.labels and (new_due in item.text or "11.03.2026" in item.text)
            ),
            None,
        )
        proposal = next(
            (
                item
                for item in messages
                if "SENT" not in item.labels
                and new_due in item.text
                and any(word in item.text.casefold() for word in ("könnt", "could", "propos"))
            ),
            None,
        )
        if sent_with_new is not None:
            case = attested_mapping(
                messages,
                "confirmed",
                evidence_message_id=sent_with_new.message_id,
                evidence_date=new_due,
            )
        elif old_due is not None:
            evidence = next(
                (item for item in messages if old_due in item.text),
                next(item for item in messages if "SENT" not in item.labels),
            )
            case = attested_mapping(
                messages,
                "confirmed",
                evidence_message_id=evidence.message_id,
                evidence_date=old_due,
            )
        elif proposal is not None:
            case = attested_mapping(
                messages,
                "proposal",
                evidence_message_id=proposal.message_id,
                evidence_date=new_due,
            )
        else:
            case = attested_mapping(messages, "none")
    return evaluate_thread_production(case, old_due=old_due, new_due=new_due, messages=messages)


def test_identical_sent_confirmation_is_suppressed() -> None:
    decision = evaluate_thread(
        mapping(),
        old_due=None,
        new_due="2026-03-11",
        messages=[
            message("in-1", "partner@example.test", "creator@example.test", "Hallo Sascha"),
            message(
                "out-1",
                "creator@example.test",
                "partner@example.test",
                "Der Veröffentlichungstermin ist der 2026-03-11.",
                sent=True,
                timestamp=2,
            ),
        ],
    )

    assert decision.state == "ALREADY_CONFIRMED"
    assert decision.action_kind is None


def test_display_name_mailboxes_are_canonicalized() -> None:
    decision = evaluate_thread(
        mapping(),
        old_due=None,
        new_due="2026-03-11",
        messages=[
            message(
                "in-1",
                "Partner Name <partner@example.test>",
                "Sascha <creator@example.test>",
                "Hallo Sascha",
            )
        ],
    )

    assert decision.state == "SEND_READY_INITIAL"


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("Der Termin ist 2026-03-12.", "unexpected_thread_date"),
        ("Wir sagen die Kooperation ab.", "withdrawal_or_postponement"),
    ],
)
def test_conflicting_date_or_withdrawal_is_review(text: str, reason: str) -> None:
    decision = evaluate_thread(
        mapping(),
        old_due=None,
        new_due="2026-03-11",
        messages=[message("in-1", "partner@example.test", "creator@example.test", text)],
    )

    assert decision.state == "REVIEW_REQUIRED"
    assert decision.reason == reason


def test_identical_german_date_is_normalized_and_suppressed() -> None:
    decision = evaluate_thread(
        mapping(),
        old_due=None,
        new_due="2026-03-11",
        messages=[
            message("in-1", "partner@example.test", "creator@example.test", "Hallo Sascha"),
            message(
                "out-1",
                "creator@example.test",
                "partner@example.test",
                "Der Veröffentlichungstermin ist der 11.03.2026.",
                sent=True,
                timestamp=2,
            ),
        ],
    )

    assert decision.state == "ALREADY_CONFIRMED"


@pytest.mark.parametrize(
    "text",
    [
        "Wie wäre es am 11. März 2026?",
        "Could you publish on March 12, 2026?",
        "Could you publish on 11 March, 2026?",
        "Could you publish on Mar. 12, 2026?",
        "Could you publish tomorrow?",
        "Could you publish next Friday?",
        "Könnt ihr morgen veröffentlichen?",
        "Könnt ihr nächsten Freitag veröffentlichen?",
        "Could you publish in two weeks?",
        "Könnt ihr in zwei Wochen veröffentlichen?",
        "Could you publish at the end of the month?",
        "Könnt ihr Ende des Monats veröffentlichen?",
        "Could you publish in March?",
        "Könnt ihr bis zum 3. veröffentlichen?",
        "Könnt ihr bis zum dritten veröffentlichen?",
        "Bitte am dritten veröffentlichen.",
        "Could you publish by the twenty-first?",
        "Could you publish on the twenty-second?",
        "Please publish on 2026/03/12.",
        "Please publish on 12-03-2026.",
        "Please publish on 2026-3-12.",
        "Please publish on 2026-03-1.",
        "03/12/2026",
    ],
)
def test_unparsed_natural_language_date_is_review(text: str) -> None:
    decision = evaluate_thread(
        mapping(),
        old_due=None,
        new_due="2026-03-11",
        messages=[
            message(
                "in-1",
                "partner@example.test",
                "creator@example.test",
                text,
            )
        ],
    )

    assert decision.state == "REVIEW_REQUIRED"
    assert decision.reason == "date_format_unparsed"


@pytest.mark.parametrize("time_word", ["noon", "midnight"])
def test_named_english_time_is_review(time_word: str) -> None:
    decision = evaluate_thread(
        mapping(),
        old_due=None,
        new_due="2026-03-11",
        messages=[
            message(
                "in-1",
                "partner@example.test",
                "creator@example.test",
                f"Could you publish at {time_word} on 2026-03-11?",
            )
        ],
    )

    assert decision.state == "REVIEW_REQUIRED"
    assert decision.reason == "time_present"


def test_partner_proposal_then_local_adoption_is_acceptance() -> None:
    decision = evaluate_thread(
        mapping(),
        old_due=None,
        new_due="2026-03-11",
        messages=[
            message(
                "in-1",
                "partner@example.test",
                "creator@example.test",
                "Könntest du am 2026-03-11 veröffentlichen?",
            )
        ],
    )

    assert decision.state == "SEND_READY_ACCEPTANCE"
    assert decision.action_kind == "acceptance"
    assert decision.reply_to_message_id == "<in-1@example.test>"


def test_changed_date_is_change_notice_not_initial() -> None:
    decision = evaluate_thread(
        mapping(),
        old_due="2026-03-10",
        new_due="2026-03-11",
        messages=[
            message(
                "out-old",
                "creator@example.test",
                "partner@example.test",
                "Der Termin ist 2026-03-10.",
                sent=True,
            ),
            message(
                "in-1",
                "partner@example.test",
                "creator@example.test",
                "Danke für den Termin.",
                timestamp=2,
            ),
        ],
    )

    assert decision.state == "SEND_READY_CHANGE"
    assert decision.action_kind == "change"
    assert "2026-03-10" in decision.body
    assert "2026-03-11" in decision.body


@pytest.mark.parametrize(
    ("messages", "reason"),
    [
        (
            [
                message(
                    "in", "partner@example.test", "creator@example.test", "Falls 2026-03-11 klappt"
                )
            ],
            "conditional_or_material_scope",
        ),
        (
            [
                message(
                    "in",
                    "partner@example.test",
                    "creator@example.test",
                    "2026-03-11 oder 2026-03-12?",
                )
            ],
            "multiple_or_conflicting_dates",
        ),
        (
            [
                message(
                    "in",
                    "partner@example.test",
                    "creator@example.test",
                    "Termin 2026-03-11",
                    attachments=True,
                )
            ],
            "attachment_present",
        ),
        (
            [message("in", "other@example.test", "creator@example.test", "Termin 2026-03-11")],
            "participant_mismatch",
        ),
        (
            [
                message(
                    "in",
                    "partner@example.test",
                    "creator@example.test",
                    "Termin und Nutzungsrechte 2026-03-11",
                )
            ],
            "conditional_or_material_scope",
        ),
    ],
)
def test_ambiguous_evidence_requires_review(messages: list[ThreadMessage], reason: str) -> None:
    decision = evaluate_thread(mapping(), old_due=None, new_due="2026-03-11", messages=messages)

    assert decision.state == "REVIEW_REQUIRED"
    assert decision.reason == reason


def _ready_transition(store: StateStore) -> str:
    store.observe(mapping(), observation())
    result = store.observe(mapping(), observation("2026-03-11", "r2"))
    assert result.transition_key
    return result.transition_key


def test_outbox_commitment_is_unique_and_bound_to_payload(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.sqlite3")
    transition_key = _ready_transition(store)
    decision = evaluate_thread(
        mapping(),
        old_due="2026-03-10",
        new_due="2026-03-11",
        messages=[message("in", "partner@example.test", "creator@example.test", "Hallo")],
    )

    first = store.record_intent(mapping(), transition_key, "2026-03-11", decision)
    second = store.record_intent(mapping(), transition_key, "2026-03-11", decision)

    assert first == second
    assert first.state == "SEND_INTENT_RECORDED"
    assert first.thread_id == "thread-1"
    assert first.recipient == "partner@example.test"
    assert first.language == "de"
    assert first.template_version == "due-confirmation-v1"
    assert first.rfc_message_id.startswith("<coop-")
    assert store.count("outbox") == 1


def test_approval_drift_invalidates_unattempted_outbox(tmp_path: Path) -> None:
    state = tmp_path / "state.sqlite3"
    store = StateStore(state)
    transition_key = _ready_transition(store)
    decision = evaluate_thread(
        mapping(),
        old_due="2026-03-10",
        new_due="2026-03-11",
        messages=[message("in", "partner@example.test", "creator@example.test", "Hallo")],
    )
    store.record_intent(mapping(), transition_key, "2026-03-11", decision)

    store.invalidate_case_approval(mapping().case_id)

    assert store.pending_work(mapping().case_id) is None
    with sqlite3.connect(state) as connection:
        assert connection.execute("SELECT state FROM outbox").fetchone()[0] == (
            "INVALIDATED_APPROVAL"
        )


def test_parallel_workers_only_one_claims_dispatch(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.sqlite3")
    transition_key = _ready_transition(store)
    decision = evaluate_thread(
        mapping(),
        old_due=None,
        new_due="2026-03-11",
        messages=[message("in", "partner@example.test", "creator@example.test", "Hallo")],
    )
    intent = store.record_intent(mapping(), transition_key, "2026-03-11", decision)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        won = list(executor.map(lambda _: store.begin_dispatch(intent.action_key), range(2)))

    assert won.count(True) == 1
    assert won.count(False) == 1


def test_lost_ack_reconciles_exact_sent_message_and_mismatch_blocks(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.sqlite3")
    transition_key = _ready_transition(store)
    decision = evaluate_thread(
        mapping(),
        old_due=None,
        new_due="2026-03-11",
        messages=[message("in", "partner@example.test", "creator@example.test", "Hallo")],
    )
    intent = store.record_intent(mapping(), transition_key, "2026-03-11", decision)
    assert store.begin_dispatch(intent.action_key)

    wrong = message(
        "sent-wrong", "creator@example.test", "other@example.test", decision.body, sent=True
    )
    wrong = ThreadMessage(**{**wrong.__dict__, "rfc_message_id": intent.rfc_message_id})
    assert store.reconcile(intent.action_key, [wrong]).state == "SEND_UNCERTAIN"

    exact = message(
        "sent-ok", "creator@example.test", "partner@example.test", decision.body, sent=True
    )
    exact = ThreadMessage(
        **{
            **exact.__dict__,
            "sender": "Sascha <creator@example.test>",
            "recipient": "Partner Name <partner@example.test>",
            "rfc_message_id": intent.rfc_message_id,
        }
    )
    verified = store.reconcile(intent.action_key, [exact])

    assert verified.state == "SENT_VERIFIED"
    assert verified.gmail_message_id == "sent-ok"


def test_unattempted_intent_cannot_reconcile_sent_message(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.sqlite3")
    transition_key = _ready_transition(store)
    decision = evaluate_thread(
        mapping(),
        old_due=None,
        new_due="2026-03-11",
        messages=[message("in", "partner@example.test", "creator@example.test", "Hallo")],
    )
    intent = store.record_intent(mapping(), transition_key, "2026-03-11", decision)
    exact = message(
        "sent-unattempted", "creator@example.test", "partner@example.test", decision.body, sent=True
    )
    exact = ThreadMessage(**{**exact.__dict__, "rfc_message_id": intent.rfc_message_id})

    receipt = store.reconcile(intent.action_key, [exact])

    assert receipt.state == "SEND_INTENT_RECORDED"
    assert receipt.gmail_message_id is None


def test_normalization_rejects_naive_time_and_handles_dst() -> None:
    assert normalize_due("2026-03-29") == "2026-03-29"
    assert normalize_due("2026-03-29T00:00:00+01:00") == "2026-03-29"
    with pytest.raises(ValueError, match="timezone_required"):
        normalize_due("2026-03-29T00:00:00")


def attested_mapping(
    messages: list[ThreadMessage],
    kind: str,
    *,
    evidence_message_id: str | None = None,
    evidence_date: str | None = None,
) -> CaseMapping:
    inbound = max(
        (item for item in messages if "SENT" not in item.labels),
        key=lambda item: (item.internal_date, item.message_id),
    )
    return replace(
        mapping(),
        evidence_attestation_version="gmail-thread-evidence-v1",
        evidence_kind=kind,
        evidence_message_id=evidence_message_id or inbound.message_id,
        evidence_date=evidence_date,
        evidence_latest_inbound_message_id=inbound.message_id,
        evidence_latest_inbound_timestamp=inbound.internal_date,
        evidence_thread_digest=thread_evidence_digest(messages),
    )


def test_thread_without_positive_attestation_never_becomes_send_ready() -> None:
    messages = [message("in-1", "partner@example.test", "creator@example.test", "Hallo Sascha")]

    decision = evaluate_thread_production(
        mapping(), old_due=None, new_due="2026-03-11", messages=messages
    )

    assert decision.state == "REVIEW_REQUIRED"
    assert decision.reason == "evidence_attestation_missing_or_invalid"


def test_none_attestation_allows_only_exact_unchanged_initial_snapshot() -> None:
    messages = [message("in-1", "partner@example.test", "creator@example.test", "Hallo Sascha")]
    case = attested_mapping(messages, "none")

    exact = evaluate_thread(case, old_due=None, new_due="2026-03-11", messages=messages)
    drifted = evaluate_thread_production(
        case,
        old_due=None,
        new_due="2026-03-11",
        messages=[replace(messages[0], text="Hallo Sascha, sometime in the future")],
    )
    changed = evaluate_thread_production(
        case, old_due="2026-03-10", new_due="2026-03-11", messages=messages
    )

    assert exact.state == "SEND_READY_INITIAL"
    assert drifted.state == "REVIEW_REQUIRED"
    assert changed.state == "SEND_READY_INITIAL"


@pytest.mark.parametrize("kind", ["proposal", "confirmed"])
def test_dated_attestation_binds_message_digest_and_iso_date(kind: str) -> None:
    messages = [
        message(
            "in-1",
            "partner@example.test",
            "creator@example.test",
            "Könntest du am 2026-03-11 veröffentlichen?",
        )
    ]
    case = attested_mapping(messages, kind, evidence_date="2026-03-11")

    exact = evaluate_thread(case, old_due=None, new_due="2026-03-11", messages=messages)
    wrong_date = evaluate_thread(
        replace(case, evidence_date="2026-03-12"),
        old_due=None,
        new_due="2026-03-11",
        messages=messages,
    )
    wrong_id = evaluate_thread(
        replace(case, evidence_message_id="other"),
        old_due=None,
        new_due="2026-03-11",
        messages=messages,
    )

    assert exact.state == ("SEND_READY_ACCEPTANCE" if kind == "proposal" else "ALREADY_CONFIRMED")
    assert wrong_date.state == "REVIEW_REQUIRED"
    assert wrong_id.state == "REVIEW_REQUIRED"


def test_new_inbound_and_every_snapshot_component_drift_block() -> None:
    messages = [message("in-1", "partner@example.test", "creator@example.test", "Hallo")]
    case = attested_mapping(messages, "none")
    variants = [
        [replace(messages[0], text="changed body")],
        [replace(messages[0], subject="changed header")],
        [replace(messages[0], sender="other@example.test")],
        [replace(messages[0], has_attachments=True)],
        [replace(messages[0], thread_id="other-thread")],
        [
            *messages,
            message("in-2", "partner@example.test", "creator@example.test", "new", timestamp=2),
        ],
    ]

    for variant in variants:
        decision = evaluate_thread_production(
            case, old_due=None, new_due="2026-03-11", messages=variant
        )
        assert decision.state == "REVIEW_REQUIRED"


def test_unknown_temporal_phrases_cannot_bypass_missing_attestation() -> None:
    corpus = [
        "whenever the campaign moon is right",
        "after the next firmware wave",
        "around launch-ish",
        "Q3-ish but before the fair",
        "am Brückentag danach",
        "zur blauen Stunde im Folgemonat",
        "2026-3-12",
        "the ides of March",
    ]
    rng = random.Random(20261205)
    for phrase in corpus:
        for _ in range(20):
            noise = "".join(rng.choice(string.ascii_letters + " -_,") for _ in range(24))
            messages = [
                message(
                    "in-1",
                    "partner@example.test",
                    "creator@example.test",
                    f"{noise} {phrase} {noise[::-1]}",
                )
            ]
            decision = evaluate_thread_production(
                mapping(), old_due=None, new_due="2026-03-11", messages=messages
            )
            assert decision.state == "REVIEW_REQUIRED"
            assert decision.reason == "evidence_attestation_missing_or_invalid"
