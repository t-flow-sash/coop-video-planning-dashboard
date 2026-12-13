"""Persistent Vikunja to Hermes dialog runtime.

SQLite is the product ledger for this host path. Existing comments are marked
seen during baseline and never become runs.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

from app.vikunja_agent_bridge.bindings import BindingStore, CaseBinding
from app.vikunja_agent_bridge.calendar_transport import CalendarProjection, CalendarWriter
from app.vikunja_agent_bridge.finalizer import PartnerSend, finalize_partner_send
from app.vikunja_agent_bridge.intents import DraftStore, canonical_payload_hash, interpret
from app.vikunja_agent_bridge.mailsend import SendLedger
from app.vikunja_agent_bridge.operations import (
    DueAction,
    DueActionLedger,
    VideoCreateAction,
    VideoCreateLedger,
)


def review_event_key(instance_key: str, task_id: int, comment_id: int, reason: str) -> str:
    """Stable per source event; reason is mutable diagnostic data, never identity."""
    del reason
    return f"dialog-review:{instance_key}:{task_id}:{comment_id}"


@dataclass(frozen=True)
class RuntimeComment:
    project_id: int
    task_id: int
    comment_id: int
    actor_id: int
    text: str
    imported: bool
    provenance_valid: bool = True


class _ShadowGuard:
    """Expose only explicitly classified read capabilities during shadow."""

    def __init__(self, target: object, *, allowed_reads: set[str]) -> None:
        self.target = target
        self.allowed_reads = frozenset(allowed_reads)
        self.attempted: list[str] = []

    def __getattr__(self, name: str) -> Any:
        value = getattr(self.target, name)
        if not callable(value) or name in self.allowed_reads:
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
        video_project_id: int = 2,
        human_user_id: int = 1,
        bot_user_id: int = 2,
        instance_key: str = "local",
        gmail: object | None = None,
        tasks: object | None = None,
        calendar: CalendarWriter | None = None,
        gate: object | None = None,
    ) -> None:
        self.database = Path(database)
        self.vikunja: Any = vikunja
        self.hermes: Any = hermes
        self.gmail: Any = gmail
        self.tasks: Any = tasks
        self.calendar = calendar
        self.gate: Any = gate
        self.bindings = BindingStore(database)
        DraftStore(database)
        SendLedger(database)
        VideoCreateLedger(database)
        self.project_id = project_id
        self.video_project_id = video_project_id
        self.human_user_id = human_user_id
        self.bot_user_id = bot_user_id
        self.instance_key = instance_key
        self._prepare()

    def _assert_writable(self, action: str) -> None:
        if self.gate is None or not hasattr(self.gate, "assert_writable"):
            raise ValueError("runtime_gate_missing")
        self.gate.assert_writable(action)

    def _claim_send(self, action_key: str) -> bool:
        if self.gate is None or not hasattr(self.gate, "claim_send"):
            raise ValueError("atomic_send_gate_missing")
        return bool(self.gate.claim_send(action_key))

    def assert_armed(self) -> None:
        if self.gate is None or not hasattr(self.gate, "assert_armed"):
            raise ValueError("runtime_gate_missing")
        self.gate.assert_armed()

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
                CREATE TABLE IF NOT EXISTS baseline_generation (
                    instance_key TEXT NOT NULL, generation INTEGER NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('PREPARING','SEALED')),
                    cutoff INTEGER NOT NULL, inventory_digest TEXT NOT NULL,
                    binding_inventory_digest TEXT NOT NULL, source_sha TEXT NOT NULL,
                    denominator INTEGER NOT NULL,
                    task_denominator INTEGER NOT NULL DEFAULT 0,
                    raw_input_denominator INTEGER NOT NULL DEFAULT 0,
                    watermarks_json TEXT NOT NULL,
                    runs_at_seal INTEGER NOT NULL, drafts_at_seal INTEGER NOT NULL,
                    approvals_at_seal INTEGER NOT NULL, outbox_at_seal INTEGER NOT NULL,
                    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, sealed_at TEXT,
                    PRIMARY KEY(instance_key,generation)
                );
                CREATE TABLE IF NOT EXISTS review_ledger (
                    event_key TEXT PRIMARY KEY, task_id INTEGER NOT NULL,
                    source_comment_id INTEGER NOT NULL, status TEXT NOT NULL,
                    current_reason TEXT NOT NULL, vikunja_comment_id INTEGER,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                """
            )
            baseline_columns = {
                str(row[1]) for row in connection.execute("PRAGMA table_info(baseline_generation)")
            }
            if "task_denominator" not in baseline_columns:
                connection.execute(
                    "ALTER TABLE baseline_generation ADD COLUMN task_denominator "
                    "INTEGER NOT NULL DEFAULT 0"
                )
            if "raw_input_denominator" not in baseline_columns:
                connection.execute(
                    "ALTER TABLE baseline_generation ADD COLUMN raw_input_denominator "
                    "INTEGER NOT NULL DEFAULT 0"
                )
            review_columns = {
                str(row[1]) for row in connection.execute("PRAGMA table_info(review_ledger)")
            }
            if "body_sha256" not in review_columns:
                connection.execute("ALTER TABLE review_ledger ADD COLUMN body_sha256 TEXT")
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

    def baseline(self) -> dict[str, object]:
        comments = self.vikunja.list_project_comments(self.project_id)
        observed_cutoff = max((item.comment_id for item in comments), default=0)
        source_sha = __import__("os").environ.get("DIALOG_SOURCE_SHA", "0" * 40)
        inventory_reader = getattr(self.vikunja, "task_inventory", None)
        current_task_ids = (
            tuple(sorted(int(item) for item in inventory_reader(self.project_id)))
            if callable(inventory_reader)
            else tuple(sorted({item.task_id for item in comments}))
        )
        if len(current_task_ids) != len(set(current_task_ids)) or any(
            item <= 0 for item in current_task_ids
        ):
            raise ValueError("baseline_task_inventory_invalid")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT generation,state,cutoff,inventory_digest,binding_inventory_digest,"
                "source_sha,denominator,task_denominator,raw_input_denominator,watermarks_json "
                "FROM baseline_generation "
                "WHERE instance_key=? ORDER BY generation DESC LIMIT 1",
                (self.instance_key,),
            ).fetchone()
            if existing is not None and existing["state"] == "SEALED":
                raise ValueError("baseline_already_sealed")
            generation = 1 if existing is None else int(existing["generation"])
            cutoff = observed_cutoff if existing is None else int(existing["cutoff"])
            task_ids = current_task_ids
            if existing is not None:
                watermarks = json.loads(str(existing["watermarks_json"]))
                stored_task_ids = (
                    watermarks.get("task_ids") if isinstance(watermarks, dict) else None
                )
                if not isinstance(stored_task_ids, list) or not all(
                    isinstance(item, int) and item > 0 for item in stored_task_ids
                ):
                    raise ValueError("baseline_task_watermark_invalid")
                task_ids = tuple(stored_task_ids)
                if not set(task_ids).issubset(current_task_ids):
                    raise ValueError("baseline_task_inventory_missing")
            selected = [item for item in comments if item.comment_id <= cutoff]
            raw_inputs = sum(
                item.imported and item.provenance_valid and item.text.startswith("[IN]")
                for item in selected
            )
            inventory = hashlib.sha256(
                json.dumps(
                    [(item.task_id, item.comment_id, item.actor_id) for item in selected],
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            bindings = connection.execute(
                "SELECT coop_task_id,attestation FROM case_binding ORDER BY coop_task_id"
            ).fetchall()
            binding_digest = hashlib.sha256(
                json.dumps([tuple(row) for row in bindings], separators=(",", ":")).encode()
            ).hexdigest()
            nulls = {
                "runs": int(connection.execute("SELECT COUNT(*) FROM dialog_run").fetchone()[0]),
                "drafts": int(connection.execute("SELECT COUNT(*) FROM draft").fetchone()[0]),
                "approvals": int(
                    connection.execute("SELECT COUNT(*) FROM approval_challenge").fetchone()[0]
                ),
                "outbox": int(
                    connection.execute("SELECT COUNT(*) FROM send_intent_v2").fetchone()[0]
                ),
            }
            if any(nulls.values()):
                raise ValueError("baseline_null_invariant_failed")
            if existing is None:
                connection.execute(
                    "INSERT INTO baseline_generation("
                    "instance_key,generation,state,cutoff,inventory_digest,binding_inventory_digest,"
                    "source_sha,denominator,watermarks_json,runs_at_seal,drafts_at_seal,"
                    "approvals_at_seal,outbox_at_seal,task_denominator,raw_input_denominator) "
                    "VALUES (?,?,'PREPARING',?,?,?,?,?,?,0,0,0,0,?,?)",
                    (
                        self.instance_key,
                        generation,
                        cutoff,
                        inventory,
                        binding_digest,
                        source_sha,
                        len(selected),
                        json.dumps(
                            {
                                "comment_id": cutoff,
                                "raw_input_comment_id": max(
                                    (
                                        item.comment_id
                                        for item in selected
                                        if item.imported
                                        and item.provenance_valid
                                        and item.text.startswith("[IN]")
                                    ),
                                    default=0,
                                ),
                                "task_id": max(task_ids, default=0),
                                "task_ids": list(task_ids),
                            },
                            sort_keys=True,
                        ),
                        len(task_ids),
                        raw_inputs,
                    ),
                )
            elif (
                str(existing["inventory_digest"]) != inventory
                or str(existing["binding_inventory_digest"]) != binding_digest
                or str(existing["source_sha"]) != source_sha
                or int(existing["denominator"]) != len(selected)
                or int(existing["task_denominator"]) != len(task_ids)
                or int(existing["raw_input_denominator"]) != raw_inputs
            ):
                raise ValueError("baseline_preparing_attestation_mismatch")
        # PREPARING and its cutoff are durable before any admission/write set is changed.
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.executemany(
                "INSERT OR IGNORE INTO seen_comment(comment_id, task_id) VALUES (?, ?)",
                [(comment.comment_id, comment.task_id) for comment in selected],
            )
            connection.executemany(
                "INSERT OR IGNORE INTO comment_admission(instance_key,comment_id,task_id,status) "
                "VALUES (?, ?, ?, 'IGNORED')",
                [(self.instance_key, item.comment_id, item.task_id) for item in selected],
            )
            for task_id in sorted({item.task_id for item in selected}):
                muted = int(self._muted(task_id))
                connection.execute(
                    "INSERT OR REPLACE INTO task_mute_state("
                    "task_id,muted,generation,last_comment_id) "
                    "VALUES (?,?,0,?)",
                    (task_id, muted, cutoff),
                )
            nulls = {
                "runs": int(connection.execute("SELECT COUNT(*) FROM dialog_run").fetchone()[0]),
                "drafts": int(connection.execute("SELECT COUNT(*) FROM draft").fetchone()[0]),
                "approvals": int(
                    connection.execute("SELECT COUNT(*) FROM approval_challenge").fetchone()[0]
                ),
                "outbox": int(
                    connection.execute("SELECT COUNT(*) FROM send_intent_v2").fetchone()[0]
                ),
            }
            if any(nulls.values()):
                raise ValueError("baseline_null_invariant_failed")
            changed = connection.execute(
                "UPDATE baseline_generation SET state='SEALED',sealed_at=CURRENT_TIMESTAMP "
                "WHERE instance_key=? AND generation=? AND state='PREPARING'",
                (self.instance_key, generation),
            ).rowcount
            if changed != 1:
                raise ValueError("baseline_seal_failed")
        return {
            "instance_key": self.instance_key,
            "generation": generation,
            "cutoff": cutoff,
            "denominator": len(selected),
            "task_denominator": len(task_ids),
            "raw_input_denominator": raw_inputs,
            "inventory_digest": inventory,
            "binding_inventory_digest": binding_digest,
            "source_sha": source_sha,
            "runs": 0,
            "drafts": 0,
            "approvals": 0,
            "outbox": 0,
            "state": "SEALED",
        }

    def shadow(self) -> dict[str, int]:
        guards = {
            "vikunja": _ShadowGuard(
                self.vikunja,
                allowed_reads={
                    "assert_actor_pins",
                    "is_muted",
                    "latest_inbound",
                    "list_project_comments",
                    "task_bucket",
                    "task_inventory",
                },
            ),
            "hermes": _ShadowGuard(self.hermes, allowed_reads={"capabilities"}),
            "gmail": (
                _ShadowGuard(self.gmail, allowed_reads={"reply_context"})
                if self.gmail is not None
                else None
            ),
            "tasks": (
                _ShadowGuard(self.tasks, allowed_reads={"read"}) if self.tasks is not None else None
            ),
            "calendar": (
                _ShadowGuard(self.calendar, allowed_reads=set())
                if self.calendar is not None
                else None
            ),
        }
        original = (self.vikunja, self.hermes, self.gmail, self.tasks, self.calendar)
        self.vikunja = guards["vikunja"]
        self.hermes = guards["hermes"]
        self.gmail = guards["gmail"]
        self.tasks = guards["tasks"]
        self.calendar = cast(Any, guards["calendar"])
        try:
            return self._shadow_guarded(guards)
        finally:
            self.vikunja, self.hermes, self.gmail, self.tasks, self.calendar = original

    def _shadow_guarded(self, guards: dict[str, _ShadowGuard | None]) -> dict[str, int]:
        features = self.hermes.capabilities().get("features")
        if not isinstance(features, dict) or features.get("run_submission") is not True:
            raise ValueError("capabilities_incomplete")
        before = self._shadow_state()
        comments = self.vikunja.list_project_comments(self.project_id)
        inbound_tasks = {comment.task_id for comment in comments if comment.imported}
        if self.gmail is not None and hasattr(self.gmail, "reply_context"):
            for task_id in inbound_tasks:
                message_id = self.vikunja.latest_inbound(task_id)
                if message_id:
                    self.gmail.reply_context(message_id)
        with self._connect() as connection:
            binding_ids = [
                int(row[0]) for row in connection.execute("SELECT coop_task_id FROM case_binding")
            ]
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
        for task_id in binding_ids:
            self._attest_case(task_id)
            self._muted(task_id)
        for row in ready_rows:
            task_id = int(row[0])
            self._attest_case(task_id)
            self._muted(task_id)
            self.vikunja.task_bucket(task_id)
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
        after = self._shadow_state()
        if after != before:
            raise RuntimeError("shadow_state_mutated")

        def attempted(name: str) -> int:
            guard = guards[name]
            return len(guard.attempted) if guard is not None else 0

        return {
            "comments": 0,
            "inbounds": 0,
            "bindings": 0,
            "package_bindings": 0,
            "mute": 0,
            "transitions": 0,
            "send_ready": 0,
            "approvals": 0,
            "outbox": 0,
            "send_uncertain": 0,
            "submitted": attempted("hermes"),
            "writes": sum(len(guard.attempted) for guard in guards.values() if guard),
            "provider_mutations": sum(len(guard.attempted) for guard in guards.values() if guard),
            "calendar_writes": attempted("calendar"),
            "vikunja_writes": attempted("vikunja") + attempted("tasks"),
            "hermes_writes": attempted("hermes"),
            "gmail_business_writes": attempted("gmail"),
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
        self._reconcile_materialized_reviews()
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
            if comment.imported and (
                not comment.provenance_valid or comment.actor_id != self.bot_user_id
            ):
                with self._connect() as connection:
                    connection.execute(
                        "INSERT OR IGNORE INTO comment_admission("
                        "instance_key,comment_id,task_id,status) "
                        "VALUES (?,?,?,'PENDING')",
                        (self.instance_key, comment.comment_id, comment.task_id),
                    )
                self._materialize_review(comment, "import_provenance_invalid")
                self._checkpoint(comment, "DONE", "import_provenance_invalid")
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
        self._assert_writable("hermes_submit")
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
        event_key = review_event_key(self.instance_key, comment.task_id, comment.comment_id, reason)
        body = (
            "REVIEW - keine automatische Aktion ausgeführt.\n"
            f"Grund: {code}\nEvent-Key: {event_key}\n"
            "Nächste Aktion: Sachlage prüfen und mit einem neuen Kommentar entscheiden."
        )
        body_sha = hashlib.sha256(body.encode()).hexdigest()
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO review_ledger(event_key,task_id,source_comment_id,status,"
                "current_reason,body_sha256,attempts) VALUES (?,?,?,'RECORDED',?,?,1) "
                "ON CONFLICT(event_key) DO UPDATE SET current_reason=excluded.current_reason,"
                "body_sha256=excluded.body_sha256,attempts=review_ledger.attempts+1,"
                "updated_at=CURRENT_TIMESTAMP",
                (event_key, comment.task_id, comment.comment_id, code, body_sha),
            )
        inventory = self.vikunja.list_project_comments(self.project_id)
        marked = [
            item
            for item in inventory
            if item.task_id == comment.task_id
            and f"Event-Key: {event_key}" in item.text.splitlines()
        ]
        canonical = [
            item
            for item in marked
            if item.actor_id == self.bot_user_id
            and item.text == body
            and not item.imported
            and item.provenance_valid
        ]
        if marked and (len(marked) != 1 or len(canonical) != 1):
            with self._connect() as connection:
                connection.execute(
                    "UPDATE review_ledger SET status='DUPLICATE' WHERE event_key=?", (event_key,)
                )
            raise RuntimeError("REVIEW_PROVENANCE_CONFLICT")
        if not canonical:
            try:
                posted_id = self.vikunja.post_comment(comment.task_id, body, event_key=event_key)
            except (TimeoutError, OSError):
                posted_id = 0
            inventory = self.vikunja.list_project_comments(self.project_id)
            canonical = [
                item
                for item in inventory
                if item.task_id == comment.task_id
                and item.actor_id == self.bot_user_id
                and item.text == body
                and not item.imported
                and item.provenance_valid
            ]
            if len(canonical) != 1:
                raise RuntimeError("REVIEW_WRITE_UNCERTAIN")
            posted_id = canonical[0].comment_id
        else:
            posted_id = canonical[0].comment_id
        with self._connect() as connection:
            connection.execute(
                "UPDATE review_ledger SET status='MATERIALIZED',vikunja_comment_id=?,"
                "body_sha256=?,updated_at=CURRENT_TIMESTAMP WHERE event_key=?",
                (posted_id, body_sha, event_key),
            )

    def _reconcile_materialized_reviews(self) -> None:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT event_key,task_id,vikunja_comment_id,body_sha256,status FROM review_ledger "
                "WHERE status IN ('MATERIALIZED','DRIFT') ORDER BY event_key"
            ).fetchall()
        if not rows:
            return
        if any(str(row["status"]) == "DRIFT" for row in rows):
            raise RuntimeError("REVIEW_EVIDENCE_DRIFT")
        inventory = self.vikunja.list_project_comments(self.project_id)
        for row in rows:
            event_key = str(row["event_key"])
            marked = [
                item for item in inventory if f"Event-Key: {event_key}" in item.text.splitlines()
            ]
            canonical = [
                item
                for item in marked
                if item.task_id == int(row["task_id"])
                and item.comment_id == int(row["vikunja_comment_id"])
                and item.actor_id == self.bot_user_id
                and not item.imported
                and item.provenance_valid
                and hashlib.sha256(item.text.encode()).hexdigest() == row["body_sha256"]
            ]
            if len(marked) != 1 or len(canonical) != 1:
                with self._connect() as connection:
                    connection.execute(
                        "UPDATE review_ledger SET status='DRIFT',updated_at=CURRENT_TIMESTAMP "
                        "WHERE event_key=?",
                        (event_key,),
                    )
                raise RuntimeError("REVIEW_EVIDENCE_DRIFT")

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
    def _all_relation_ids(task: dict[str, object]) -> set[int]:
        value = task.get("related_tasks")
        if not isinstance(value, dict) or not all(isinstance(kind, str) for kind in value):
            raise ValueError("relations_unavailable")
        found: set[int] = set()
        for group in value.values():
            if not isinstance(group, list):
                raise ValueError("relations_unavailable")
            for item in group:
                other = item.get("id") if isinstance(item, dict) else None
                if (
                    isinstance(other, bool)
                    or not isinstance(other, int)
                    or other <= 0
                    or other in found
                ):
                    raise ValueError("relations_unavailable")
                found.add(other)
        return found

    _related_ids = _all_relation_ids

    @staticmethod
    def _has_relation(task: dict[str, object], kind: str, other_id: int) -> bool:
        value = task.get("related_tasks", {})
        rows = value.get(kind) if isinstance(value, dict) else None
        return isinstance(rows, list) and any(
            isinstance(item, dict) and item.get("id") == other_id for item in rows
        )

    def _attest_case(self, task_id: int) -> CaseBinding:
        if self.tasks is None:
            raise ValueError("task_client_missing")
        binding = self.bindings.require(task_id)
        coop = self.tasks.read(binding.coop_task_id)
        if coop.get("id") != task_id or coop.get("project_id") != self.project_id:
            raise ValueError("coop_binding_live_mismatch")
        if binding.delivery_kind == "package_master":
            if binding.video_task_id is not None or binding.package_master_id is not None:
                raise ValueError("package_master_video_forbidden")
            master_relations = self._all_relation_ids(coop)
            inventory_reader = getattr(self.vikunja, "task_inventory", None)
            if not callable(inventory_reader):
                raise ValueError("video_task_inventory_unavailable")
            video_task_ids = tuple(inventory_reader(self.video_project_id))
            if len(video_task_ids) != len(set(video_task_ids)) or any(
                isinstance(item, bool) or not isinstance(item, int) or item <= 0
                for item in video_task_ids
            ):
                raise ValueError("video_task_inventory_invalid")
            if master_relations & set(video_task_ids):
                raise ValueError("package_master_video_relation_forbidden")
            for video_task_id in video_task_ids:
                video = self.tasks.read(video_task_id)
                if binding.coop_task_id in self._all_relation_ids(video):
                    raise ValueError("package_master_video_relation_forbidden")
            return binding
        if binding.video_task_id is None:
            raise ValueError("video_binding_missing")
        video = self.tasks.read(binding.video_task_id)
        if (
            video.get("id") != binding.video_task_id
            or video.get("project_id") != self.video_project_id
        ):
            raise ValueError("video_binding_live_mismatch")
        if not self._has_relation(video, "subtask", binding.coop_task_id) or not self._has_relation(
            coop, "parenttask", binding.video_task_id
        ):
            raise ValueError("deliverable_relation_missing")
        if binding.package_master_id is not None:
            persisted_master = self.bindings.require(binding.package_master_id)
            if (
                persisted_master.delivery_kind != "package_master"
                or persisted_master.video_task_id is not None
                or persisted_master.package_master_id is not None
            ):
                raise ValueError("package_master_binding_invalid")
            master = self.tasks.read(binding.package_master_id)
            if (
                master.get("id") != binding.package_master_id
                or master.get("project_id") != self.project_id
            ):
                raise ValueError("package_binding_live_mismatch")
            if not self._has_relation(
                master, "subtask", binding.coop_task_id
            ) or not self._has_relation(coop, "parenttask", binding.package_master_id):
                raise ValueError("package_relation_missing")
            if binding.video_task_id in self._all_relation_ids(
                master
            ) or binding.package_master_id in self._all_relation_ids(video):
                raise ValueError("package_master_video_relation_forbidden")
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
        store = DraftStore(self.database)
        binding = store.binding(current.draft_id)
        latest = self.vikunja.latest_inbound(comment.task_id)
        if binding is None or not latest or binding[2] != latest:
            raise ValueError("inbound_changed")
        context = self.gmail.reply_context(latest)
        if context.recipient != binding[0] or context.thread_id != binding[1]:
            raise ValueError("draft_destination_changed")
        digest = canonical_payload_hash(
            body=current.body,
            subject=context.subject,
            recipient=binding[0],
            thread_id=binding[1],
            inbound_id=latest,
            language=current.language,
            in_reply_to=context.in_reply_to,
            references=context.references,
        )
        challenge = store.challenge(current.draft_id, approval_comment_id=comment.comment_id)
        if challenge is None or challenge[1] != digest:
            raise ValueError("approval_context_missing")
        ordered = sorted(
            (
                item
                for item in self.vikunja.list_project_comments(self.project_id)
                if item.task_id == comment.task_id
            ),
            key=lambda item: item.comment_id,
        )
        positions = [
            index for index, item in enumerate(ordered) if item.comment_id == comment.comment_id
        ]
        if len(positions) != 1 or positions[0] == 0:
            raise ValueError("approval_context_missing")
        visible = ordered[positions[0] - 1]
        if (
            visible.comment_id != challenge[2]
            or visible.actor_id != self.bot_user_id
            or visible.imported
            or not visible.provenance_valid
            or f"Event-Key: {challenge[0]}" not in visible.text.splitlines()
            or hashlib.sha256(visible.text.encode()).hexdigest() != challenge[3]
        ):
            raise ValueError("approval_context_missing")
        return PartnerSend(
            actor_id=comment.actor_id,
            task_id=comment.task_id,
            text=comment.text,
            draft_id=current.draft_id,
            approval_id=f"approval-{comment.comment_id}",
            payload_hash=digest,
            approved_hash=challenge[1],
            thread_id=binding[1],
            recipient=binding[0],
            subject=context.subject,
            body=current.body,
            in_reply_to=context.in_reply_to,
            references=context.references,
            language=current.language,
            inbound_id=latest,
            muted=False,
            inbound_changed=False,
        )

    def _approval_challenge_visible(self, comment: RuntimeComment) -> bool:
        current = DraftStore(self.database).current(comment.task_id)
        if current is None:
            return False
        challenge = DraftStore(self.database).challenge(current.draft_id)
        if challenge is None:
            return False
        ordered = sorted(
            (
                item
                for item in self.vikunja.list_project_comments(self.project_id)
                if item.task_id == comment.task_id
            ),
            key=lambda item: item.comment_id,
        )
        positions = [
            index for index, item in enumerate(ordered) if item.comment_id == comment.comment_id
        ]
        if len(positions) != 1 or positions[0] == 0:
            return False
        previous = ordered[positions[0] - 1]
        return (
            comment.actor_id == self.human_user_id
            and not comment.imported
            and comment.provenance_valid
            and sum(item.comment_id == challenge[2] for item in ordered) == 1
            and previous.comment_id == challenge[2]
            and previous.actor_id == self.bot_user_id
            and not previous.imported
            and previous.provenance_valid
            and f"draft-id:{current.draft_id}" in previous.text.splitlines()
            and f"Event-Key: {challenge[0]}" in previous.text.splitlines()
            and hashlib.sha256(previous.text.encode()).hexdigest() == challenge[3]
        )

    @staticmethod
    def _draft_text(
        request: str, current_body: str | None = None, current_language: str | None = None
    ) -> tuple[str, str]:
        lowered = request.casefold()
        english = bool(
            re.search(
                r"\b(english|in englisch|decline|budget|follow-up|shorter|revise|please)\b", lowered
            )
        )
        if current_body is not None and current_language in {"de", "en"}:
            english = current_language == "en"
        language = "en" if english else "de"
        if "budget" in lowered:
            body = (
                "Thank you for reaching out. Could you please share the planned budget for this "
                "cooperation?\n\nBest regards\nSascha"
                if english
                else "Vielen Dank für die Anfrage. Wie hoch ist das vorgesehene Budget für diese "
                "Kooperation?\n\nViele Grüße\nSascha"
            )
        elif any(token in lowered for token in ("absag", "lehnen", "decline")):
            capacity = "kapazität" in lowered or "capacity" in lowered
            if english:
                reason = " as we currently do not have the required capacity" if capacity else ""
                body = (
                    f"Thank you for the offer. Unfortunately, we have to decline{reason}."
                    "\n\nBest regards\nSascha"
                )
            else:
                reason = " da wir aktuell nicht die nötige Kapazität haben" if capacity else ""
                body = (
                    "Vielen Dank für das Angebot. Leider müssen wir die Kooperation "
                    f"ablehnen{reason}.\n\nViele Grüße\nSascha"
                )
        elif "follow" in lowered or "nachfass" in lowered:
            body = (
                "I wanted to briefly follow up on my previous message. Is there any update?"
                "\n\nBest regards\nSascha"
                if english
                else "Ich wollte kurz zu meiner letzten Nachricht nachfragen. Gibt es bereits "
                "einen neuen Stand?\n\nViele Grüße\nSascha"
            )
        elif any(token in lowered for token in ("kürzer", "kuerzer", "shorter")) and current_body:
            first = current_body.splitlines()[0].strip()
            if ". " in first:
                first = first.split(". ", 1)[0].rstrip(".") + "."
            body = first + ("\n\nBest regards\nSascha" if english else "\n\nViele Grüße\nSascha")
        elif any(token in lowered for token in ("entfern", "remove")) and current_body:
            topic = (
                "nutzungsrecht" if "nutzungsrecht" in lowered or "usage right" in lowered else ""
            )
            if not topic:
                raise ValueError("draft_correction_topic_ambiguous")
            paragraphs = current_body.split("\n\n")
            sentences = re.split(r"(?<=[.!?])\s+", paragraphs[0])
            kept = [sentence for sentence in sentences if topic not in sentence.casefold()]
            if len(kept) == len(sentences):
                raise ValueError("draft_correction_no_match")
            body = " ".join(kept).strip() + "\n\n" + "\n\n".join(paragraphs[1:])
        else:
            body = (
                "Thank you for your message. We are interested in discussing the cooperation. "
                "Please send the remaining scope, timing and budget details. Please also describe "
                "the intended usage rights.\n\nBest regards\nSascha"
                if english
                else "Vielen Dank für die Nachricht. Wir können uns die Kooperation grundsätzlich "
                "vorstellen. Bitte senden Sie noch die offenen Angaben zu Umfang, Timing und "
                "Budget. "
                "Bitte nennen Sie außerdem die vorgesehenen Nutzungsrechte."
                "\n\nViele Grüße\nSascha"
            )
        return language, body

    @staticmethod
    def _video_query(request: str) -> str:
        quoted = re.search(r'[„“"]([^„“"]{2,160})[„“"]', request)
        if quoted:
            return quoted.group(1).strip()
        match = re.search(
            r"(?:video|integration)\s+(?:mit\s+|zu\s+|an\s+)?(.+?)(?:\s+verkn[uü]pfen|\s+anlegen|$)",
            request,
            re.I,
        )
        return (match.group(1) if match else request).strip()

    def _present_draft(
        self,
        comment: RuntimeComment,
        *,
        body: str,
        language: str,
        context: Any,
        inbound_id: str,
    ) -> None:
        store = DraftStore(self.database)
        draft = store.save(
            task_id=comment.task_id,
            source_comment_id=comment.comment_id,
            actor_id=comment.actor_id,
            language=language,
            body=body,
        )
        store.bind(
            draft.draft_id,
            recipient=str(context.recipient),
            thread_id=str(context.thread_id),
            inbound_id=inbound_id,
        )
        digest = canonical_payload_hash(
            body=draft.body,
            subject=str(context.subject),
            recipient=str(context.recipient),
            thread_id=str(context.thread_id),
            inbound_id=inbound_id,
            language=language,
            in_reply_to=str(context.in_reply_to),
            references=str(context.references),
        )
        event_key = f"dialog-draft:{draft.draft_id}"
        existing = self.vikunja.comments_containing(comment.task_id, event_key)
        question = (
            "Soll ich genau diesen Entwurf jetzt im bestehenden Gmail-Thread senden?"
            if language == "de"
            else "Should I send exactly this draft now in the existing Gmail thread?"
        )
        expected = (
            f"{draft.body}\n\n{question}\n\ndraft-id:{draft.draft_id}\nEvent-Key: {event_key}"
        )
        if len(existing) > 1:
            raise ValueError("draft_presentation_ambiguous")
        if existing:
            matches = [
                item
                for item in self.vikunja.list_project_comments(self.project_id)
                if item.task_id == comment.task_id
                and item.actor_id == self.bot_user_id
                and not item.imported
                and item.text == expected
            ]
            if len(matches) != 1:
                raise ValueError("draft_presentation_provenance_invalid")
            presented = matches[0].comment_id
        else:
            presented = self.vikunja.post_comment(
                comment.task_id,
                expected,
                event_key=event_key,
            )
        store.seal_challenge(
            draft.draft_id,
            event_key=event_key,
            payload_hash=digest,
            comment_id=presented,
            presentation_sha256=hashlib.sha256(expected.encode()).hexdigest(),
        )
        self.vikunja.move_bucket(comment.task_id, 13)

    def _handle_intent(self, comment: RuntimeComment) -> bool:
        video_kind = "unknown"
        linked_video_due: str | None = None
        try:
            bound = self.bindings.require(comment.task_id)
        except ValueError:
            bound = None
        if bound is not None:
            video_kind = bound.delivery_kind
            if bound.video_task_id is not None and self.tasks is not None:
                linked_video_due = (
                    str(self.tasks.read(bound.video_task_id).get("due_date") or "")[:10] or None
                )
        elif self.tasks is not None and re.search(
            r"\b(integration|verkn[uü]pf)\w*\b", comment.text, re.I
        ):
            candidate = self.tasks.find_video(self._video_query(comment.text))
            if candidate is not None:
                linked_video_due = str(candidate.get("due_date") or "")[:10] or None
        decision = interpret(
            comment.text,
            current_draft=DraftStore(self.database).current(comment.task_id) is not None,
            muted=self._muted(comment.task_id),
            inbound_changed=False,
            video_kind=video_kind,
            linked_video_due=linked_video_due,
            approval_challenge=self._approval_challenge_visible(comment),
        )
        if not decision.executable and decision.reason != "ambiguous":
            raise ValueError(decision.reason)
        if decision.intent == "draft" and decision.executable:
            if self.gmail is None or not hasattr(self.gmail, "reply_context"):
                raise ValueError("gmail_context_missing")
            inbound_id = self.vikunja.latest_inbound(comment.task_id)
            if not inbound_id:
                raise ValueError("inbound_missing")
            context = self.gmail.reply_context(inbound_id)
            current = DraftStore(self.database).current(comment.task_id)
            language, body = self._draft_text(
                comment.text,
                None if current is None else current.body,
                None if current is None else current.language,
            )
            self._present_draft(
                comment,
                body=body,
                language=language,
                context=context,
                inbound_id=inbound_id,
            )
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
            if binding.delivery_kind == "package_master" or binding.video_task_id is None:
                raise ValueError("package_master_due_forbidden")
            targets = tuple(dict.fromkeys((binding.coop_task_id, binding.video_task_id)))
            due_action = DueAction(
                source_event=f"comment:{comment.comment_id}",
                coop_task_id=comment.task_id,
                due_date=due,
                task_ids=targets,
                calendar_id=self.calendar.calendar_id,
                binding_attestation=binding.attestation,
            )
            due_ledger = DueActionLedger(self.database)
            due_key = due_ledger.claim(due_action)
            for task_id in targets:
                leg = f"vikunja:{task_id}"
                observed = str(self.tasks.read(task_id).get("due_date") or "")[:10]
                if observed == due:
                    if due_ledger.leg_status(
                        due_key, leg
                    ) == "RECORDED" and not due_ledger.begin_leg(due_key, leg):
                        raise ValueError("due_action_claim_lost")
                    due_ledger.verify_leg(due_key, leg, due)
                    continue
                if not due_ledger.begin_leg(due_key, leg):
                    raise RuntimeError("DUE_WRITE_UNCERTAIN")
                try:
                    self.tasks.update_due(task_id, due)
                except (TimeoutError, OSError) as error:
                    _lost_ack = error
                if str(self.tasks.read(task_id).get("due_date") or "")[:10] != due:
                    raise RuntimeError("DUE_WRITE_UNCERTAIN")
                due_ledger.verify_leg(due_key, leg, due)
            video = self.tasks.read(binding.video_task_id)
            title = str(video.get("title", "")).strip()
            if not title:
                raise ValueError("video_title_missing")
            calendar_status = due_ledger.leg_status(due_key, "calendar")
            if calendar_status == "RECORDED" and not due_ledger.begin_leg(due_key, "calendar"):
                raise RuntimeError("CALENDAR_CLAIM_LOST")
            if calendar_status != "VERIFIED":
                event_id = self.calendar.project(
                    CalendarProjection(comment.task_id, binding.deliverable_key, due, title)
                )
                due_ledger.verify_leg(due_key, "calendar", event_id)
            draft_status = due_ledger.leg_status(due_key, "draft")
            if draft_status == "RECORDED" and not due_ledger.begin_leg(due_key, "draft"):
                raise RuntimeError("DUE_DRAFT_CLAIM_LOST")
            if draft_status == "VERIFIED":
                return True
            self._present_draft(
                comment,
                body=f"Der Veröffentlichungstermin {due} ist bestätigt.",
                language="de",
                context=context,
                inbound_id=inbound_id,
            )
            due_ledger.verify_leg(due_key, "draft", f"draft:{comment.comment_id}")
            return True
        if decision.intent == "approve_send" and decision.executable and self.gmail is not None:
            send = self._fresh_partner_send(comment)
            store = DraftStore(self.database)
            challenge = store.challenge(send.draft_id)
            if (
                challenge is None
                or challenge[1] != send.payload_hash
                or not self._approval_challenge_visible(comment)
            ):
                raise ValueError("approval_challenge_drift")
            store.claim_challenge(
                send.draft_id, payload_hash=send.payload_hash, comment_id=comment.comment_id
            )
            finalize_partner_send(
                send,
                self.gmail,
                self.vikunja,
                self.database,
                lambda: self._fresh_partner_send(comment),
                self._claim_send,
            )
            store.approve_challenge(send.draft_id, comment_id=comment.comment_id)
            return True
        if decision.intent == "archive_only":
            self.vikunja.move_bucket(comment.task_id, 17)
            if self.vikunja.task_bucket(comment.task_id) != 17:
                raise ValueError("archive_readback_failed")
            return True
        if decision.intent in {"dedicated_video", "integration_link"}:
            if self.tasks is None:
                raise ValueError("task_client_missing")
            coop = self.tasks.read(comment.task_id)
            title = str(coop.get("title", "")).strip()
            if not title:
                raise ValueError("video_title_missing")
            due_match = re.search(r"\b(20\d\d-\d\d-\d\d)\b", comment.text)
            due = due_match.group(1) if due_match else str(coop.get("due_date") or "")[:10]
            if not due:
                raise ValueError("due_date_missing")
            try:
                existing_binding = self.bindings.require(comment.task_id)
            except ValueError:
                existing_binding = None
            if existing_binding is not None:
                if existing_binding.delivery_kind not in {
                    "dedicated" if decision.intent == "dedicated_video" else "integration"
                }:
                    raise ValueError("binding_kind_conflict")
                self._attest_case(comment.task_id)
                return True
            video_action: VideoCreateAction | None = None
            video_action_key = ""
            video_ledger: VideoCreateLedger | None = None
            if decision.intent == "integration_link":
                video = self.tasks.find_video(self._video_query(comment.text))
                if video is None:
                    raise ValueError("integration_video_missing")
            else:
                action = VideoCreateAction(
                    source_event=f"{self.instance_key}:comment:{comment.comment_id}",
                    coop_task_id=comment.task_id,
                    project_id=self.video_project_id,
                    title=title,
                    due_date=due,
                    actor_id=self.bot_user_id,
                )
                ledger = VideoCreateLedger(self.database)
                action_key = ledger.claim(action)
                video_action = action
                video_action_key = action_key
                video_ledger = ledger
                status = ledger.status(action_key)
                if status == "REVIEW":
                    raise RuntimeError("VIDEO_CREATE_REVIEW")
                resolved_id = ledger.task_id(action_key)
                if resolved_id is not None:
                    reconcile = getattr(self.tasks, "reconcile_video_create", None)
                    if not callable(reconcile):
                        ledger.review(action_key)
                        raise ValueError("video_create_reconciliation_unavailable")
                    try:
                        video = reconcile(action)
                    except (TimeoutError, OSError, RuntimeError, ValueError) as error:
                        ledger.review(action_key)
                        raise RuntimeError("VIDEO_CREATE_REVIEW") from error
                    if video.get("id") != resolved_id:
                        ledger.review(action_key)
                        raise RuntimeError("VIDEO_CREATE_REVIEW")
                else:
                    if status == "RECORDED":
                        if not ledger.begin_create(action_key):
                            raise RuntimeError("VIDEO_CREATE_CLAIM_LOST")
                        create_once = getattr(self.tasks, "create_video_once", None)
                        if not callable(create_once):
                            raise ValueError("video_create_claim_transport_missing")
                        # WRITE_UNCERTAIN was durable before provider I/O. Every
                        # provider outcome, including a lost ACK, now reconciles only.
                        with contextlib.suppress(TimeoutError, OSError, RuntimeError, ValueError):
                            create_once(action)
                    reconcile = getattr(self.tasks, "reconcile_video_create", None)
                    if not callable(reconcile):
                        ledger.review(action_key)
                        raise ValueError("video_create_reconciliation_unavailable")
                    try:
                        video = reconcile(action)
                    except (TimeoutError, OSError, RuntimeError, ValueError) as error:
                        if "video_create_not_visible" in str(error):
                            raise RuntimeError("VIDEO_CREATE_UNCERTAIN") from error
                        ledger.review(action_key)
                        raise RuntimeError("VIDEO_CREATE_REVIEW") from error
                    raw_reconciled_id = video.get("id")
                    if (
                        isinstance(raw_reconciled_id, bool)
                        or not isinstance(raw_reconciled_id, int)
                        or raw_reconciled_id <= 0
                    ):
                        ledger.review(action_key)
                        raise ValueError("video_identity_invalid")
                    ledger.verify(action_key, raw_reconciled_id)
            video_id = video.get("id")
            if not isinstance(video_id, int) or video_id <= 0:
                raise ValueError("video_identity_invalid")
            if decision.intent == "dedicated_video":
                ensure_bucket = getattr(self.tasks, "ensure_video_bucket", None)
                if not callable(ensure_bucket):
                    raise ValueError("video_bucket_reconciliation_unavailable")
                ensure_bucket(video_id)
            live_video = self.tasks.read(video_id)
            live_coop = self.tasks.read(comment.task_id)
            if not self._has_relation(
                live_video, "subtask", comment.task_id
            ) or not self._has_relation(live_coop, "parenttask", video_id):
                with contextlib.suppress(TimeoutError, OSError):
                    self.tasks.relate(video_id, comment.task_id)
                live_video = self.tasks.read(video_id)
                live_coop = self.tasks.read(comment.task_id)
                if not self._has_relation(
                    live_video, "subtask", comment.task_id
                ) or not self._has_relation(live_coop, "parenttask", video_id):
                    raise RuntimeError("VIDEO_RELATION_UNCERTAIN")
            if video_action is not None and video_ledger is not None:
                reconcile = getattr(self.tasks, "reconcile_video_create", None)
                if not callable(reconcile):
                    video_ledger.review(video_action_key)
                    raise ValueError("video_create_reconciliation_unavailable")
                try:
                    final_video = reconcile(video_action)
                except (TimeoutError, OSError, RuntimeError, ValueError) as error:
                    video_ledger.review(video_action_key)
                    raise RuntimeError("VIDEO_CREATE_REVIEW") from error
                if final_video.get("id") != video_id:
                    video_ledger.review(video_action_key)
                    raise RuntimeError("VIDEO_CREATE_REVIEW")
            binding = CaseBinding(
                comment.task_id,
                f"task-{comment.task_id}",
                video_id,
                None,
                "dedicated" if decision.intent == "dedicated_video" else "integration",
            )
            self.bindings.register(binding)
            self._attest_case(comment.task_id)
            return True
        if decision.intent == "move_bucket":
            lowered = comment.text.casefold()
            choices = {
                "entscheidung": 12,
                "entwurf": 13,
                "wartet": 14,
                "umsetzung": 15,
                "abgeschlossen": 17,
                "archiv": 17,
            }
            matches = {bucket for token, bucket in choices.items() if token in lowered}
            if len(matches) != 1:
                raise ValueError("bucket_target_ambiguous")
            target = matches.pop()
            self.vikunja.move_bucket(comment.task_id, target)
            if self.vikunja.task_bucket(comment.task_id) != target:
                raise ValueError("bucket_readback_failed")
            return True
        if decision.intent in {"approve_send", "draft", "set_due_date"}:
            raise ValueError(decision.reason)
        return False
