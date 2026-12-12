from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from app.vikunja_agent_bridge.bindings import BindingStore, CaseBinding
from app.vikunja_agent_bridge.intents import DraftStore, interpret
from app.vikunja_agent_bridge.operations import DueAction, DueActionLedger
from app.vikunja_agent_bridge.safety import RuntimeGate

pytestmark = pytest.mark.no_db


@pytest.mark.parametrize(
    "text",
    [
        "Das passt nicht.",
        "Nicht freigegeben.",
        "Passt für die Planung, aber noch nicht versenden.",
        "Bitte senden - nein, doch nicht.",
        "Passt nach der Korrektur.",
        "Der Termin passt.",
        "Kein Versand.",
    ],
)
def test_contextless_or_negated_approval_never_sends(text: str) -> None:
    decision = interpret(
        text,
        current_draft=True,
        muted=False,
        inbound_changed=False,
        approval_challenge=False,
    )
    assert decision.intent != "approve_send" or decision.executable is False


def test_approval_requires_one_immediately_visible_challenge() -> None:
    denied = interpret(
        "Passt, schick das bitte so raus.",
        current_draft=True,
        muted=False,
        inbound_changed=False,
        approval_challenge=False,
    )
    allowed = interpret(
        "Passt, schick das bitte so raus.",
        current_draft=True,
        muted=False,
        inbound_changed=False,
        approval_challenge=True,
    )
    assert denied.reason == "approval_context_missing"
    assert allowed.executable is True


def test_draft_body_is_rehashed_on_every_read(tmp_path: Path) -> None:
    database = tmp_path / "state.db"
    store = DraftStore(database)
    draft = store.save(task_id=9, source_comment_id=1, actor_id=1, language="de", body="A")
    with sqlite3.connect(database) as connection:
        connection.execute("UPDATE draft SET body='B' WHERE draft_id=?", (draft.draft_id,))
    with pytest.raises(ValueError, match="draft_payload_hash_invalid"):
        store.current(9)


def test_package_master_has_no_video_and_deliverable_is_exact(tmp_path: Path) -> None:
    store = BindingStore(tmp_path / "state.db")
    master = CaseBinding(10, "package-acme", None, None, "package_master")
    deliverable = CaseBinding(11, "package-acme-video", 50, 10, "dedicated")
    store.register(master)
    store.register(deliverable)
    assert store.require(10).video_task_id is None
    with pytest.raises(ValueError, match="binding_invalid"):
        store.register(CaseBinding(12, "bad-master", 51, None, "package_master"))


def _activation(path: Path, *, armed: bool = True, killed: bool = False) -> None:
    path.write_text(
        json.dumps(
            {
                "schema": 1,
                "source_sha": "a" * 40,
                "generation": 4,
                "armed": armed,
                "kill_switch": killed,
                "max_external_writes_per_run": 2,
                "max_partner_sends_per_run": 1,
            }
        )
    )


def test_runtime_gate_blocks_direct_cli_kill_and_rate(tmp_path: Path) -> None:
    activation = tmp_path / "activation.json"
    quarantine = tmp_path / "quarantine"
    state = tmp_path / "state.db"
    _activation(activation)
    gate = RuntimeGate(state, activation, quarantine, "a" * 40)
    gate.assert_writable("vikunja")
    gate.assert_writable("gmail_send")
    with pytest.raises(ValueError, match="external_write_rate_exceeded"):
        gate.assert_writable("calendar")
    _activation(activation, killed=True)
    with pytest.raises(ValueError, match="kill_switch_active"):
        RuntimeGate(state, activation, quarantine, "a" * 40).assert_writable("vikunja")
    quarantine.write_text("quarantined\n")
    with pytest.raises(ValueError, match="restore_quarantine_active"):
        RuntimeGate(state, activation, quarantine, "a" * 40).assert_writable("vikunja")


def test_due_action_is_claimed_before_any_leg_and_uncertain_never_retries(tmp_path: Path) -> None:
    ledger = DueActionLedger(tmp_path / "state.db")
    action = DueAction("event-1", 11, "2027-01-03", (11, 50), "calendar-id", "b" * 64)
    key = ledger.claim(action)
    assert ledger.status(key) == "RECORDED"
    assert ledger.begin_leg(key, "vikunja:11") is True
    assert ledger.begin_leg(key, "vikunja:11") is False
    assert ledger.leg_status(key, "vikunja:11") == "WRITE_UNCERTAIN"


def test_baseline_schema_has_cutoff_generation_and_sealed_invariants(tmp_path: Path) -> None:
    database = tmp_path / "state.db"
    from app.vikunja_agent_bridge.service import migrate

    migrate(database)
    with sqlite3.connect(database) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(baseline_generation)")}
    assert {
        "generation",
        "state",
        "cutoff",
        "inventory_digest",
        "source_sha",
        "task_denominator",
        "raw_input_denominator",
    } <= columns


def test_review_event_key_is_stable_across_error_reasons() -> None:
    from app.vikunja_agent_bridge.runtime import review_event_key

    assert review_event_key("local", 9, 12, "timeout") == review_event_key(
        "local", 9, 12, "different provider error"
    )


def test_payload_digest_binds_destination_and_body() -> None:
    from app.vikunja_agent_bridge.intents import canonical_payload_hash

    base = canonical_payload_hash(
        body="Hallo",
        subject="Re: X",
        recipient="a@example.test",
        thread_id="t1",
        inbound_id="m1",
        language="de",
        in_reply_to="<m1>",
        references="<m1>",
    )
    assert (
        base
        == hashlib.sha256(
            json.dumps(
                {
                    "body": "Hallo",
                    "in_reply_to": "<m1>",
                    "inbound_id": "m1",
                    "language": "de",
                    "recipient": "a@example.test",
                    "references": "<m1>",
                    "subject": "Re: X",
                    "thread_id": "t1",
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
    )
    assert base != canonical_payload_hash(
        body="Geändert",
        subject="Re: X",
        recipient="a@example.test",
        thread_id="t1",
        inbound_id="m1",
        language="de",
        in_reply_to="<m1>",
        references="<m1>",
    )


def test_approval_challenge_claim_is_bound_to_exact_comment(tmp_path: Path) -> None:
    store = DraftStore(tmp_path / "state.db")
    draft = store.save(task_id=9, source_comment_id=1, actor_id=1, language="de", body="A")
    store.seal_challenge(
        draft.draft_id, event_key="dialog-draft:x", payload_hash="a" * 64, comment_id=10
    )
    store.claim_challenge(draft.draft_id, payload_hash="a" * 64, comment_id=11)
    assert store.challenge(draft.draft_id, approval_comment_id=11) is not None
    assert store.challenge(draft.draft_id, approval_comment_id=12) is None
    with pytest.raises(ValueError, match="approval_challenge_claim_conflict"):
        store.claim_challenge(draft.draft_id, payload_hash="a" * 64, comment_id=12)
    store.approve_challenge(draft.draft_id, comment_id=11)
    assert store.challenge(draft.draft_id, approval_comment_id=11) is None
