from __future__ import annotations

import pytest

from app.vikunja_agent_bridge.intents import DraftStore, interpret

pytestmark = pytest.mark.no_db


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
