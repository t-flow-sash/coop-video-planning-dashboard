from __future__ import annotations

import sqlite3

import pytest

from app.vikunja_agent_bridge.intents import DraftStore, interpret

pytestmark = pytest.mark.no_db


def test_legacy_approval_challenge_migration_preserves_audit_row_fail_closed(
    tmp_path,
) -> None:
    database = tmp_path / "drafts.db"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE approval_challenge("
            "draft_id TEXT PRIMARY KEY,event_key TEXT NOT NULL UNIQUE,payload_hash TEXT NOT NULL,"
            "presentation_comment_id INTEGER NOT NULL,status TEXT NOT NULL CHECK("
            "status IN ('OPEN','APPROVED','SUPERSEDED')))"
        )
        connection.execute(
            "INSERT INTO approval_challenge VALUES ('draft-1','event-1',?,17,'OPEN')",
            ("a" * 64,),
        )

    store = DraftStore(database)

    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT draft_id,event_key,payload_hash,presentation_comment_id,"
            "presentation_sha256,status FROM approval_challenge"
        ).fetchone() == ("draft-1", "event-1", "a" * 64, 17, "0" * 64, "OPEN")
    assert store.challenge("draft-1") is None


def test_new_human_comment_supersedes_the_current_draft(tmp_path) -> None:
    store = DraftStore(tmp_path / "drafts.db")
    first = store.save(
        task_id=28, source_comment_id=11, actor_id=1, language="de", body="Erster Entwurf"
    )
    second = store.save(
        task_id=28, source_comment_id=12, actor_id=1, language="de", body="Zweiter Entwurf"
    )

    current = store.current(28)

    assert current is not None
    assert current.revision == 2
    assert current.body == "Zweiter Entwurf"
    assert store.get(first.draft_id).status == "superseded"
    assert store.get(second.draft_id).status == "current"
    assert store.current(28).draft_id == second.draft_id


def test_draft_binding_is_immutable(tmp_path) -> None:
    store = DraftStore(tmp_path / "drafts.db")
    draft = store.save(task_id=28, source_comment_id=11, actor_id=1, language="de", body="Entwurf")
    store.bind(draft.draft_id, recipient="a@example.invalid", thread_id="t1", inbound_id="m1")

    with pytest.raises(ValueError, match="draft_binding_conflict"):
        store.bind(draft.draft_id, recipient="b@example.invalid", thread_id="t2", inbound_id="m2")

    assert store.binding(draft.draft_id) == ("a@example.invalid", "t1", "m1")


def test_approval_binds_only_the_current_draft() -> None:
    decision = interpret(
        "passt, schick raus", current_draft=True, muted=False, inbound_changed=False
    )

    assert decision.intent == "approve_send"
    assert decision.executable is True

    stale = interpret("passt", current_draft=False, muted=False, inbound_changed=False)
    muted = interpret("passt", current_draft=True, muted=True, inbound_changed=False)
    drifted = interpret("passt", current_draft=True, muted=False, inbound_changed=True)

    assert stale.executable is False
    assert muted.executable is False
    assert drifted.executable is False


def test_integration_without_linked_video_blocks_partner_draft() -> None:
    decision = interpret(
        "Due Date auf 2026-12-20 setzen",
        current_draft=False,
        muted=False,
        inbound_changed=False,
        video_kind="integration",
        linked_video_due=None,
    )

    assert decision.intent == "set_due_date"
    assert decision.executable is False
    assert decision.reason == "integration_video_missing"


@pytest.mark.parametrize(
    "text",
    [
        "Bitte nicht senden.",
        "Send mir bitte erst einen Entwurf.",
        "Noch nicht schicken, ich korrigiere den Text.",
        "Do not send this yet.",
    ],
)
def test_negated_or_draft_only_send_language_never_approves(text: str) -> None:
    decision = interpret(text, current_draft=True, muted=False, inbound_changed=False)

    assert decision.intent != "approve_send" or decision.executable is False
