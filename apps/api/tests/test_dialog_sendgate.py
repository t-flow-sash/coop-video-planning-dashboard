from __future__ import annotations

import pytest

from app.vikunja_agent_bridge.sendgate import SendRequest, prepare_send

pytestmark = pytest.mark.no_db


def test_send_is_prepared_only_for_the_current_human_approval() -> None:
    prepared = prepare_send(
        SendRequest(
            actor_id=1,
            text="passt, schick raus",
            current_draft_hash="a" * 64,
            approved_hash="a" * 64,
            muted=False,
            inbound_changed=False,
            thread_id="thread-1",
            approval_challenge=True,
        )
    )

    assert prepared.bucket_before_send == 18
    assert prepared.bucket_after_sent == 14
    assert prepared.event_key == "gmail:thread-1:pending"


def test_stale_or_muted_approval_is_not_sendable() -> None:
    with pytest.raises(ValueError, match="approval_not_current"):
        prepare_send(
            SendRequest(1, "schick raus", "a" * 64, "b" * 64, False, False, "thread-1", True)
        )
    with pytest.raises(ValueError, match="muted"):
        prepare_send(
            SendRequest(1, "schick raus", "a" * 64, "a" * 64, True, False, "thread-1", True)
        )
