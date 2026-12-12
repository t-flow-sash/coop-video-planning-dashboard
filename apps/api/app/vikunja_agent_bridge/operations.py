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
