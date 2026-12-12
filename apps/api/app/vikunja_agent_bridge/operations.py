"""Durable claim for a complete multi-system due-date operation."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass(frozen=True)
class DueAction:
    source_event: str
    coop_task_id: int
    due_date: str
    task_ids: tuple[int, ...]
    calendar_id: str
    binding_attestation: str

    @property
    def action_key(self) -> str:
        return hashlib.sha256(
            json.dumps(asdict(self), sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()


class DueActionLedger:
    def __init__(self, database: str | Path) -> None:
        self.database = Path(database)
        with sqlite3.connect(self.database) as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS due_action (
                    action_key TEXT PRIMARY KEY, coop_task_id INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(
                        status IN ('RECORDED','RECONCILING','VERIFIED','REVIEW')
                    ),
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS due_action_leg (
                    action_key TEXT NOT NULL, leg_key TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(
                        status IN ('RECORDED','WRITE_UNCERTAIN','VERIFIED','REVIEW')
                    ),
                    receipt TEXT,
                    PRIMARY KEY(action_key,leg_key),
                    FOREIGN KEY(action_key) REFERENCES due_action(action_key)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS due_action_one_open
                ON due_action(coop_task_id) WHERE status != 'VERIFIED';
                """
            )

    def claim(self, action: DueAction) -> str:
        if not action.task_ids or not action.calendar_id or len(action.binding_attestation) != 64:
            raise ValueError("due_action_invalid")
        key = action.action_key
        encoded = json.dumps(asdict(action), sort_keys=True, separators=(",", ":"))
        legs = [*(f"vikunja:{task_id}" for task_id in action.task_ids), "calendar", "draft"]
        with sqlite3.connect(self.database, isolation_level="IMMEDIATE") as connection:
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("BEGIN IMMEDIATE")
            unresolved = connection.execute(
                "SELECT action_key FROM due_action WHERE coop_task_id = ? AND status != 'VERIFIED'",
                (action.coop_task_id,),
            ).fetchone()
            if unresolved is not None and unresolved[0] != key:
                raise ValueError("due_action_unresolved")
            existing = connection.execute(
                "SELECT payload_json FROM due_action WHERE action_key=?", (key,)
            ).fetchone()
            if existing is not None and existing[0] != encoded:
                raise ValueError("due_action_binding_conflict")
            connection.execute(
                "INSERT OR IGNORE INTO due_action(action_key,coop_task_id,payload_json,status) "
                "VALUES (?,?,?,'RECORDED')",
                (key, action.coop_task_id, encoded),
            )
            connection.executemany(
                "INSERT OR IGNORE INTO due_action_leg(action_key,leg_key,status) "
                "VALUES (?,?,'RECORDED')",
                [(key, leg) for leg in legs],
            )
        return key

    @staticmethod
    def _has_column(connection: sqlite3.Connection, table: str, column: str) -> bool:
        return column in {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}

    def status(self, action_key: str) -> str:
        with sqlite3.connect(self.database) as connection:
            row = connection.execute(
                "SELECT status FROM due_action WHERE action_key=?", (action_key,)
            ).fetchone()
        if row is None:
            raise KeyError(action_key)
        return str(row[0])

    def leg_status(self, action_key: str, leg_key: str) -> str:
        with sqlite3.connect(self.database) as connection:
            row = connection.execute(
                "SELECT status FROM due_action_leg WHERE action_key=? AND leg_key=?",
                (action_key, leg_key),
            ).fetchone()
        if row is None:
            raise KeyError((action_key, leg_key))
        return str(row[0])

    def begin_leg(self, action_key: str, leg_key: str) -> bool:
        with sqlite3.connect(self.database, isolation_level="IMMEDIATE") as connection:
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute(
                "UPDATE due_action_leg SET status='WRITE_UNCERTAIN' "
                "WHERE action_key=? AND leg_key=? AND status='RECORDED'",
                (action_key, leg_key),
            ).rowcount
        return changed == 1

    def verify_leg(self, action_key: str, leg_key: str, receipt: str) -> None:
        with sqlite3.connect(self.database) as connection:
            changed = connection.execute(
                "UPDATE due_action_leg SET status='VERIFIED',receipt=? "
                "WHERE action_key=? AND leg_key=? AND status IN ('WRITE_UNCERTAIN','VERIFIED')",
                (receipt, action_key, leg_key),
            ).rowcount
            if changed != 1:
                raise ValueError("due_action_leg_not_claimed")
            pending = connection.execute(
                "SELECT 1 FROM due_action_leg WHERE action_key=? AND status!='VERIFIED' LIMIT 1",
                (action_key,),
            ).fetchone()
            if pending is None:
                connection.execute(
                    "UPDATE due_action SET status='VERIFIED',updated_at=CURRENT_TIMESTAMP "
                    "WHERE action_key=?",
                    (action_key,),
                )


@dataclass(frozen=True)
class VideoCreateAction:
    """Immutable identity of one dedicated-video provider create."""

    source_event: str
    coop_task_id: int
    project_id: int
    title: str
    due_date: str
    actor_id: int

    @property
    def action_key(self) -> str:
        return hashlib.sha256(
            json.dumps(
                {"schema": 1, **asdict(self)}, sort_keys=True, separators=(",", ":")
            ).encode()
        ).hexdigest()

    @property
    def marker(self) -> str:
        return f"Dialog-Action-Key: video-create:{self.action_key}"

    def canonical_payload(self) -> str:
        return json.dumps(
            {"schema": 1, **asdict(self), "marker": self.marker},
            sort_keys=True,
            separators=(",", ":"),
        )


class VideoCreateLedger:
    """Sticky create claim; WRITE_UNCERTAIN can only reconcile, never retry."""

    def __init__(self, database: str | Path) -> None:
        self.database = Path(database)
        with sqlite3.connect(self.database) as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS video_create_action (
                    action_key TEXT PRIMARY KEY,
                    source_event TEXT NOT NULL UNIQUE,
                    coop_task_id INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    marker TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL CHECK(
                        status IN ('RECORDED','WRITE_UNCERTAIN','VERIFIED','REVIEW')
                    ),
                    video_task_id INTEGER,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE UNIQUE INDEX IF NOT EXISTS video_create_one_open
                ON video_create_action(coop_task_id) WHERE status != 'VERIFIED';
                """
            )

    @staticmethod
    def _validate(action: VideoCreateAction) -> None:
        if (
            not action.source_event
            or action.coop_task_id <= 0
            or action.project_id <= 0
            or action.actor_id <= 0
            or not action.title
            or action.title.strip() != action.title
        ):
            raise ValueError("video_create_action_invalid")
        try:
            __import__("datetime").date.fromisoformat(action.due_date)
        except ValueError as error:
            raise ValueError("video_create_action_invalid") from error

    def claim(self, action: VideoCreateAction) -> str:
        self._validate(action)
        key = action.action_key
        encoded = action.canonical_payload()
        with sqlite3.connect(self.database, isolation_level="IMMEDIATE") as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing_source = connection.execute(
                "SELECT action_key,payload_json FROM video_create_action WHERE source_event=?",
                (action.source_event,),
            ).fetchone()
            if existing_source is not None and existing_source != (key, encoded):
                raise ValueError("video_create_source_conflict")
            existing_open = connection.execute(
                "SELECT action_key FROM video_create_action "
                "WHERE coop_task_id=? AND status!='VERIFIED'",
                (action.coop_task_id,),
            ).fetchone()
            if existing_open is not None and existing_open[0] != key:
                raise ValueError("video_create_unresolved")
            existing = connection.execute(
                "SELECT payload_json,marker FROM video_create_action WHERE action_key=?", (key,)
            ).fetchone()
            if existing is not None and existing != (encoded, action.marker):
                raise ValueError("video_create_binding_conflict")
            connection.execute(
                "INSERT OR IGNORE INTO video_create_action("
                "action_key,source_event,coop_task_id,payload_json,marker,status) "
                "VALUES (?,?,?,?,?,'RECORDED')",
                (key, action.source_event, action.coop_task_id, encoded, action.marker),
            )
        return key

    def status(self, action_key: str) -> str:
        with sqlite3.connect(self.database) as connection:
            row = connection.execute(
                "SELECT status FROM video_create_action WHERE action_key=?", (action_key,)
            ).fetchone()
        if row is None:
            raise KeyError(action_key)
        return str(row[0])

    def marker(self, action_key: str) -> str:
        with sqlite3.connect(self.database) as connection:
            row = connection.execute(
                "SELECT marker FROM video_create_action WHERE action_key=?", (action_key,)
            ).fetchone()
        if row is None:
            raise KeyError(action_key)
        return str(row[0])

    def task_id(self, action_key: str) -> int | None:
        with sqlite3.connect(self.database) as connection:
            row = connection.execute(
                "SELECT status,video_task_id FROM video_create_action WHERE action_key=?",
                (action_key,),
            ).fetchone()
        if row is None:
            raise KeyError(action_key)
        if row[0] != "VERIFIED":
            return None
        task_id = row[1]
        if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0:
            raise ValueError("video_create_receipt_invalid")
        return int(task_id)

    def begin_create(self, action_key: str) -> bool:
        with sqlite3.connect(self.database, isolation_level="IMMEDIATE") as connection:
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute(
                "UPDATE video_create_action SET status='WRITE_UNCERTAIN',"
                "updated_at=CURRENT_TIMESTAMP WHERE action_key=? AND status='RECORDED'",
                (action_key,),
            ).rowcount
        return changed == 1

    def verify(self, action_key: str, video_task_id: int) -> None:
        if video_task_id <= 0:
            raise ValueError("video_create_receipt_invalid")
        with sqlite3.connect(self.database) as connection:
            changed = connection.execute(
                "UPDATE video_create_action SET status='VERIFIED',video_task_id=?,"
                "updated_at=CURRENT_TIMESTAMP WHERE action_key=? "
                "AND status IN ('WRITE_UNCERTAIN','VERIFIED') "
                "AND (video_task_id IS NULL OR video_task_id=?)",
                (video_task_id, action_key, video_task_id),
            ).rowcount
            if changed != 1:
                raise ValueError("video_create_not_claimed")

    def review(self, action_key: str) -> None:
        with sqlite3.connect(self.database) as connection:
            changed = connection.execute(
                "UPDATE video_create_action SET status='REVIEW',updated_at=CURRENT_TIMESTAMP "
                "WHERE action_key=? AND status IN ('WRITE_UNCERTAIN','VERIFIED','REVIEW')",
                (action_key,),
            ).rowcount
            if changed != 1:
                raise ValueError("video_create_not_claimed")
