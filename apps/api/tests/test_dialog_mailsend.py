from __future__ import annotations

import pytest

from app.vikunja_agent_bridge.mailsend import Approval, SendLedger, send_current

pytestmark = pytest.mark.no_db


class FakeTransport:
    def __init__(self, *, fail_after_accept: bool = False, already_sent: str | None = None) -> None:
        self.sent: list[dict[str, str]] = []
        self.fail_after_accept = fail_after_accept
        self.already_sent = already_sent

    def send(self, *, thread_id: str, recipient: str, body: str, marker: str) -> str:
        self.sent.append(
            {"thread_id": thread_id, "recipient": recipient, "body": body, "marker": marker}
        )
        if self.fail_after_accept:
            raise TimeoutError("accepted_but_unread")
        return "msg-1"

    def find_sent(self, *, thread_id: str, marker: str) -> str | None:
        if self.already_sent:
            return self.already_sent
        for item in self.sent:
            if item["thread_id"] == thread_id and item["marker"] == marker:
                return "msg-1"
        return None


def test_successful_send_records_sent_readback(tmp_path) -> None:
    ledger = SendLedger(tmp_path / "send.db")
    transport = FakeTransport()
    approval = Approval(1, 28, "a" * 64, "thread-1", "partner@example.test", "Hallo", "de")

    result = send_current(ledger, transport, approval)

    assert result.message_id == "msg-1"
    assert result.bucket_id == 14
    assert ledger.status(approval.payload_hash) == "sent"
    assert transport.sent[0]["thread_id"] == "thread-1"


def test_timeout_after_accept_reconciles_without_a_second_send(tmp_path) -> None:
    ledger = SendLedger(tmp_path / "send.db")
    transport = FakeTransport(fail_after_accept=True, already_sent="msg-9")
    approval = Approval(1, 28, "b" * 64, "thread-1", "partner@example.test", "Hallo", "de")

    result = send_current(ledger, transport, approval)

    assert result.message_id == "msg-9"
    assert transport.sent == []
    assert ledger.status(approval.payload_hash) == "sent"


def test_wrong_thread_is_refused_before_transport(tmp_path) -> None:
    ledger = SendLedger(tmp_path / "send.db")
    transport = FakeTransport()
    approval = Approval(1, 28, "c" * 64, "", "partner@example.test", "Hallo", "de")

    with pytest.raises(ValueError, match="thread_missing"):
        send_current(ledger, transport, approval)

    assert transport.sent == []


def test_dispatch_claim_is_atomic_and_uncertain_is_reconciliation_only(tmp_path) -> None:
    ledger = SendLedger(tmp_path / "send.db")
    approval = Approval(
        1,
        28,
        "d" * 64,
        "thread-1",
        "partner@example.test",
        "Hallo",
        "de",
        approval_id="approval-7",
        draft_id="draft-3",
        inbound_id="in-9",
    )
    action_key = ledger.record_intent(approval)

    assert ledger.begin_dispatch(action_key) is True
    assert ledger.begin_dispatch(action_key) is False
    assert ledger.intent(action_key).status == "SEND_UNCERTAIN"


def test_full_send_binding_changes_action_key(tmp_path) -> None:
    ledger = SendLedger(tmp_path / "send.db")
    base = Approval(
        1,
        28,
        "e" * 64,
        "thread-1",
        "partner@example.test",
        "Hallo",
        "de",
        approval_id="approval-7",
        draft_id="draft-3",
        inbound_id="in-9",
    )
    changed = Approval(**{**base.__dict__, "inbound_id": "in-10"})

    assert ledger.record_intent(base)
    with pytest.raises(ValueError, match="approval_binding_conflict"):
        ledger.record_intent(changed)
