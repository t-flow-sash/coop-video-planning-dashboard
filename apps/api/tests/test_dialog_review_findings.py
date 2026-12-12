from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from pathlib import Path

import pytest

from app.vikunja_agent_bridge.bindings import BindingStore, CaseBinding
from app.vikunja_agent_bridge.intents import DraftStore, interpret
from app.vikunja_agent_bridge.operations import DueAction, DueActionLedger
from app.vikunja_agent_bridge.safety import (
    RECEIPT_NAMES,
    RuntimeGate,
    binding_digest,
    control_state_digest,
    credential_fingerprint,
    receipt_bundle_digest,
    register_activation,
)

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


def test_runtime_topology_addition_does_not_invalidate_activation_control_digest(
    tmp_path: Path,
) -> None:
    from app.vikunja_agent_bridge.service import migrate

    database = tmp_path / "state.db"
    migrate(database)
    before = control_state_digest(database)
    BindingStore(database).register(CaseBinding(28, "runtime-added", 12))
    assert control_state_digest(database) == before


def test_package_master_has_no_video_and_deliverable_is_exact(tmp_path: Path) -> None:
    store = BindingStore(tmp_path / "state.db")
    master = CaseBinding(10, "package-acme", None, None, "package_master")
    deliverable = CaseBinding(11, "package-acme-video", 50, 10, "dedicated")
    store.register(master)
    store.register(deliverable)
    assert store.require(10).video_task_id is None
    with pytest.raises(ValueError, match="binding_invalid"):
        store.register(CaseBinding(12, "bad-master", 51, None, "package_master"))
    assert store.for_master(10) == (deliverable,)


def test_all_relation_inventory_is_strict_and_kind_agnostic() -> None:
    from app.vikunja_agent_bridge.runtime import DialogRuntime

    assert DialogRuntime._all_relation_ids(
        {"related_tasks": {"related": [{"id": 50}], "duplicateof": [{"id": 51}]}}
    ) == {50, 51}
    for malformed in (
        {},
        {"related_tasks": []},
        {"related_tasks": {1: []}},
        {"related_tasks": {"related": {"id": 50}}},
        {"related_tasks": {"related": ["bad"]}},
        {"related_tasks": {"related": [{"id": True}]}},
        {"related_tasks": {"related": [{"id": 50}, {"id": 50}]}},
    ):
        with pytest.raises(ValueError, match="relations_unavailable"):
            DialogRuntime._all_relation_ids(malformed)


def _activation(
    path: Path,
    state: Path,
    bindings: Path,
    environment: dict[str, str],
    *,
    armed: bool = True,
    killed: bool = False,
) -> None:
    for name in RECEIPT_NAMES:
        receipt = path.parent / name
        if not receipt.exists():
            receipt.write_text(json.dumps({"name": name}) + "\n")
            receipt.chmod(0o600)
    receipts = receipt_bundle_digest(
        path.parent, expected_uid=os.getuid(), expected_gid=os.getgid()
    )
    path.write_text(
        json.dumps(
            {
                "schema": 2,
                "source_sha": "a" * 40,
                "generation": 4,
                "ceremony_id": "ceremony-test-0004",
                "state_digest": control_state_digest(state),
                "binding_digest": binding_digest(bindings),
                "credential_fingerprint": credential_fingerprint(environment),
                "receipt_bundle_sha256": receipts,
                "baseline_instance_key": "test-instance",
                "baseline_generation": 1,
                "armed": armed,
                "kill_switch": killed,
                "max_external_writes_per_generation": 2,
                "max_partner_sends_per_generation": 1,
            }
        )
    )
    path.chmod(0o600)


def test_runtime_gate_blocks_direct_cli_kill_and_rate(tmp_path: Path) -> None:
    activation = tmp_path / "activation.json"
    quarantine = tmp_path / "quarantine"
    state = tmp_path / "state.db"
    bindings = tmp_path / "bindings.json"
    bindings.write_text("[]")
    environment = {
        "GMAIL_ACCOUNT_SHA256": "c" * 64,
        "VIKUNJA_TOKEN": "token",
        "HERMES_API_KEY": "key",
        "GOOGLE_CALENDAR_ID": "calendar",
    }
    from app.vikunja_agent_bridge.service import migrate

    migrate(state)
    with sqlite3.connect(state) as connection:
        connection.execute(
            "INSERT INTO baseline_generation(instance_key,generation,state,cutoff,"
            "inventory_digest,binding_inventory_digest,source_sha,denominator,"
            "task_denominator,raw_input_denominator,watermarks_json,runs_at_seal,"
            "drafts_at_seal,approvals_at_seal,outbox_at_seal,sealed_at) "
            "VALUES ('test-instance',1,'SEALED',0,?,?,?,0,0,0,'{}',0,0,0,0,CURRENT_TIMESTAMP)",
            ("d" * 64, binding_digest(bindings), "a" * 40),
        )
    _activation(activation, state, bindings, environment)
    register_activation(
        state,
        activation,
        bindings,
        expected_source_sha="a" * 40,
        environment=environment,
        activation_owner_uid=os.getuid(),
        activation_owner_gid=os.getgid(),
    )
    with pytest.raises(ValueError, match="activation_generation_not_monotone"):
        register_activation(
            state,
            activation,
            bindings,
            expected_source_sha="a" * 40,
            environment=environment,
            activation_owner_uid=os.getuid(),
            activation_owner_gid=os.getgid(),
        )
    gate = RuntimeGate(
        state,
        activation,
        quarantine,
        "a" * 40,
        bindings_path=bindings,
        environment=environment,
        activation_owner_uid=os.getuid(),
        activation_owner_gid=os.getgid(),
    )
    gate.assert_writable("vikunja")
    gate.assert_writable("gmail_send")
    restarted = RuntimeGate(
        state,
        activation,
        quarantine,
        "a" * 40,
        bindings_path=bindings,
        environment=environment,
        activation_owner_uid=os.getuid(),
        activation_owner_gid=os.getgid(),
    )
    with pytest.raises(ValueError, match="external_write_rate_exceeded"):
        restarted.assert_writable("calendar")
    receipt = tmp_path / "health-receipt.json"
    original_receipt = receipt.read_bytes()
    receipt.write_bytes(b'{"drift":true}\n')
    receipt.chmod(0o600)
    with pytest.raises(ValueError, match="receipt_bundle_drift"):
        restarted.status()
    receipt.write_bytes(original_receipt)
    receipt.chmod(0o600)
    bindings.write_text('[{"tampered":true}]')
    with pytest.raises(ValueError, match="activation_binding_drift"):
        restarted.assert_armed()
    bindings.write_text("[]")
    changed_environment = {**environment, "VIKUNJA_TOKEN": "other-token"}
    with pytest.raises(ValueError, match="activation_binding_drift"):
        RuntimeGate(
            state,
            activation,
            quarantine,
            "a" * 40,
            bindings_path=bindings,
            environment=changed_environment,
            activation_owner_uid=os.getuid(),
            activation_owner_gid=os.getgid(),
        ).assert_armed()
    with sqlite3.connect(state) as connection:
        connection.execute("UPDATE baseline_generation SET denominator=1")
    with pytest.raises(ValueError, match="activation_state_drift"):
        restarted.assert_armed()
    with sqlite3.connect(state) as connection:
        connection.execute("UPDATE baseline_generation SET denominator=0")
    _activation(activation, state, bindings, environment, killed=True)
    with pytest.raises(ValueError, match="kill_switch_active"):
        RuntimeGate(
            state,
            activation,
            quarantine,
            "a" * 40,
            activation_owner_uid=os.getuid(),
            activation_owner_gid=os.getgid(),
        ).assert_writable("vikunja")
    quarantine.write_text("quarantined\n")
    with pytest.raises(ValueError, match="restore_quarantine_active"):
        RuntimeGate(
            state,
            activation,
            quarantine,
            "a" * 40,
            activation_owner_uid=os.getuid(),
            activation_owner_gid=os.getgid(),
        ).assert_writable("vikunja")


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


@pytest.mark.parametrize(
    ("statement", "reason"),
    [
        (
            "INSERT INTO review_ledger(event_key,task_id,source_comment_id,status,"
            "current_reason,attempts) VALUES ('review',1,1,'RECORDED','reason',1)",
            "review_ledger_unresolved",
        ),
        (
            "INSERT INTO comment_admission(instance_key,comment_id,task_id,status) "
            "VALUES ('instance',1,1,'PENDING')",
            "comment_admission_unresolved",
        ),
        (
            "INSERT INTO dialog_run(admission_key,task_id,run_id,delivered) "
            "VALUES ('admission',1,'run',0)",
            "dialog_run_undelivered",
        ),
    ],
)
def test_health_blocks_unmaterialized_review_open_admission_and_stuck_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, statement: str, reason: str
) -> None:
    from app.vikunja_agent_bridge.service import health, migrate

    database = tmp_path / "health.db"
    migrate(database)
    DraftStore(database)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO baseline_generation(instance_key,generation,state,cutoff,"
            "inventory_digest,binding_inventory_digest,source_sha,denominator,"
            "task_denominator,raw_input_denominator,watermarks_json,runs_at_seal,"
            "drafts_at_seal,approvals_at_seal,outbox_at_seal,sealed_at) "
            "VALUES ('instance',1,'SEALED',0,?,?,?,0,0,0,'{}',0,0,0,0,CURRENT_TIMESTAMP)",
            ("a" * 64, "b" * 64, "c" * 40),
        )
        connection.execute(statement)
    monkeypatch.setenv("DIALOG_HUMAN_USER_ID", "1")
    monkeypatch.setenv("DIALOG_BOT_USER_ID", "2")
    monkeypatch.setenv("DIALOG_SOURCE_SHA", "c" * 40)
    monkeypatch.setenv("DIALOG_QUARANTINE_PATH", str(tmp_path / "quarantine"))
    with pytest.raises(ValueError, match=reason):
        health(database, identity={"id": 2, "is_admin": False}, require_activation=False)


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
        draft.draft_id,
        event_key="dialog-draft:x",
        payload_hash="a" * 64,
        comment_id=10,
        presentation_sha256="b" * 64,
    )
    store.claim_challenge(draft.draft_id, payload_hash="a" * 64, comment_id=11)
    assert store.challenge(draft.draft_id, approval_comment_id=11) is not None
    assert store.challenge(draft.draft_id, approval_comment_id=12) is None
    with pytest.raises(ValueError, match="approval_challenge_claim_conflict"):
        store.claim_challenge(draft.draft_id, payload_hash="a" * 64, comment_id=12)
    store.approve_challenge(draft.draft_id, comment_id=11)
    assert store.challenge(draft.draft_id, approval_comment_id=11) is None


@pytest.mark.parametrize("drift", ["deleted", "edited", "duplicate", "imported", "actor"])
def test_materialized_review_is_revalidated_live(tmp_path: Path, drift: str) -> None:
    from app.vikunja_agent_bridge.runtime import DialogRuntime, RuntimeComment
    from app.vikunja_agent_bridge.service import migrate

    database = tmp_path / "state.db"
    migrate(database)
    body = "REVIEW\nEvent-Key: review:key"
    canonical = RuntimeComment(3, 9, 41, 2, body, False, True)
    comments = [canonical]
    if drift == "deleted":
        comments = []
    elif drift == "edited":
        comments = [RuntimeComment(3, 9, 41, 2, body + "!", False, True)]
    elif drift == "duplicate":
        comments.append(RuntimeComment(3, 9, 42, 2, body, False, True))
    elif drift == "imported":
        comments = [RuntimeComment(3, 9, 41, 2, body, True, True)]
    elif drift == "actor":
        comments = [RuntimeComment(3, 9, 41, 1, body, False, True)]
    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO review_ledger(event_key,task_id,source_comment_id,status,"
            "current_reason,vikunja_comment_id,body_sha256,attempts) "
            "VALUES ('review:key',9,1,'MATERIALIZED','reason',41,?,1)",
            (hashlib.sha256(body.encode()).hexdigest(),),
        )
    runtime = object.__new__(DialogRuntime)
    runtime.database = database
    runtime.project_id = 3
    runtime.bot_user_id = 2
    runtime.vikunja = type(
        "ReviewClient", (), {"list_project_comments": lambda _self, _project: comments}
    )()
    with pytest.raises(RuntimeError, match="REVIEW_EVIDENCE_DRIFT"):
        runtime._reconcile_materialized_reviews()
    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT status FROM review_ledger WHERE event_key='review:key'"
        ).fetchone() == ("DRIFT",)
    with pytest.raises(RuntimeError, match="REVIEW_EVIDENCE_DRIFT"):
        runtime._reconcile_materialized_reviews()


def test_materialized_review_exact_live_comment_remains_valid(tmp_path: Path) -> None:
    from app.vikunja_agent_bridge.runtime import DialogRuntime, RuntimeComment
    from app.vikunja_agent_bridge.service import migrate

    database = tmp_path / "state.db"
    migrate(database)
    body = "REVIEW\nEvent-Key: review:key"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO review_ledger(event_key,task_id,source_comment_id,status,"
            "current_reason,vikunja_comment_id,body_sha256,attempts) "
            "VALUES ('review:key',9,1,'MATERIALIZED','reason',41,?,1)",
            (hashlib.sha256(body.encode()).hexdigest(),),
        )
    runtime = object.__new__(DialogRuntime)
    runtime.database = database
    runtime.project_id = 3
    runtime.bot_user_id = 2
    runtime.vikunja = type(
        "ReviewClient",
        (),
        {
            "list_project_comments": lambda _self, _project: [
                RuntimeComment(3, 9, 41, 2, body, False, True)
            ]
        },
    )()
    runtime._reconcile_materialized_reviews()


def test_approval_challenge_rejects_marker_preserving_visible_edit(tmp_path: Path) -> None:
    from app.vikunja_agent_bridge.runtime import DialogRuntime, RuntimeComment

    database = tmp_path / "state.db"
    store = DraftStore(database)
    draft = store.save(task_id=9, source_comment_id=1, actor_id=1, language="de", body="A")
    expected = f"A\n\nFrage\n\ndraft-id:{draft.draft_id}\nEvent-Key: dialog-draft:key"
    store.seal_challenge(
        draft.draft_id,
        event_key="dialog-draft:key",
        payload_hash=draft.payload_hash,
        comment_id=10,
        presentation_sha256=hashlib.sha256(expected.encode()).hexdigest(),
    )
    approval = RuntimeComment(3, 9, 11, 1, "schick raus", False, True)
    edited = RuntimeComment(
        3,
        9,
        10,
        2,
        expected.replace("Frage", "geänderte Frage"),
        False,
        True,
    )
    runtime = object.__new__(DialogRuntime)
    runtime.database = database
    runtime.project_id = 3
    runtime.bot_user_id = 2
    runtime.human_user_id = 1
    runtime.vikunja = type(
        "ApprovalClient",
        (),
        {"list_project_comments": lambda _self, _project: [edited, approval]},
    )()
    assert runtime._approval_challenge_visible(approval) is False
    exact = RuntimeComment(3, 9, 10, 2, expected, False, True)
    runtime.vikunja = type(
        "ExactApprovalClient",
        (),
        {"list_project_comments": lambda _self, _project: [exact, approval]},
    )()
    assert runtime._approval_challenge_visible(approval) is True


@pytest.mark.parametrize("drift", ["delete", "symlink", "hardlink", "mode", "replace"])
def test_receipt_bundle_rejects_filesystem_drift(tmp_path: Path, drift: str) -> None:
    receipt_dir = tmp_path / "receipts"
    receipt_dir.mkdir()
    receipt_dir.chmod(0o700)
    for name in RECEIPT_NAMES:
        path = receipt_dir / name
        path.write_text(name)
        path.chmod(0o600)
    original = receipt_bundle_digest(
        receipt_dir, expected_uid=os.geteuid(), expected_gid=os.getegid()
    )
    target = receipt_dir / "health-receipt.json"
    if drift == "delete":
        target.unlink()
    elif drift == "symlink":
        target.unlink()
        target.symlink_to(receipt_dir / "shadow-a.json")
    elif drift == "hardlink":
        target.unlink()
        os.link(receipt_dir / "shadow-a.json", target)
    elif drift == "mode":
        target.chmod(0o644)
    else:
        replacement = receipt_dir / ".replacement"
        replacement.write_text("replacement")
        replacement.chmod(0o600)
        replacement.replace(target)
    if drift == "replace":
        assert (
            receipt_bundle_digest(receipt_dir, expected_uid=os.geteuid(), expected_gid=os.getegid())
            != original
        )
    else:
        with pytest.raises(ValueError, match="receipt_bundle_invalid"):
            receipt_bundle_digest(receipt_dir, expected_uid=os.geteuid(), expected_gid=os.getegid())
