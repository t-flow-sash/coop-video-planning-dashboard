"""Persistent Vikunja to Hermes dialog runtime.

SQLite is the product ledger for this host path. Existing comments are marked
seen during baseline and never become runs.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar
from zoneinfo import ZoneInfo

from app.vikunja_agent_bridge.bindings import BindingStore, CaseBinding
from app.vikunja_agent_bridge.calendar_transport import CalendarProjection, CalendarWriter
from app.vikunja_agent_bridge.finalizer import PartnerSend, finalize_partner_send
from app.vikunja_agent_bridge.intents import DraftStore, interpret
from app.vikunja_agent_bridge.mailsend import SendLedger


@dataclass(frozen=True)
class RuntimeComment:
    project_id: int
    task_id: int
    comment_id: int
    actor_id: int
    text: str
    imported: bool


class _ShadowGuard:
    """Reject and count every mutating transport call during shadow."""

    _MUTATIONS: ClassVar[set[str]] = {
        "comment",
        "create_video",
        "insert_event",
        "move_bucket",
        "post_comment",
        "relate",
        "send_reply",
        "submit",
        "update_due",
        "update_event",
        "write_comment",
    }

    def __init__(self, target: object) -> None:
        self.target = target
        self.attempted: list[str] = []

    def __getattr__(self, name: str) -> object:
        value = getattr(self.target, name)
        if name not in self._MUTATIONS or not callable(value):
            return value

        def blocked(*args: object, **kwargs: object) -> None:
            self.attempted.append(name)
            raise RuntimeError(f"shadow_write_attempt:{name}")

        return blocked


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
        calendar: CalendarWriter | None = None,
    ) -> None:
        self.database = Path(database)
        self.vikunja: Any = vikunja
        self.hermes: Any = hermes
        self.gmail: Any = gmail
        self.tasks: Any = tasks
        self.calendar = calendar
        self.bindings = BindingStore(database)
        SendLedger(database)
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
                CREATE TABLE IF NOT EXISTS comment_admission (
                    instance_key TEXT NOT NULL,
                    comment_id INTEGER NOT NULL,
                    task_id INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    error TEXT,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY(instance_key, comment_id)
                );
                CREATE TABLE IF NOT EXISTS task_mute_state (
                    task_id INTEGER PRIMARY KEY,
                    muted INTEGER NOT NULL CHECK(muted IN (0, 1)),
                    generation INTEGER NOT NULL DEFAULT 0,
                    last_comment_id INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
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
        index = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='draft_one_current'"
        ).fetchone()
        if index is not None:
            normalized = " ".join(str(index[0]).lower().split())
            expected = {
                "create unique index draft_one_current on draft(task_id) where status = 'current'",
                "create unique index if not exists draft_one_current on draft(task_id) "
                "where status = 'current'",
            }
            if normalized not in expected:
                raise ValueError("draft_index_invalid")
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
            connection.executemany(
                "INSERT OR IGNORE INTO comment_admission(instance_key,comment_id,task_id,status) "
                "VALUES (?, ?, ?, 'IGNORED')",
                [(self.instance_key, item.comment_id, item.task_id) for item in comments],
            )
        self._sync_mute_state(comments, baseline=True)

    def shadow(self) -> dict[str, int]:
        guards = {
            "vikunja": _ShadowGuard(self.vikunja),
            "hermes": _ShadowGuard(self.hermes),
            "gmail": _ShadowGuard(self.gmail) if self.gmail is not None else None,
            "tasks": _ShadowGuard(self.tasks) if self.tasks is not None else None,
        }
        original = (self.vikunja, self.hermes, self.gmail, self.tasks)
        self.vikunja = guards["vikunja"]
        self.hermes = guards["hermes"]
        self.gmail = guards["gmail"]
        self.tasks = guards["tasks"]
        try:
            return self._shadow_guarded(guards)
        finally:
            self.vikunja, self.hermes, self.gmail, self.tasks = original

    def _shadow_guarded(self, guards: dict[str, _ShadowGuard | None]) -> dict[str, int]:
        features = self.hermes.capabilities().get("features")
        if not isinstance(features, dict) or features.get("run_submission") is not True:
            raise ValueError("capabilities_incomplete")
        before = self._shadow_state()
        comments = self.vikunja.list_project_comments(self.project_id)
        inbound_tasks = {comment.task_id for comment in comments if comment.imported}
        parsed = 0
        if self.gmail is not None and hasattr(self.gmail, "reply_context"):
            for task_id in inbound_tasks:
                message_id = self.vikunja.latest_inbound(task_id)
                if message_id:
                    self.gmail.reply_context(message_id)
                    parsed += 1
        with self._connect() as connection:
            binding_ids = [
                int(row[0]) for row in connection.execute("SELECT coop_task_id FROM case_binding")
            ]
            outbox = int(connection.execute("SELECT count(*) FROM send_intent_v2").fetchone()[0])
            uncertain = int(
                connection.execute(
                    "SELECT count(*) FROM send_intent_v2 WHERE status='SEND_UNCERTAIN'"
                ).fetchone()[0]
            )
            tables = self._table_names(connection)
            ready_rows = (
                connection.execute(
                    """
                SELECT d.task_id FROM draft d JOIN draft_binding b ON b.draft_id=d.draft_id
                WHERE d.status='current'
                """
                ).fetchall()
                if {"draft", "draft_binding"} <= tables
                else []
            )
        package_bindings = 0
        muted = 0
        send_ready = 0
        for task_id in binding_ids:
            binding = self._attest_case(task_id)
            package_bindings += int(binding.package_master_id is not None)
            muted += int(self._muted(task_id))
        for row in ready_rows:
            task_id = int(row[0])
            self._attest_case(task_id)
            if not self._muted(task_id) and self.vikunja.task_bucket(task_id) == 13:
                send_ready += 1
        approvals = 0
        for comment in comments:
            if comment.actor_id != self.human_user_id or comment.imported:
                continue
            decision = interpret(
                comment.text,
                current_draft=any(int(row[0]) == comment.task_id for row in ready_rows),
                muted=self._muted(comment.task_id),
                inbound_changed=False,
            )
            if decision.intent == "approve_send" and decision.executable:
                self._fresh_partner_send(comment)
                approvals += 1
        after = self._shadow_state()
        if after != before:
            raise RuntimeError("shadow_state_mutated")
        return {
            "comments": len(comments),
            "inbounds": parsed,
            "bindings": len(binding_ids),
            "package_bindings": package_bindings,
            "muted": muted,
            "send_ready": send_ready,
            "approvals": approvals,
            "outbox": outbox,
            "send_uncertain": uncertain,
            "submitted": len(guards["hermes"].attempted) if guards["hermes"] else 0,
            "writes": sum(len(guard.attempted) for guard in guards.values() if guard),
        }

    @staticmethod
    def _table_names(connection: sqlite3.Connection) -> set[str]:
        return {
            str(row[0])
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }

    def _shadow_state(self) -> tuple[str, int]:
        with self._connect() as connection:
            tables = self._table_names(connection)
            watched = {
                "calendar_write",
                "comment_admission",
                "dialog_run",
                "draft",
                "send_intent_v2",
                "task_mute_state",
            }
            snapshot: list[tuple[str, list[tuple[object, ...]]]] = []
            for table in sorted(watched & tables):
                columns = [str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")]
                order = ",".join(f'"{column}"' for column in columns)
                rows = [
                    tuple(row)
                    for row in connection.execute(f'SELECT {order} FROM "{table}" ORDER BY {order}')
                ]
                snapshot.append((table, rows))
            digest = hashlib.sha256(
                json.dumps(snapshot, sort_keys=True, default=str, separators=(",", ":")).encode()
            ).hexdigest()
            runs = int(
                connection.execute("SELECT count(*) FROM dialog_run").fetchone()[0]
                if "dialog_run" in tables
                else 0
            )
            return digest, runs

    def _invalidate_for_mute_transition(
        self,
        connection: sqlite3.Connection,
        task_id: int,
        comments: list[RuntimeComment],
    ) -> None:
        tables = self._table_names(connection)
        if "draft" in tables:
            connection.execute(
                "UPDATE draft SET status='superseded', superseded_by=NULL "
                "WHERE task_id=? AND status='current'",
                (task_id,),
            )
        connection.execute("UPDATE dialog_run SET delivered=1 WHERE task_id=?", (task_id,))
        for comment in comments:
            connection.execute(
                "INSERT INTO comment_admission(instance_key,comment_id,task_id,status,error) "
                "VALUES (?, ?, ?, 'IGNORED', 'mute_generation_changed') "
                "ON CONFLICT(instance_key,comment_id) DO UPDATE SET "
                "status='IGNORED',error='mute_generation_changed',updated_at=CURRENT_TIMESTAMP",
                (self.instance_key, comment.comment_id, task_id),
            )
            connection.execute(
                "INSERT OR IGNORE INTO seen_comment(comment_id,task_id) VALUES (?,?)",
                (comment.comment_id, task_id),
            )

    def _sync_mute_state(
        self, comments: list[RuntimeComment], *, baseline: bool = False
    ) -> set[int]:
        """Persist mute generations and re-baseline every transition.

        Returning task ids must be skipped for this poll. This makes unmute a
        no-catch-up boundary instead of a release of queued work.
        """
        by_task: dict[int, list[RuntimeComment]] = {}
        for comment in comments:
            by_task.setdefault(comment.task_id, []).append(comment)
        with self._connect() as connection:
            if "case_binding" in self._table_names(connection):
                for row in connection.execute("SELECT coop_task_id FROM case_binding"):
                    by_task.setdefault(int(row[0]), [])
            skip: set[int] = set()
            for task_id, task_comments in by_task.items():
                muted = self._muted(task_id)
                maximum = max((item.comment_id for item in task_comments), default=0)
                row = connection.execute(
                    "SELECT muted,generation FROM task_mute_state WHERE task_id=?", (task_id,)
                ).fetchone()
                if row is None:
                    connection.execute(
                        "INSERT INTO task_mute_state(task_id,muted,generation,last_comment_id) "
                        "VALUES (?,?,0,?)",
                        (task_id, int(muted), maximum),
                    )
                    if baseline or muted:
                        self._invalidate_for_mute_transition(connection, task_id, task_comments)
                        skip.add(task_id)
                    continue
                changed = bool(row["muted"]) != muted
                if changed:
                    self._invalidate_for_mute_transition(connection, task_id, task_comments)
                    connection.execute(
                        "UPDATE task_mute_state SET muted=?,generation=?,last_comment_id=?,"
                        "updated_at=CURRENT_TIMESTAMP WHERE task_id=?",
                        (int(muted), int(row["generation"]) + 1, maximum, task_id),
                    )
                    skip.add(task_id)
                elif muted:
                    self._invalidate_for_mute_transition(connection, task_id, task_comments)
                    connection.execute(
                        "UPDATE task_mute_state SET last_comment_id=?,updated_at=CURRENT_TIMESTAMP "
                        "WHERE task_id=?",
                        (maximum, task_id),
                    )
                    skip.add(task_id)
            return skip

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
        idempotency = features.get("runs_idempotency") if isinstance(features, dict) else None
        retention = idempotency.get("retention_seconds") if isinstance(idempotency, dict) else None
        if (
            not isinstance(features, dict)
            or features.get("run_submission") is not True
            or features.get("run_status") is not True
            or features.get("run_unknown_resolution") is not True
            or not isinstance(idempotency, dict)
            or idempotency.get("durable") is not True
            or not isinstance(retention, int)
            or retention < 86400
        ):
            raise ValueError("capabilities_incomplete")
        comments = sorted(
            self.vikunja.list_project_comments(self.project_id),
            key=lambda item: (item.task_id, item.comment_id),
        )
        skip_tasks = self._sync_mute_state(comments)
        for comment in comments:
            if comment.task_id in skip_tasks:
                continue
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT status FROM comment_admission WHERE instance_key=? AND comment_id=?",
                    (self.instance_key, comment.comment_id),
                ).fetchone()
                if row is not None and row["status"] in {"DONE", "IGNORED"}:
                    continue
                ignored = (
                    comment.imported
                    or comment.actor_id != self.human_user_id
                    or "dialog-delivery:" in comment.text
                    or "dialog-response:" in comment.text
                    or "draft-id:" in comment.text
                )
                status = "IGNORED" if ignored or self._muted(comment.task_id) else "PENDING"
                connection.execute(
                    "INSERT INTO comment_admission(instance_key,comment_id,task_id,status) "
                    "VALUES (?, ?, ?, ?) ON CONFLICT(instance_key,comment_id) DO NOTHING",
                    (self.instance_key, comment.comment_id, comment.task_id, status),
                )
                if status == "IGNORED":
                    connection.execute(
                        "INSERT OR IGNORE INTO seen_comment(comment_id,task_id) VALUES (?,?)",
                        (comment.comment_id, comment.task_id),
                    )
                    continue
                active = connection.execute(
                    "SELECT 1 FROM dialog_run WHERE task_id=? AND delivered=0 LIMIT 1",
                    (comment.task_id,),
                ).fetchone()
                if active is not None:
                    continue
            try:
                handled = self._handle_intent(comment)
                if not handled:
                    self._submit_dialog(comment)
            except Exception as error:
                self._materialize_review(comment, str(error) or error.__class__.__name__)
                retry = not isinstance(error, ValueError) or "UNCERTAIN" in str(error).upper()
                self._checkpoint(comment, "RETRY" if retry else "DONE", str(error))
            else:
                self._checkpoint(comment, "DONE")

    def _submit_dialog(self, comment: RuntimeComment) -> None:
        admission = hashlib.sha256(
            f"{self.instance_key}:{comment.comment_id}:{comment.text}".encode()
        ).hexdigest()
        with self._connect() as connection:
            existing = connection.execute(
                "SELECT 1 FROM dialog_run WHERE admission_key = ?", (admission,)
            ).fetchone()
            if existing is not None:
                return
            session = self._session(connection, comment.task_id)
        # Hermes admission_key is the durable idempotency key. A crash after
        # this call resubmits the same admission rather than creating new work.
        run_id = self.hermes.submit(session_id=session, admission_key=admission, text=comment.text)
        with self._connect() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO dialog_run(admission_key,task_id,run_id) VALUES (?,?,?)",
                (admission, comment.task_id, run_id),
            )

    def _checkpoint(self, comment: RuntimeComment, status: str, error: str | None = None) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE comment_admission SET status=?,error=?,updated_at=CURRENT_TIMESTAMP "
                "WHERE instance_key=? AND comment_id=?",
                (status, error, self.instance_key, comment.comment_id),
            )
            if status in {"DONE", "IGNORED"}:
                connection.execute(
                    "INSERT OR IGNORE INTO seen_comment(comment_id,task_id) VALUES (?,?)",
                    (comment.comment_id, comment.task_id),
                )

    def _materialize_review(self, comment: RuntimeComment, reason: str) -> None:
        code = re.sub(r"[^a-zA-Z0-9_.:-]", "_", reason)[:120] or "unknown"
        event_key = f"dialog-review:{self.instance_key}:{comment.comment_id}:{code}"
        existing = self.vikunja.comments_containing(comment.task_id, event_key)
        if len(existing) > 1:
            raise RuntimeError("REVIEW_DUPLICATE")
        if not existing:
            body = (
                "REVIEW - keine automatische Aktion ausgeführt.\n"
                f"Grund: {code}\nEvent-Key: {event_key}\n"
                "Nächste Aktion: Sachlage prüfen und mit einem neuen Kommentar entscheiden."
            )
            try:
                self.vikunja.post_comment(comment.task_id, body, event_key=event_key)
            except (TimeoutError, OSError):
                if len(self.vikunja.comments_containing(comment.task_id, event_key)) != 1:
                    raise RuntimeError("REVIEW_WRITE_UNCERTAIN") from None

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
        if not callable(checker):
            return False
        if bool(checker(task_id)):
            return True
        try:
            binding = self.bindings.require(task_id)
        except ValueError:
            return False
        return bool(
            binding.package_master_id is not None
            and binding.package_master_id != task_id
            and checker(binding.package_master_id)
        )

    @staticmethod
    def _related_ids(task: dict[str, object]) -> set[int]:
        value = task.get("related_tasks", {})
        found: set[int] = set()
        groups = value.values() if isinstance(value, dict) else []
        for group in groups:
            if not isinstance(group, list):
                continue
            for item in group:
                if isinstance(item, dict) and isinstance(item.get("id"), int):
                    found.add(int(item["id"]))
        return found

    def _attest_case(self, task_id: int) -> CaseBinding:
        if self.tasks is None:
            raise ValueError("task_client_missing")
        binding = self.bindings.require(task_id)
        coop = self.tasks.read(binding.coop_task_id)
        video = self.tasks.read(binding.video_task_id)
        if coop.get("id") != task_id or coop.get("project_id") != self.project_id:
            raise ValueError("coop_binding_live_mismatch")
        if video.get("id") != binding.video_task_id or video.get("project_id") != 2:
            raise ValueError("video_binding_live_mismatch")
        related = self._related_ids(coop)
        if binding.video_task_id not in related:
            raise ValueError("deliverable_relation_missing")
        if binding.package_master_id is not None:
            master = self.tasks.read(binding.package_master_id)
            if master.get("id") != binding.package_master_id or master.get("project_id") != 3:
                raise ValueError("package_binding_live_mismatch")
            if binding.package_master_id not in related:
                raise ValueError("package_relation_missing")
            if self._muted(binding.package_master_id):
                raise ValueError("muted")
        return binding

    def _fresh_partner_send(self, comment: RuntimeComment) -> PartnerSend:
        assert_pins = getattr(self.vikunja, "assert_actor_pins", None)
        if callable(assert_pins):
            assert_pins(self.human_user_id, self.bot_user_id)
        matches = [
            item
            for item in self.vikunja.list_project_comments(self.project_id)
            if item.comment_id == comment.comment_id and item.task_id == comment.task_id
        ]
        if len(matches) != 1 or matches[0] != comment or comment.imported:
            raise ValueError("approval_comment_changed")
        self._attest_case(comment.task_id)
        task = self.tasks.read(comment.task_id)
        if task.get("done") is True or self.vikunja.task_bucket(comment.task_id) not in {13, 18}:
            raise ValueError("task_lifecycle_blocks_send")
        if self._muted(comment.task_id):
            raise ValueError("muted")
        current = DraftStore(self.database).current(comment.task_id)
        if current is None:
            raise ValueError("no_current_draft")
        binding = DraftStore(self.database).binding(current.draft_id)
        latest = self.vikunja.latest_inbound(comment.task_id)
        if binding is None or not latest or binding[2] != latest:
            raise ValueError("inbound_changed")
        context = self.gmail.reply_context(latest)
        if context.recipient != binding[0] or context.thread_id != binding[1]:
            raise ValueError("draft_destination_changed")
        return PartnerSend(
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
            inbound_id=latest,
            muted=False,
            inbound_changed=False,
        )

    def _handle_intent(self, comment: RuntimeComment) -> bool:
        decision = interpret(
            comment.text,
            current_draft=DraftStore(self.database).current(comment.task_id) is not None,
            muted=self._muted(comment.task_id),
            inbound_changed=False,
        )
        if not decision.executable and decision.reason != "ambiguous":
            raise ValueError(decision.reason)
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
            event_key = f"dialog-draft:{draft.draft_id}"
            if not self.vikunja.comments_containing(comment.task_id, event_key):
                self.vikunja.post_comment(
                    comment.task_id,
                    f"{draft.body}\n\ndraft-id:{draft.draft_id}\nEvent-Key: {event_key}",
                    event_key=event_key,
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
            binding = self._attest_case(comment.task_id)
            if self.calendar is None:
                raise ValueError("calendar_writer_missing")
            due = decision.due_date or ""
            if (
                datetime.strptime(due, "%Y-%m-%d").date()
                < datetime.now(ZoneInfo("Europe/Berlin")).date()
            ):
                raise ValueError("due_date_in_past")
            if self.gmail is None or not hasattr(self.gmail, "reply_context"):
                raise ValueError("gmail_context_missing")
            inbound_id = self.vikunja.latest_inbound(comment.task_id)
            if not inbound_id:
                raise ValueError("inbound_missing")
            context = self.gmail.reply_context(inbound_id)
            targets = [binding.coop_task_id, binding.video_task_id]
            if binding.delivery_kind == "package_master" and binding.package_master_id is not None:
                targets.append(binding.package_master_id)
            for task_id in dict.fromkeys(targets):
                self.tasks.update_due(task_id, due)
                if self.tasks.read(task_id).get("due_date") != due:
                    raise ValueError("vikunja_due_readback_failed")
            video = self.tasks.read(binding.video_task_id)
            title = str(video.get("title", "")).strip()
            if not title:
                raise ValueError("video_title_missing")
            self.calendar.project(
                CalendarProjection(comment.task_id, binding.deliverable_key, due, title)
            )
            draft = DraftStore(self.database).save(
                task_id=comment.task_id,
                source_comment_id=comment.comment_id,
                actor_id=comment.actor_id,
                language="de",
                body=f"Der Veröffentlichungstermin {due} ist bestätigt.",
            )
            DraftStore(self.database).bind(
                draft.draft_id,
                recipient=context.recipient,
                thread_id=context.thread_id,
                inbound_id=inbound_id,
            )
            event_key = f"dialog-draft:{draft.draft_id}"
            if not self.vikunja.comments_containing(comment.task_id, event_key):
                self.vikunja.post_comment(
                    comment.task_id,
                    f"{draft.body}\n\ndraft-id:{draft.draft_id}\nEvent-Key: {event_key}",
                    event_key=event_key,
                )
            self.vikunja.move_bucket(comment.task_id, 13)
            return True
        if decision.intent == "approve_send" and decision.executable and self.gmail is not None:
            send = self._fresh_partner_send(comment)
            finalize_partner_send(
                send,
                self.gmail,
                self.vikunja,
                self.database,
                lambda: self._fresh_partner_send(comment),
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
