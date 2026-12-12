"""Dialog service entrypoint.

Modes: health, baseline, shadow, poll-once, live. An existing bridge.db is
migrated in place. Baseline rows are never deleted.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Protocol

SCHEMA_VERSION = 4


def sqlite_state_digest(database: Path) -> str:
    """Digest complete logical SQLite state, independent of page layout/WAL."""
    if not database.exists():
        return "missing"
    with sqlite3.connect(database) as connection:
        schema_version = int(connection.execute("PRAGMA schema_version").fetchone()[0])
        schema_objects = [
            (str(row[0]), str(row[1]), str(row[2] or ""))
            for row in connection.execute(
                "SELECT type,name,sql FROM sqlite_master "
                "WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"
            )
        ]
        tables = [name for kind, name, _sql in schema_objects if kind == "table"]
        rows_by_table: list[object] = []
        for table in tables:
            columns = [str(row[1]) for row in connection.execute(f'PRAGMA table_info("{table}")')]
            order = ",".join(f'"{column}"' for column in columns)
            rows = [
                tuple(row)
                for row in connection.execute(f'SELECT {order} FROM "{table}" ORDER BY {order}')
            ]
            rows_by_table.append((table, rows))
    return hashlib.sha256(
        json.dumps(
            (schema_version, schema_objects, rows_by_table),
            default=str,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


class ActorEvidence(Protocol):
    def current_user(self) -> dict[str, object]: ...

    def project_actor_ids(self, project_id: int) -> set[int]: ...


def migrate(database: Path) -> int:
    database.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(database) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS seen_comment (
                comment_id INTEGER PRIMARY KEY,
                task_id INTEGER NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS task_session (
                task_id INTEGER PRIMARY KEY,
                session_id TEXT NOT NULL UNIQUE
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS dialog_run (
                admission_key TEXT PRIMARY KEY,
                task_id INTEGER NOT NULL,
                run_id TEXT NOT NULL,
                delivered INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS service_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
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
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS comment_admission (
                instance_key TEXT NOT NULL, comment_id INTEGER NOT NULL,
                task_id INTEGER NOT NULL, status TEXT NOT NULL, error TEXT,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(instance_key, comment_id)
            );
            CREATE TABLE IF NOT EXISTS draft_binding (
                draft_id TEXT PRIMARY KEY, recipient TEXT NOT NULL,
                thread_id TEXT NOT NULL, inbound_id TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS case_binding (
                coop_task_id INTEGER PRIMARY KEY, deliverable_key TEXT NOT NULL UNIQUE,
                video_task_id INTEGER NOT NULL, package_master_id INTEGER,
                delivery_kind TEXT NOT NULL, attestation TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS send_intent_v2 (
                action_key TEXT PRIMARY KEY, task_id INTEGER NOT NULL,
                approval_id TEXT NOT NULL, draft_id TEXT NOT NULL,
                actor_id INTEGER NOT NULL, payload_hash TEXT NOT NULL,
                thread_id TEXT NOT NULL, recipient TEXT NOT NULL,
                inbound_id TEXT NOT NULL, approval_json TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('RECORDED','SEND_UNCERTAIN','SENT')),
                message_id TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(task_id, approval_id, draft_id)
            );
            CREATE TABLE IF NOT EXISTS calendar_write (
                action_key TEXT PRIMARY KEY, event_id TEXT NOT NULL,
                projection_json TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('RECORDED','WRITE_UNCERTAIN','VERIFIED')),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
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
        connection.execute(
            "INSERT OR REPLACE INTO service_meta(key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        count = connection.execute("SELECT COUNT(*) FROM seen_comment").fetchone()
    return 0 if count is None else int(count[0])


def actor_pins() -> tuple[int, int]:
    human = int(os.environ.get("DIALOG_HUMAN_USER_ID", "1"))
    bot = int(os.environ.get("DIALOG_BOT_USER_ID", "2"))
    if human != 1 or human == bot or bot < 1:
        raise ValueError("actor_pins_invalid")
    return human, bot


def actor_preflight(client: ActorEvidence, *, human: int, bot: int, project_id: int) -> None:
    identity = client.current_user()
    if identity.get("id") != bot or identity.get("is_admin") is True:
        raise ValueError("bot_identity_mismatch")
    actors = client.project_actor_ids(project_id)
    if human not in actors:
        raise ValueError("human_identity_missing")


def health(database: Path, *, identity: dict[str, object] | None = None) -> dict[str, object]:
    seen = migrate(database)
    human, bot = actor_pins()
    if identity is not None and identity.get("id") != bot:
        raise ValueError("bot_identity_mismatch")
    if os.environ.get("DIALOG_REQUIRE_IDENTITY") == "1" and identity is None:
        raise ValueError("bot_identity_missing")
    return {
        "outcome": "ok",
        "command": "health",
        "schema_version": SCHEMA_VERSION,
        "seen_comments": seen,
        "human_user_id": human,
        "bot_user_id": bot,
        "source_sha": os.environ.get("DIALOG_SOURCE_SHA", ""),
        "vikunja_url": os.environ.get("VIKUNJA_URL", "http://127.0.0.1:3456"),
        "hermes_url": os.environ.get("HERMES_RUNS_URL", "http://127.0.0.1:8642/p/coop-dialog"),
    }


def dispatch(argv: list[str]) -> str:
    command = argv[0] if argv else "health"
    database = Path(os.environ["DIALOG_STATE_DB"])
    if command == "health":
        identity = None
        if os.environ.get("DIALOG_REQUIRE_IDENTITY") == "1":
            from app.vikunja_agent_bridge.vikunja_v2 import VikunjaV2Client

            client = VikunjaV2Client(
                os.environ.get("VIKUNJA_URL", "http://127.0.0.1:3456"),
                os.environ["VIKUNJA_TOKEN"],
                project_id=int(os.environ.get("VIKUNJA_PROJECT_ID", "3")),
                view_id=int(os.environ.get("VIKUNJA_VIEW_ID", "16")),
            )
            human, bot = actor_pins()
            actor_preflight(
                client,
                human=human,
                bot=bot,
                project_id=int(os.environ.get("VIKUNJA_PROJECT_ID", "3")),
            )
            identity = client.current_user()
        return json.dumps(health(database, identity=identity))
    if command not in {"baseline", "shadow", "poll-once", "live", "poll"}:
        raise ValueError("command_unknown")
    from app.vikunja_agent_bridge.cli import build_runtime

    shadow_before = sqlite_state_digest(database) if command == "shadow" else ""
    runtime = build_runtime(database)
    if command == "shadow":
        result = runtime.shadow()
        if sqlite_state_digest(database) != shadow_before:
            raise ValueError("shadow_database_mutated")
        return json.dumps({"outcome": "shadow", "command": "shadow", **result})
    if command == "baseline":
        runtime.baseline()
    else:
        runtime.poll()
        runtime.deliver()
    return json.dumps({"outcome": "ok", "command": command})


def main() -> int:
    try:
        print(dispatch(sys.argv[1:]))
    except (KeyError, ValueError, OSError) as error:
        print(json.dumps({"outcome": "error", "reason": error.__class__.__name__}))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
