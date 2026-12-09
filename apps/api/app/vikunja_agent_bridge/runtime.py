"""Persistent Vikunja to Hermes dialog runtime.

SQLite is the product ledger for this host path. Existing comments are marked
seen during baseline and never become runs.
"""

from __future__ import annotations

import hashlib
import sqlite3
import uuid
from dataclasses import dataclass
from pathlib import Path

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
    ) -> None:
        self.database = Path(database)
        self.vikunja = vikunja
        self.hermes = hermes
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

    def baseline(self) -> None:
        comments = self.vikunja.list_project_comments(self.project_id)
        with self._connect() as connection:
            connection.executemany(
                "INSERT OR IGNORE INTO seen_comment(comment_id, task_id) VALUES (?, ?)",
                [(comment.comment_id, comment.task_id) for comment in comments],
            )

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
        if not isinstance(features, dict) or features.get("run_submission") is not True:
            raise ValueError("capabilities_incomplete")
        comments = sorted(
            self.vikunja.list_project_comments(self.project_id),
            key=lambda item: (item.task_id, item.comment_id),
        )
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
                ):
                    continue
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
                if status.get("status") != "completed" or not isinstance(status.get("output"), str):
                    continue
                marker = f"dialog-delivery:{row['admission_key'][:16]}"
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
