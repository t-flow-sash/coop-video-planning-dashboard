"""Wire current-draft approval to Gmail send and Vikunja finalization.

Bucket 18 is recorded before provider I/O. Bucket 14 and the single Bot2
``[OUT]`` comment happen only after SENT read-back.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol
from zoneinfo import ZoneInfo

from app.vikunja_agent_bridge.gmail_transport import GmailSendError
from app.vikunja_agent_bridge.intents import interpret
from app.vikunja_agent_bridge.mailsend import Approval, SendLedger

BERLIN = ZoneInfo("Europe/Berlin")


class SendUncertain(RuntimeError):
    pass


class GmailSender(Protocol):
    def reconcile(self, **kwargs: str) -> object | None: ...

    def send_reply(self, **kwargs: object) -> str: ...


class VikunjaWriter(Protocol):
    def task_bucket(self, task_id: int) -> int: ...

    def move_bucket(self, task_id: int, bucket_id: int) -> None: ...

    def comments_containing(self, task_id: int, event_key: str) -> list[str]: ...

    def post_comment(self, task_id: int, body: str, *, event_key: str) -> int: ...


@dataclass(frozen=True)
class PartnerSend:
    actor_id: int
    task_id: int
    text: str
    draft_id: str
    approval_id: str
    payload_hash: str
    approved_hash: str
    thread_id: str
    recipient: str
    subject: str
    body: str
    in_reply_to: str
    references: str
    language: str
    inbound_id: str
    muted: bool
    inbound_changed: bool


@dataclass(frozen=True)
class FinalizeResult:
    message_id: str
    bucket_id: int
    event_key: str


def _message_id(proof: object | None) -> str | None:
    if proof is None:
        return None
    value = getattr(proof, "message_id", None)
    verified = getattr(proof, "verified", True)
    if isinstance(value, str) and value and verified is not False:
        return value
    return None


def _out_comment(event_key: str, message_id: str, thread_id: str) -> str:
    stamp = datetime.now(BERLIN).strftime("%Y-%m-%d %H:%M %Z")
    return (
        f"[OUT] {stamp}\n"
        f"Quelle: Gmail · Message-ID: {message_id} · Thread-ID: {thread_id}\n"
        f"Event-Key: {event_key}\n"
        "Zusammenfassung: Freigegebener Entwurf gesendet.\n"
        "Offene Punkte: Antwort des Partners.\n"
        "Nächste Aktion: Warten."
    )


def finalize_partner_send(
    send: PartnerSend,
    gmail: GmailSender,
    vikunja: VikunjaWriter,
    database: Path,
    pre_dispatch: Callable[[], PartnerSend],
    claim_dispatch: Callable[[str], bool],
) -> FinalizeResult:
    account_fingerprint = os.environ.get("GMAIL_ACCOUNT_SHA256", "")
    if re.fullmatch(r"[0-9a-f]{64}", account_fingerprint) is None:
        raise ValueError("gmail_account_fingerprint_invalid")
    source_id = os.environ.get("GMAIL_SOURCE_ID", "")
    if re.fullmatch(r"[A-Za-z0-9_.:-]{1,120}", source_id) is None:
        raise ValueError("gmail_source_id_invalid")
    if send.actor_id != 1:
        raise ValueError("approval_actor_invalid")
    decision = interpret(
        send.text,
        current_draft=True,
        muted=send.muted,
        inbound_changed=send.inbound_changed,
        approval_challenge=True,
    )
    if decision.intent != "approve_send" or not decision.executable:
        raise ValueError(decision.reason)
    if send.payload_hash != send.approved_hash or not send.thread_id or not send.recipient:
        raise ValueError("approval_not_current")
    approval = Approval(
        send.actor_id,
        send.task_id,
        send.payload_hash,
        send.thread_id,
        send.recipient,
        send.body,
        send.language,
        approval_id=send.approval_id,
        draft_id=send.draft_id,
        inbound_id=send.inbound_id,
        subject=send.subject,
        in_reply_to=send.in_reply_to,
        references=send.references,
        approval_text=send.text,
    )
    ledger = SendLedger(database)
    action_key = ledger.record_intent(approval)
    bound = {
        "thread_id": send.thread_id,
        "recipient": send.recipient,
        "subject": send.subject,
        "body": send.body,
        "draft_id": send.draft_id,
        "approval_id": send.approval_id,
        "in_reply_to": send.in_reply_to,
        "references": send.references,
        "inbound_id": send.inbound_id,
    }
    message_id = _message_id(gmail.reconcile(**bound))
    intent = ledger.intent(action_key)
    if message_id is None and intent.status == "SENT":
        message_id = intent.message_id
    if message_id is None and intent.status == "SEND_UNCERTAIN":
        raise SendUncertain("SEND_UNCERTAIN")
    if message_id is None:
        # Reconciliation is always first. The visible pending bucket is then
        # materialized before the final bot/profile/control-plane snapshot.
        if vikunja.task_bucket(send.task_id) != 18:
            vikunja.move_bucket(send.task_id, 18)
        # Last source-of-truth read: no destination read or side effect may be
        # inserted between this equality check, the durable CAS and dispatch.
        if pre_dispatch() != send:
            raise ValueError("pre_dispatch_snapshot_changed")
        if not claim_dispatch(action_key):
            raise SendUncertain("SEND_UNCERTAIN")
        try:
            gmail.send_reply(**bound, pre_reconciled=True)
        except (TimeoutError, OSError, GmailSendError) as error:
            message_id = _message_id(gmail.reconcile(**bound))
            if message_id is None:
                raise SendUncertain("SEND_UNCERTAIN") from error
        else:
            message_id = _message_id(gmail.reconcile(**bound))
    if message_id is None:
        raise SendUncertain("SEND_UNCERTAIN")
    ledger.mark_sent(action_key, message_id)
    event_key = f"gmail:{source_id}:{message_id}"
    existing = vikunja.comments_containing(send.task_id, event_key)
    if len(existing) > 1:
        raise SendUncertain("REVIEW")
    if not existing:
        body = _out_comment(event_key, message_id, send.thread_id)
        try:
            vikunja.post_comment(send.task_id, body, event_key=event_key)
        except (TimeoutError, OSError):
            found = vikunja.comments_containing(send.task_id, event_key)
            if len(found) != 1:
                raise SendUncertain("SEND_UNCERTAIN") from None
    if vikunja.task_bucket(send.task_id) != 14:
        vikunja.move_bucket(send.task_id, 14)
    return FinalizeResult(message_id, 14, event_key)
