"""Persistent Vikunja to Hermes dialog runtime.

SQLite is the product ledger for this host path. Existing comments are marked
seen during baseline and never become runs.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from app.vikunja_agent_bridge.actions import DueAction, TaskClient
from app.vikunja_agent_bridge.actions import apply_due as execute_due_action
from app.vikunja_agent_bridge.finalizer import PartnerSend, finalize_partner_send
from app.vikunja_agent_bridge.intents import DraftStore, interpret


@dataclass(frozen=True)
class RuntimeComment:
    project_id: int
    task_id: int
    comment_id: int
    actor_id: int
    text: str
    imported: bool


class DialogRuntime:
    def __init__(
        self,
        database: Path,
        vikunja: object,
        hermes: object,
        *,
        project_id: int,
        human_user_id: int = 1,
        bot_user_id: int = 2,
        instance_key: str = "local",
        gmail: object | None = None,
        tasks: object | None = None,
    ) -> None:
        self.database = Path(database)
        self.vikunja: Any = vikunja
        self.hermes: Any = hermes
        self.gmail: Any = gmail
        self.tasks: Any = tasks
        self.project_id = project_id
        self.human_user_id = human_user_id
        self.bot_user_id = bot_user_id
        self.instance_key = instance_key
        self._prepare()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database)
        connection.row_factory = sqlite3.Row
        return connection

    def _prepare(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS seen_comment (
                    comment_id INTEGER PRIMARY KEY,
                    task_id INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS task_session (
                    task_id INTEGER PRIMARY KEY,
                    session_id TEXT NOT NULL UNIQUE
                );
                CREATE TABLE IF NOT EXISTS dialog_run (
                    admission_key TEXT PRIMARY KEY,
                    task_id INTEGER NOT NULL,
                    run_id TEXT NOT NULL,
                    delivered INTEGER NOT NULL DEFAULT 0
                );
                """
            )
            self._repair_drafts(connection)

    def _repair_drafts(self, connection: sqlite3.Connection) -> None:
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        if "draft" not in tables:
            return
        rows = connection.execute(
            "SELECT task_id, draft_id, revision FROM draft "
            "WHERE status = 'current' ORDER BY revision"
        ).fetchall()
        by_task: dict[int, list[sqlite3.Row]] = {}
        for row in rows:
            by_task.setdefault(int(row["task_id"]), []).append(row)
        for grouped in by_task.values():
            for stale in grouped[:-1]:
                connection.execute(
                    "UPDATE draft SET status = 'superseded', superseded_by = ? WHERE draft_id = ?",
                    (grouped[-1]["draft_id"], stale["draft_id"]),
                )
        connection.execute("DROP INDEX IF EXISTS draft_one_current")
        connection.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS draft_one_current
            ON draft(task_id) WHERE status = 'current'
            """
        )

    def baseline(self) -> None:
        comments = self.vikunja.list_project_comments(self.project_id)
        with self._connect() as connection:
            connection.executemany(
                "INSERT OR IGNORE INTO seen_comment(comment_id, task_id) VALUES (?, ?)",
                [(comment.comment_id, comment.task_id) for comment in comments],
            )

    def shadow(self) -> dict[str, int]:
        features = self.hermes.capabilities().get("features")
        if not isinstance(features, dict) or features.get("run_submission") is not True:
            raise ValueError("capabilities_incomplete")
        comments = self.vikunja.list_project_comments(self.project_id)
        inbound_tasks = {comment.task_id for comment in comments if comment.imported}
        parsed = 0
        if self.gmail is not None and hasattr(self.gmail, "reply_context"):
            for task_id in inbound_tasks:
                message_id = self.vikunja.latest_inbound(task_id)
                if message_id:
                    self.gmail.reply_context(message_id)
                    parsed += 1
        return {"comments": len(comments), "inbounds": parsed, "submitted": 0}

    def _session(self, connection: sqlite3.Connection, task_id: int) -> str:
        row = connection.execute(
            "SELECT session_id FROM task_session WHERE task_id = ?", (task_id,)
        ).fetchone()
        if row is not None:
            return str(row["session_id"])
        session_id = uuid.uuid4().hex
        connection.execute(
            "INSERT INTO task_session(task_id, session_id) VALUES (?, ?)",
            (task_id, session_id),
        )
        return session_id

    def poll(self) -> None:
        features = self.hermes.capabilities().get("features")
        if (
            not isinstance(features, dict)
            or features.get("run_submission") is not True
            or features.get("run_status") is not True
            or features.get("run_unknown_resolution") is not True
        ):
            raise ValueError("capabilities_incomplete")
        comments = sorted(
            self.vikunja.list_project_comments(self.project_id),
            key=lambda item: (item.task_id, item.comment_id),
        )
        pending: list[RuntimeComment] = []
        with self._connect() as connection:
            for comment in comments:
                seen = connection.execute(
                    "SELECT 1 FROM seen_comment WHERE comment_id = ?",
                    (comment.comment_id,),
                ).fetchone()
                if seen is not None:
                    continue
                connection.execute(
                    "INSERT INTO seen_comment(comment_id, task_id) VALUES (?, ?)",
                    (comment.comment_id, comment.task_id),
                )
                if (
                    comment.imported
                    or comment.actor_id != self.human_user_id
                    or "dialog-delivery:" in comment.text
                    or "dialog-response:" in comment.text
                    or "draft-id:" in comment.text
                ):
                    continue
                if self._muted(comment.task_id):
                    continue
                pending.append(comment)
                continue
        for comment in pending:
            handled = self._handle_intent(comment)
            if handled:
                continue
            with self._connect() as connection:
                admission = hashlib.sha256(
                    f"{self.instance_key}:{comment.comment_id}:{comment.text}".encode()
                ).hexdigest()
                existing = connection.execute(
                    "SELECT 1 FROM dialog_run WHERE admission_key = ?", (admission,)
                ).fetchone()
                if existing is not None:
                    continue
                run_id = self.hermes.submit(
                    session_id=self._session(connection, comment.task_id),
                    admission_key=admission,
                    text=comment.text,
                )
                connection.execute(
                    "INSERT INTO dialog_run(admission_key, task_id, run_id) VALUES (?, ?, ?)",
                    (admission, comment.task_id, run_id),
                )

    def deliver(self) -> None:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT admission_key, task_id, run_id FROM dialog_run WHERE delivered = 0"
            ).fetchall()
            for row in rows:
                status = self.hermes.status_of(str(row["run_id"]))
                if status.get("status") == "unknown" and hasattr(self.hermes, "resolve_unknown"):
                    admission = status.get("admission_id")
                    generation = status.get("execution_generation")
                    if isinstance(admission, str) and isinstance(generation, int):
                        self.hermes.resolve_unknown(
                            str(row["run_id"]), admission_id=admission, generation=generation
                        )
                        status = self.hermes.status_of(str(row["run_id"]))
                if status.get("status") != "completed" or not isinstance(status.get("output"), str):
                    continue
                if self._muted(int(row["task_id"])):
                    connection.execute(
                        "UPDATE dialog_run SET delivered = 1 WHERE admission_key = ?",
                        (row["admission_key"],),
                    )
                    continue
                marker = f"dialog-response:{row['admission_key'][:16]}"
                already = any(
                    marker in comment.text and comment.task_id == row["task_id"]
                    for comment in self.vikunja.list_project_comments(self.project_id)
                )
                if not already:
                    self.vikunja.write_comment(
                        int(row["task_id"]), f"{status['output']}\n\n{marker}"
                    )
                connection.execute(
                    "UPDATE dialog_run SET delivered = 1 WHERE admission_key = ?",
                    (row["admission_key"],),
                )

    def _muted(self, task_id: int) -> bool:
        checker = getattr(self.vikunja, "is_muted", None)
        return bool(checker(task_id)) if callable(checker) else False

    def _handle_intent(self, comment: RuntimeComment) -> bool:
        decision = interpret(
            comment.text,
            current_draft=DraftStore(self.database).current(comment.task_id) is not None,
            muted=self._muted(comment.task_id),
            inbound_changed=False,
        )
        if decision.intent == "draft" and decision.executable:
            if self.gmail is None or not hasattr(self.gmail, "reply_context"):
                return True
            inbound_id = self.vikunja.latest_inbound(comment.task_id)
            if not inbound_id:
                return True
            context = self.gmail.reply_context(inbound_id)
            draft = DraftStore(self.database).save(
                task_id=comment.task_id,
                source_comment_id=comment.comment_id,
                actor_id=comment.actor_id,
                language="de",
                body=f"Entwurf fuer Aufgabe {comment.task_id}.",
            )
            self.vikunja.write_comment(
                comment.task_id, f"{draft.body}\n\ndraft-id:{draft.draft_id}"
            )
            DraftStore(self.database).bind(
                draft.draft_id,
                recipient=context.recipient,
                thread_id=context.thread_id,
                inbound_id=inbound_id,
            )
            if hasattr(self.vikunja, "move_bucket"):
                self.vikunja.move_bucket(comment.task_id, 13)
            return True
        if decision.intent == "set_due_date" and decision.executable and self.tasks is not None:
            lowered = comment.text.lower()
            if "paket" in lowered and "master" in lowered:
                kind = "package_master"
            elif "eigenes video" in lowered or "dedicated" in lowered:
                kind = "dedicated"
            else:
                kind = "integration"
            title_match = re.search(r"(?:fuer|für|for)\s+(.+)$", comment.text, re.I)
            title = title_match.group(1).strip() if title_match else ""
            if not title:
                task = self.tasks.read(comment.task_id)
                title = str(task.get("title", "")).strip()
            if not title:
                return True
            try:
                execute_due_action(
                    cast(TaskClient, self.tasks),
                    DueAction(
                        comment.task_id,
                        decision.due_date or "",
                        kind,
                        title,
                        "de",
                    ),
                )
            except ValueError:
                return True
            return True
        if decision.intent == "approve_send" and decision.executable and self.gmail is not None:
            current = DraftStore(self.database).current(comment.task_id)
            if current is None or comment.actor_id != self.human_user_id:
                return True
            binding = DraftStore(self.database).binding(current.draft_id)
            latest = getattr(self.vikunja, "latest_inbound", lambda _task: "")(comment.task_id)
            if binding is None or not binding[0] or not binding[1] or binding[2] != latest:
                return True
            if not hasattr(self.gmail, "reply_context"):
                return True
            context = self.gmail.reply_context(latest)
            if context.recipient != binding[0] or context.thread_id != binding[1]:
                return True
            finalize_partner_send(
                PartnerSend(
                    actor_id=comment.actor_id,
                    task_id=comment.task_id,
                    text=comment.text,
                    draft_id=current.draft_id,
                    approval_id=f"approval-{comment.comment_id}",
                    payload_hash=current.payload_hash,
                    approved_hash=current.payload_hash,
                    thread_id=binding[1],
                    recipient=binding[0],
                    subject=context.subject,
                    body=current.body,
                    in_reply_to=context.in_reply_to,
                    references=context.references,
                    language="de",
                    muted=False,
                    inbound_changed=False,
                ),
                self.gmail,
                self.vikunja,
                self.database,
            )
            return True
        return decision.intent in {
            "approve_send",
            "draft",
            "set_due_date",
            "dedicated_video",
            "integration_link",
            "move_bucket",
        }
