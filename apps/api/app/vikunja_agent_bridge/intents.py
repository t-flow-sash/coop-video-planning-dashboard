"""Deterministic draft and intent rules for the dialog worker."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

_APPROVE = re.compile(
    r"\b(passt|freigegeben|schick raus|senden|send|approve|approved|go ahead)\b", re.I
)
_SEND_NEGATED = re.compile(
    r"\b(?:nicht|noch nicht|erst einmal nicht|do not|don't|not yet)\b.{0,32}"
    r"\b(?:senden|send|schicken|approve)\b",
    re.I,
)
_DUE = re.compile(r"\b(due date|faellig|fällig|termin)\b", re.I)
_DUE_VALUE = re.compile(r"\b(20\d\d-\d\d-\d\d)\b")
_DRAFT = re.compile(r"\b(entwurf|draft|rewrite|formulier)\b", re.I)
_BUCKET = re.compile(r"\b(bucket|status|verschieb)\b", re.I)
_DEDICATED = re.compile(r"\b(dedicated|eigenes video|eigene kachel)\b", re.I)
_INTEGRATION = re.compile(r"\b(integration|einbindung|bestehendes video)\b", re.I)


@dataclass(frozen=True)
class IntentDecision:
    intent: str
    executable: bool
    reason: str
    due_date: str | None = None


@dataclass(frozen=True)
class Draft:
    draft_id: str
    task_id: int
    revision: int
    body: str
    status: str
    payload_hash: str


class DraftStore:
    def __init__(self, database: Path) -> None:
        self.database = Path(database)
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS draft (
                    draft_id TEXT PRIMARY KEY,
                    task_id INTEGER NOT NULL,
                    source_comment_id INTEGER NOT NULL,
                    actor_id INTEGER NOT NULL,
                    revision INTEGER NOT NULL,
                    language TEXT NOT NULL,
                    body TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    superseded_by TEXT
                )
                """
            )

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database)
        connection.row_factory = sqlite3.Row
        return connection

    def save(
        self, *, task_id: int, source_comment_id: int, actor_id: int, language: str, body: str
    ) -> Draft:
        if actor_id != 1:
            raise ValueError("draft_actor_must_be_human")
        digest = hashlib.sha256(body.encode()).hexdigest()
        with self._connect() as connection:
            replay = connection.execute(
                "SELECT draft_id FROM draft WHERE task_id = ? AND source_comment_id = ?",
                (task_id, source_comment_id),
            ).fetchone()
            if replay is not None:
                existing = self.get(str(replay["draft_id"]))
                if existing.body != body or existing.payload_hash != digest:
                    raise ValueError("draft_source_binding_conflict")
                return existing
            current = connection.execute(
                "SELECT draft_id, revision FROM draft WHERE task_id = ? AND status = 'current'",
                (task_id,),
            ).fetchone()
            revision = 1 if current is None else int(current["revision"]) + 1
            draft_id = hashlib.sha256(f"{task_id}:{source_comment_id}".encode()).hexdigest()
            if current is not None:
                connection.execute(
                    "UPDATE draft SET status = 'superseded', superseded_by = ? WHERE draft_id = ?",
                    (draft_id, current["draft_id"]),
                )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS draft_binding (
                    draft_id TEXT PRIMARY KEY,
                    recipient TEXT NOT NULL,
                    thread_id TEXT NOT NULL,
                    inbound_id TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                INSERT INTO draft(
                    draft_id, task_id, source_comment_id, actor_id, revision,
                    language, body, payload_hash, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'current')
                """,
                (draft_id, task_id, source_comment_id, actor_id, revision, language, body, digest),
            )
        return self.get(draft_id)

    def get(self, draft_id: str) -> Draft:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT draft_id, task_id, revision, body, status, payload_hash "
                "FROM draft WHERE draft_id = ?",
                (draft_id,),
            ).fetchone()
        if row is None:
            raise KeyError(draft_id)
        return Draft(**dict(row))

    def bind(self, draft_id: str, *, recipient: str, thread_id: str, inbound_id: str) -> None:
        desired = (recipient, thread_id, inbound_id)
        with self._connect() as connection:
            existing = connection.execute(
                "SELECT recipient, thread_id, inbound_id FROM draft_binding WHERE draft_id = ?",
                (draft_id,),
            ).fetchone()
            if existing is not None:
                if tuple(str(value) for value in existing) != desired:
                    raise ValueError("draft_binding_conflict")
                return
            connection.execute(
                """
                INSERT INTO draft_binding(draft_id, recipient, thread_id, inbound_id)
                VALUES (?, ?, ?, ?)
                """,
                (draft_id, recipient, thread_id, inbound_id),
            )

    def binding(self, draft_id: str) -> tuple[str, str, str] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT recipient, thread_id, inbound_id FROM draft_binding WHERE draft_id = ?",
                (draft_id,),
            ).fetchone()
        return None if row is None else (str(row[0]), str(row[1]), str(row[2]))

    def current(self, task_id: int) -> Draft | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT draft_id, task_id, revision, body, status, payload_hash
                FROM draft WHERE task_id = ? AND status = 'current'
                """,
                (task_id,),
            ).fetchone()
        return None if row is None else Draft(**dict(row))


def interpret(
    text: str,
    *,
    current_draft: bool,
    muted: bool,
    inbound_changed: bool,
    video_kind: str = "unknown",
    linked_video_due: str | None = None,
) -> IntentDecision:
    # Draft/revision requests and explicit negations outrank bare send tokens.
    if _SEND_NEGATED.search(text):
        return IntentDecision("review", False, "send_negated")
    if _DRAFT.search(text):
        return IntentDecision("draft", True, "draft_requested")
    if _APPROVE.search(text):
        if muted:
            return IntentDecision("approve_send", False, "muted")
        if inbound_changed:
            return IntentDecision("approve_send", False, "inbound_changed")
        if not current_draft:
            return IntentDecision("approve_send", False, "no_current_draft")
        return IntentDecision("approve_send", True, "current_draft")
    due = _DUE.search(text)
    if due:
        value = _DUE_VALUE.search(text)
        if video_kind == "integration" and linked_video_due is None:
            return IntentDecision("set_due_date", False, "integration_video_missing", None)
        if value is None:
            return IntentDecision("set_due_date", False, "due_date_missing")
        return IntentDecision("set_due_date", True, "due_date_explicit", value.group(1))
    if _DEDICATED.search(text):
        return IntentDecision("dedicated_video", True, "dedicated")
    if _INTEGRATION.search(text):
        return IntentDecision("integration_link", linked_video_due is not None, "integration")
    if _BUCKET.search(text):
        return IntentDecision("move_bucket", True, "bucket_requested")
    return IntentDecision("review", False, "ambiguous")
