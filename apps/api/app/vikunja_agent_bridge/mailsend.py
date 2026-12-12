"""Durable, fail-closed partner-send ledger and transport orchestration."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class Approval:
    actor_id: int
    task_id: int
    payload_hash: str
    thread_id: str
    recipient: str
    body: str
    language: str
    approval_id: str = "legacy-approval"
    draft_id: str = "legacy-draft"
    inbound_id: str = "legacy-inbound"
    subject: str = ""
    in_reply_to: str = ""
    references: str = ""
    approval_text: str = ""


@dataclass(frozen=True)
class SendResult:
    message_id: str
    bucket_id: int
    event_key: str


@dataclass(frozen=True)
class SendIntent:
    action_key: str
    status: str
    approval: Approval
    message_id: str | None


class GmailTransport(Protocol):
    def send(self, *, thread_id: str, recipient: str, body: str, marker: str) -> str: ...

    def find_sent(self, *, thread_id: str, marker: str) -> str | None: ...


def _canonical(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def action_key_for(approval: Approval) -> str:
    return hashlib.sha256(_canonical(asdict(approval)).encode()).hexdigest()


class SendLedger:
    """One action row per fully bound approval snapshot.

    SEND_UNCERTAIN is committed atomically before provider dispatch. A restart can
    therefore reconcile an attempt, but can never repeat it.
    """

    def __init__(self, database: str | Path) -> None:
        self.database = Path(database)
        with sqlite3.connect(self.database) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS send_intent_v2 (
                    action_key TEXT PRIMARY KEY,
                    task_id INTEGER NOT NULL,
                    approval_id TEXT NOT NULL,
                    draft_id TEXT NOT NULL,
                    actor_id INTEGER NOT NULL,
                    payload_hash TEXT NOT NULL,
                    thread_id TEXT NOT NULL,
                    recipient TEXT NOT NULL,
                    inbound_id TEXT NOT NULL,
                    approval_json TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('RECORDED','SEND_UNCERTAIN','SENT')),
                    message_id TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(task_id, approval_id, draft_id)
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS send_intent_v2_payload ON send_intent_v2(payload_hash)"
            )

    def record_intent(self, approval: Approval) -> str:
        if approval.actor_id != 1:
            raise ValueError("approval_actor_invalid")
        if not approval.thread_id or not approval.recipient:
            raise ValueError("thread_missing")
        if len(approval.payload_hash) != 64:
            raise ValueError("payload_hash_invalid")
        key = action_key_for(approval)
        encoded = _canonical(asdict(approval))
        with sqlite3.connect(self.database, isolation_level="IMMEDIATE") as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT action_key, approval_json FROM send_intent_v2 "
                "WHERE task_id = ? AND approval_id = ? AND draft_id = ?",
                (approval.task_id, approval.approval_id, approval.draft_id),
            ).fetchone()
            if existing is not None and existing != (key, encoded):
                raise ValueError("approval_binding_conflict")
            connection.execute(
                """
                INSERT OR IGNORE INTO send_intent_v2(
                    action_key, task_id, approval_id, draft_id, actor_id, payload_hash,
                    thread_id, recipient, inbound_id, approval_json, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'RECORDED')
                """,
                (
                    key,
                    approval.task_id,
                    approval.approval_id,
                    approval.draft_id,
                    approval.actor_id,
                    approval.payload_hash,
                    approval.thread_id,
                    approval.recipient,
                    approval.inbound_id,
                    encoded,
                ),
            )
        return key

    def intent(self, action_key: str) -> SendIntent:
        with sqlite3.connect(self.database) as connection:
            row = connection.execute(
                "SELECT status, approval_json, message_id FROM send_intent_v2 WHERE action_key = ?",
                (action_key,),
            ).fetchone()
        if row is None:
            raise KeyError(action_key)
        return SendIntent(action_key, str(row[0]), Approval(**json.loads(row[1])), row[2])

    def begin_dispatch(self, action_key: str) -> bool:
        with sqlite3.connect(self.database, isolation_level="IMMEDIATE") as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                "UPDATE send_intent_v2 SET status = 'SEND_UNCERTAIN', "
                "updated_at = CURRENT_TIMESTAMP "
                "WHERE action_key = ? AND status = 'RECORDED'",
                (action_key,),
            )
        return cursor.rowcount == 1

    def mark_sent(self, action_key: str, message_id: str) -> None:
        if not message_id:
            raise ValueError("message_id_missing")
        with sqlite3.connect(self.database, isolation_level="IMMEDIATE") as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                "UPDATE send_intent_v2 SET status = 'SENT', message_id = ?, "
                "updated_at = CURRENT_TIMESTAMP WHERE action_key = ? "
                "AND status IN ('RECORDED','SEND_UNCERTAIN','SENT')",
                (message_id, action_key),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("send_intent_not_claimed")

    def status(self, payload_hash: str) -> str | None:
        with sqlite3.connect(self.database) as connection:
            row = connection.execute(
                "SELECT status FROM send_intent_v2 WHERE payload_hash = ? "
                "ORDER BY created_at DESC LIMIT 1",
                (payload_hash,),
            ).fetchone()
        if row is None:
            return None
        return {"SENT": "sent", "SEND_UNCERTAIN": "pending", "RECORDED": "pending"}[str(row[0])]


def send_current(ledger: SendLedger, transport: GmailTransport, approval: Approval) -> SendResult:
    key = ledger.record_intent(approval)
    marker = key
    current = ledger.intent(key)
    evidence = transport.find_sent(thread_id=approval.thread_id, marker=marker)
    if evidence:
        if current.status == "RECORDED":
            ledger.begin_dispatch(key)
        ledger.mark_sent(key, evidence)
        return SendResult(evidence, 14, f"gmail:{approval.thread_id}:{evidence}")
    if current.status != "RECORDED" or not ledger.begin_dispatch(key):
        raise RuntimeError("SEND_UNCERTAIN")
    try:
        transport.send(
            thread_id=approval.thread_id,
            recipient=approval.recipient,
            body=approval.body,
            marker=marker,
        )
    except (TimeoutError, OSError):
        evidence = transport.find_sent(thread_id=approval.thread_id, marker=marker)
        if evidence is None:
            raise RuntimeError("SEND_UNCERTAIN") from None
    readback = transport.find_sent(thread_id=approval.thread_id, marker=marker)
    if readback is None:
        raise RuntimeError("SEND_UNCERTAIN")
    ledger.mark_sent(key, readback)
    return SendResult(readback, 14, f"gmail:{approval.thread_id}:{readback}")
