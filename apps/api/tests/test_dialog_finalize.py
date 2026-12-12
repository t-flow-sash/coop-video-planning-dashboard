from __future__ import annotations

import pytest

from app.vikunja_agent_bridge.finalizer import PartnerSend, finalize_partner_send
from app.vikunja_agent_bridge.mailsend import SendLedger

pytestmark = pytest.mark.no_db


@pytest.fixture(autouse=True)
def account_fingerprint(monkeypatch) -> None:
    monkeypatch.setenv("GMAIL_ACCOUNT_SHA256", "f" * 64)
    monkeypatch.setenv("GMAIL_SOURCE_ID", "test-account")


class FakeGmail:
    def __init__(self, *, evidence: str | None = None, timeout: bool = False) -> None:
        self.evidence = evidence
        self.timeout = timeout
        self.sends = 0

    def reconcile(self, **kwargs: str) -> object | None:
        if self.evidence:
            return type("Proof", (), {"message_id": self.evidence, "verified": True})()
        return None

    def send_reply(self, **kwargs: str) -> str:
        self.sends += 1
        if self.timeout:
            raise TimeoutError("lost")
        self.evidence = "msg-1"
        return "msg-1"


class FakeVikunja:
    def __init__(self, *, comment_lost: bool = False, bucket: int = 13) -> None:
        self.bucket = bucket
        self.comments: list[str] = []
        self.moves: list[int] = []
        self.comment_lost = comment_lost
        self.comment_attempts = 0

    def task_bucket(self, task_id: int) -> int:
        return self.bucket

    def move_bucket(self, task_id: int, bucket_id: int) -> None:
        self.moves.append(bucket_id)
        self.bucket = bucket_id

    def comments_containing(self, task_id: int, event_key: str) -> list[str]:
        return [item for item in self.comments if event_key in item]

    def post_comment(self, task_id: int, body: str, *, event_key: str) -> int:
        self.comment_attempts += 1
        if self.comment_lost and self.comment_attempts == 1:
            self.comments.append(body)
            raise TimeoutError("ack_lost")
        self.comments.append(body)
        return len(self.comments)


def _send(**overrides: object) -> PartnerSend:
    values: dict[str, object] = {
        "actor_id": 1,
        "task_id": 28,
        "text": "schick raus",
        "draft_id": "draft-1",
        "approval_id": "approval-1",
        "payload_hash": "a" * 64,
        "approved_hash": "a" * 64,
        "thread_id": "thread-1",
        "recipient": "partner@example.test",
        "subject": "Re: Kooperation",
        "body": "Hallo",
        "in_reply_to": "<in-1@mail>",
        "references": "<in-1@mail>",
        "language": "de",
        "inbound_id": "gmail-message-1",
        "muted": False,
        "inbound_changed": False,
    }
    values.update(overrides)
    return PartnerSend(**values)  # type: ignore[arg-type]


def _finalize(send: PartnerSend, gmail: FakeGmail, vikunja: FakeVikunja, database):
    return finalize_partner_send(
        send,
        gmail,
        vikunja,
        database,
        lambda: send,
        SendLedger(database).begin_dispatch,
    )


def test_bucket_14_only_after_sent_evidence(tmp_path) -> None:
    gmail = FakeGmail()
    vikunja = FakeVikunja()

    result = _finalize(_send(), gmail, vikunja, tmp_path / "send.db")

    assert result.bucket_id == 14
    assert vikunja.moves == [18, 14]
    assert gmail.sends == 1
    assert result.event_key in vikunja.comments[0]
    assert vikunja.comments[0].startswith("[OUT]")


def test_duplicate_approval_does_not_resend(tmp_path) -> None:
    gmail = FakeGmail(evidence="msg-9")
    vikunja = FakeVikunja(bucket=18)

    result = _finalize(_send(), gmail, vikunja, tmp_path / "send.db")

    assert gmail.sends == 0
    assert result.message_id == "msg-9"
    assert vikunja.moves == [14]


def test_timeout_without_evidence_stays_uncertain(tmp_path) -> None:
    gmail = FakeGmail(timeout=True)
    vikunja = FakeVikunja()

    with pytest.raises(RuntimeError, match="SEND_UNCERTAIN"):
        _finalize(_send(), gmail, vikunja, tmp_path / "send.db")

    assert gmail.sends == 1
    assert 14 not in vikunja.moves
    assert vikunja.comments == []

    # A restart or repeated approval only reconciles the possible send.
    with pytest.raises(RuntimeError, match="SEND_UNCERTAIN"):
        _finalize(_send(), gmail, vikunja, tmp_path / "send.db")
    assert gmail.sends == 1


def test_out_comment_lost_ack_is_not_duplicated(tmp_path) -> None:
    gmail = FakeGmail()
    vikunja = FakeVikunja(comment_lost=True)

    result = _finalize(_send(), gmail, vikunja, tmp_path / "send.db")

    assert result.event_key
    assert sum(item.startswith("[OUT]") for item in vikunja.comments) == 1


def test_full_account_fingerprint_is_required_in_event_key(tmp_path, monkeypatch) -> None:
    gmail = FakeGmail()
    vikunja = FakeVikunja()
    monkeypatch.setenv("GMAIL_ACCOUNT_SHA256", "short")

    with pytest.raises(ValueError, match="gmail_account_fingerprint_invalid"):
        _finalize(_send(), gmail, vikunja, tmp_path / "send.db")

    assert gmail.sends == 0
    assert vikunja.moves == []


def test_changed_final_source_snapshot_blocks_provider_write(tmp_path) -> None:
    gmail = FakeGmail()
    vikunja = FakeVikunja()
    send = _send()

    with pytest.raises(ValueError, match="pre_dispatch_snapshot_changed"):
        finalize_partner_send(
            send,
            gmail,
            vikunja,
            tmp_path / "send.db",
            lambda: _send(muted=True),
            lambda _action_key: True,
        )

    assert gmail.sends == 0
    assert 14 not in vikunja.moves
