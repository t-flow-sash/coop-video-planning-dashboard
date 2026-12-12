"""Deterministic draft and intent rules for the dialog worker."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

_APPROVE = re.compile(
    r"\b(?:schick(?:e)?(?:\s+das)?(?:\s+bitte)?(?:\s+so)?\s+raus|"
    r"jetzt\s+senden|send(?:\s+it)?|approve(?:d)?|go\s+ahead)\b",
    re.I,
)
_SEND_NEGATED = re.compile(
    r"\b(?:nicht|kein(?:e|en|er|es)?|noch\s+nicht|erst\s+einmal\s+nicht|"
    r"nein|doch\s+nicht|do\s+not|don't|not\s+yet)\b",
    re.I,
)
_NON_SEND_CONTEXT = re.compile(
    r"\b(?:termin|planung|korrektur|änderung|aenderung|überarbeiten|ueberarbeiten|"
    r"kürzer|kuerzer|budget\s+fragen|revision|revise|rewrite)\b",
    re.I,
)
_DUE = re.compile(r"\b(due date|faellig|fällig|termin)\b", re.I)
_DUE_VALUE = re.compile(r"\b(20\d\d-\d\d-\d\d)\b")
_DRAFT = re.compile(
    r"\b(entwurf|draft|rewrite|formulier|kürzer|kuerzer|überarbeite|ueberarbeite|"
    r"shorter|revise|correction|entfern\w*|remove|budget|freundlich\s+ab|lehnen\s+wir\s+ab|decline|"
    r"follow[- ]?up)\b",
    re.I,
)
_ARCHIVE_ONLY = re.compile(
    r"\b(?:nur\s+archivieren|ohne\s+(?:antwort|mail)|archive\s+(?:this\s+)?without\s+reply)\b",
    re.I,
)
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
    language: str
    body: str
    status: str
    payload_hash: str


def canonical_payload_hash(
    *,
    body: str,
    subject: str,
    recipient: str,
    thread_id: str,
    inbound_id: str,
    language: str,
    in_reply_to: str,
    references: str,
) -> str:
    value = {
        "body": body,
        "in_reply_to": in_reply_to,
        "inbound_id": inbound_id,
        "language": language,
        "recipient": recipient,
        "references": references,
        "subject": subject,
        "thread_id": thread_id,
    }
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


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
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS approval_challenge (
                    draft_id TEXT PRIMARY KEY, event_key TEXT NOT NULL UNIQUE,
                    payload_hash TEXT NOT NULL, presentation_comment_id INTEGER NOT NULL,
                    presentation_sha256 TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(
                        status IN ('OPEN','CLAIMED','APPROVED','SUPERSEDED')
                    ),
                    approval_comment_id INTEGER
                )
                """
            )
            challenge_sql = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='approval_challenge'"
            ).fetchone()
            if challenge_sql is not None and "'CLAIMED'" not in str(challenge_sql[0]):
                legacy_columns = {
                    str(row[1])
                    for row in connection.execute("PRAGMA table_info(approval_challenge)")
                }
                connection.execute(
                    "ALTER TABLE approval_challenge RENAME TO approval_challenge_legacy"
                )
                connection.execute(
                    """
                    CREATE TABLE approval_challenge (
                        draft_id TEXT PRIMARY KEY, event_key TEXT NOT NULL UNIQUE,
                        payload_hash TEXT NOT NULL, presentation_comment_id INTEGER NOT NULL,
                        presentation_sha256 TEXT NOT NULL,
                        status TEXT NOT NULL CHECK(
                            status IN ('OPEN','CLAIMED','APPROVED','SUPERSEDED')
                        ), approval_comment_id INTEGER
                    )
                    """
                )
                approval_column = (
                    "approval_comment_id" if "approval_comment_id" in legacy_columns else "NULL"
                )
                connection.execute(
                    "INSERT INTO approval_challenge("
                    "draft_id,event_key,payload_hash,presentation_comment_id,"
                    "presentation_sha256,status,approval_comment_id) "
                    "SELECT draft_id,event_key,payload_hash,presentation_comment_id,?,status,"
                    f"{approval_column} FROM approval_challenge_legacy",
                    ("0" * 64,),
                )
                connection.execute("DROP TABLE approval_challenge_legacy")
            columns = {
                str(row[1]) for row in connection.execute("PRAGMA table_info(approval_challenge)")
            }
            if "presentation_sha256" not in columns:
                connection.execute(
                    "ALTER TABLE approval_challenge ADD COLUMN presentation_sha256 TEXT"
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
                "SELECT draft_id, task_id, revision, language, body, status, payload_hash "
                "FROM draft WHERE draft_id = ?",
                (draft_id,),
            ).fetchone()
        if row is None:
            raise KeyError(draft_id)
        draft = Draft(**dict(row))
        if hashlib.sha256(draft.body.encode()).hexdigest() != draft.payload_hash:
            raise ValueError("draft_payload_hash_invalid")
        return draft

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
                SELECT draft_id, task_id, revision, language, body, status, payload_hash
                FROM draft WHERE task_id = ? AND status = 'current'
                """,
                (task_id,),
            ).fetchone()
        if row is None:
            return None
        draft = Draft(**dict(row))
        if hashlib.sha256(draft.body.encode()).hexdigest() != draft.payload_hash:
            raise ValueError("draft_payload_hash_invalid")
        return draft

    def seal_challenge(
        self,
        draft_id: str,
        *,
        event_key: str,
        payload_hash: str,
        comment_id: int,
        presentation_sha256: str,
    ) -> None:
        if (
            comment_id <= 0
            or re.fullmatch(r"[0-9a-f]{64}", payload_hash) is None
            or re.fullmatch(r"[0-9a-f]{64}", presentation_sha256) is None
            or presentation_sha256 == "0" * 64
        ):
            raise ValueError("approval_challenge_invalid")
        with self._connect() as connection:
            connection.execute(
                "UPDATE approval_challenge SET status='SUPERSEDED' "
                "WHERE status='OPEN' AND draft_id != ?",
                (draft_id,),
            )
            connection.execute(
                "INSERT OR IGNORE INTO approval_challenge("
                "draft_id,event_key,payload_hash,presentation_comment_id,"
                "presentation_sha256,status) "
                "VALUES (?,?,?,?,?,'OPEN')",
                (draft_id, event_key, payload_hash, comment_id, presentation_sha256),
            )
            row = connection.execute(
                "SELECT event_key,payload_hash,presentation_comment_id,presentation_sha256,status "
                "FROM approval_challenge WHERE draft_id=?",
                (draft_id,),
            ).fetchone()
            if row is None or tuple(row) != (
                event_key,
                payload_hash,
                comment_id,
                presentation_sha256,
                "OPEN",
            ):
                raise ValueError("approval_challenge_conflict")

    def challenge(
        self, draft_id: str, *, approval_comment_id: int | None = None
    ) -> tuple[str, str, int, str] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT event_key,payload_hash,presentation_comment_id,presentation_sha256,"
                "status,approval_comment_id "
                "FROM approval_challenge WHERE draft_id=? AND status IN ('OPEN','CLAIMED')",
                (draft_id,),
            ).fetchone()
        if (
            row is None
            or not isinstance(row[3], str)
            or re.fullmatch(r"[0-9a-f]{64}", row[3]) is None
            or row[3] == "0" * 64
            or (row[4] == "CLAIMED" and row[5] != approval_comment_id)
        ):
            return None
        return str(row[0]), str(row[1]), int(row[2]), str(row[3])

    def claim_challenge(self, draft_id: str, *, payload_hash: str, comment_id: int) -> None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE approval_challenge SET status='CLAIMED',approval_comment_id=? "
                "WHERE draft_id=? AND payload_hash=? AND status='OPEN'",
                (comment_id, draft_id, payload_hash),
            )
            row = connection.execute(
                "SELECT payload_hash,status,approval_comment_id FROM approval_challenge "
                "WHERE draft_id=?",
                (draft_id,),
            ).fetchone()
            if row is None or tuple(row) != (payload_hash, "CLAIMED", comment_id):
                raise ValueError("approval_challenge_claim_conflict")

    def approve_challenge(self, draft_id: str, *, comment_id: int) -> None:
        with self._connect() as connection:
            changed = connection.execute(
                "UPDATE approval_challenge SET status='APPROVED' "
                "WHERE draft_id=? AND status='CLAIMED' AND approval_comment_id=?",
                (draft_id, comment_id),
            ).rowcount
            if changed != 1:
                raise ValueError("approval_challenge_finalize_conflict")


def interpret(
    text: str,
    *,
    current_draft: bool,
    muted: bool,
    inbound_changed: bool,
    video_kind: str = "unknown",
    linked_video_due: str | None = None,
    approval_challenge: bool = True,
) -> IntentDecision:
    # Draft/revision requests and explicit negations outrank bare send tokens.
    if _SEND_NEGATED.search(text):
        return IntentDecision("review", False, "send_negated")
    if _ARCHIVE_ONLY.search(text):
        return IntentDecision("archive_only", True, "archive_without_send")
    if _DRAFT.search(text):
        return IntentDecision("draft", True, "draft_requested")
    if _APPROVE.search(text):
        if _NON_SEND_CONTEXT.search(text):
            return IntentDecision("review", False, "approval_context_ambiguous")
        if muted:
            return IntentDecision("approve_send", False, "muted")
        if inbound_changed:
            return IntentDecision("approve_send", False, "inbound_changed")
        if not current_draft:
            return IntentDecision("approve_send", False, "no_current_draft")
        if not approval_challenge:
            return IntentDecision("approve_send", False, "approval_context_missing")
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
