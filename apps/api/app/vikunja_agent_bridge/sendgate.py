"""Approval gate for a partner send. No network calls."""

from __future__ import annotations

from dataclasses import dataclass

from app.vikunja_agent_bridge.intents import interpret


@dataclass(frozen=True)
class SendRequest:
    actor_id: int
    text: str
    current_draft_hash: str
    approved_hash: str
    muted: bool
    inbound_changed: bool
    thread_id: str
    approval_challenge: bool


@dataclass(frozen=True)
class PreparedSend:
    thread_id: str
    payload_hash: str
    bucket_before_send: int
    bucket_after_sent: int
    event_key: str


def prepare_send(request: SendRequest) -> PreparedSend:
    if request.actor_id != 1:
        raise ValueError("approval_actor_invalid")
    decision = interpret(
        request.text,
        current_draft=True,
        muted=request.muted,
        inbound_changed=request.inbound_changed,
        approval_challenge=request.approval_challenge,
    )
    if decision.intent != "approve_send" or not decision.executable:
        raise ValueError(decision.reason)
    if request.current_draft_hash != request.approved_hash:
        raise ValueError("approval_not_current")
    return PreparedSend(
        request.thread_id,
        request.current_draft_hash,
        18,
        14,
        f"gmail:{request.thread_id}:pending",
    )
