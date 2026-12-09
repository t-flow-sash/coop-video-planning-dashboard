"""Dialog service entrypoint.

Modes: health, baseline, shadow, poll-once, live. An existing bridge.db is
migrated in place. Baseline rows are never deleted.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

SCHEMA_VERSION = 2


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
        connection.execute(
            "INSERT OR REPLACE INTO service_meta(key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        count = connection.execute("SELECT COUNT(*) FROM seen_comment").fetchone()
    return 0 if count is None else int(count[0])


def actor_pins() -> tuple[int, int]:
    human = int(os.environ.get("DIALOG_HUMAN_USER_ID", "1"))
    bot = int(os.environ.get("DIALOG_BOT_USER_ID", "2"))
    if human == bot or human < 1 or bot < 1:
        raise ValueError("actor_pins_invalid")
    return human, bot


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

            identity = VikunjaV2Client(
                os.environ.get("VIKUNJA_URL", "http://127.0.0.1:3456"),
                os.environ["VIKUNJA_TOKEN"],
                project_id=int(os.environ.get("VIKUNJA_PROJECT_ID", "3")),
                view_id=int(os.environ.get("VIKUNJA_VIEW_ID", "16")),
            ).current_user()
        return json.dumps(health(database, identity=identity))
    if command == "shadow":
        migrate(database)
        return json.dumps({"outcome": "shadow", "submitted": 0, "command": "shadow"})
    if command not in {"baseline", "poll-once", "live", "poll"}:
        raise ValueError("command_unknown")
    from app.vikunja_agent_bridge.cli import build_runtime

    runtime = build_runtime(database)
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
