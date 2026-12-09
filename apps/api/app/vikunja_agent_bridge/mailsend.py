"""Partner send ledger and lost-ACK reconciliation. No live network."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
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


@dataclass(frozen=True)
class SendResult:
    message_id: str
    bucket_id: int
    event_key: str


class GmailTransport(Protocol):
    def send(self, *, thread_id: str, recipient: str, body: str, marker: str) -> str: ...

    def find_sent(self, *, thread_id: str, marker: str) -> str | None: ...


class SendLedger:
    def __init__(self, database: Path) -> None:
        self.database = Path(database)
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS send_attempt (
                    payload_hash TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    message_id TEXT
                )
                """
            )

    def status(self, payload_hash: str) -> str | None:
        with sqlite3.connect(self.database) as connection:
            row = connection.execute(
                "SELECT status FROM send_attempt WHERE payload_hash = ?", (payload_hash,)
            ).fetchone()
        return None if row is None else str(row[0])

    def begin(self, approval: Approval) -> None:
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                """
                INSERT INTO send_attempt(payload_hash, thread_id, status)
                VALUES (?, ?, 'attempting')
                ON CONFLICT(payload_hash) DO NOTHING
                """,
                (approval.payload_hash, approval.thread_id),
            )

    def mark_sent(self, payload_hash: str, message_id: str) -> None:
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                "UPDATE send_attempt SET status = 'sent', message_id = ? WHERE payload_hash = ?",
                (message_id, payload_hash),
            )


def send_current(ledger: SendLedger, transport: GmailTransport, approval: Approval) -> SendResult:
    if approval.actor_id != 1:
        raise ValueError("approval_actor_invalid")
    if not approval.thread_id or not approval.recipient:
        raise ValueError("thread_missing")
    marker = f"coop-send:{approval.payload_hash[:16]}"
    existing = transport.find_sent(thread_id=approval.thread_id, marker=marker)
    if existing:
        ledger.begin(approval)
        ledger.mark_sent(approval.payload_hash, existing)
        return SendResult(existing, 14, f"gmail:{approval.thread_id}:{existing}")
    ledger.begin(approval)
    try:
        message_id = transport.send(
            thread_id=approval.thread_id,
            recipient=approval.recipient,
            body=approval.body,
            marker=marker,
        )
    except TimeoutError:
        recovered = transport.find_sent(thread_id=approval.thread_id, marker=marker)
        if recovered is None:
            raise
        message_id = recovered
    readback = transport.find_sent(thread_id=approval.thread_id, marker=marker)
    if readback != message_id:
        raise ValueError("sent_readback_failed")
    ledger.mark_sent(approval.payload_hash, message_id)
    return SendResult(message_id, 14, f"gmail:{approval.thread_id}:{message_id}")
