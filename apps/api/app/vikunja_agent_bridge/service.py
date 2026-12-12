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
from typing import Any, Protocol

SCHEMA_VERSION = 7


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
    before_digest = sqlite_state_digest(database)
    with sqlite3.connect(database) as connection:
        current_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if current_version > SCHEMA_VERSION:
            raise ValueError("state_schema_newer_than_runtime")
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
                receipt TEXT, PRIMARY KEY(action_key,leg_key),
                FOREIGN KEY(action_key) REFERENCES due_action(action_key)
            );
            CREATE TABLE IF NOT EXISTS runtime_write_budget (
                run_id TEXT NOT NULL, generation INTEGER NOT NULL,
                external_writes INTEGER NOT NULL DEFAULT 0,
                partner_sends INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(run_id,generation)
            );
            CREATE TABLE IF NOT EXISTS state_migration (
                from_version INTEGER NOT NULL, to_version INTEGER NOT NULL,
                before_digest TEXT NOT NULL, applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(from_version,to_version)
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
        due_columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(due_action)")}
        if "coop_task_id" not in due_columns:
            connection.execute("ALTER TABLE due_action ADD COLUMN coop_task_id INTEGER")
            rows = connection.execute("SELECT action_key,payload_json FROM due_action").fetchall()
            for action_key, payload_json in rows:
                payload = json.loads(str(payload_json))
                task_id = payload.get("coop_task_id") if isinstance(payload, dict) else None
                if not isinstance(task_id, int) or task_id <= 0:
                    raise ValueError("due_action_migration_invalid")
                connection.execute(
                    "UPDATE due_action SET coop_task_id=? WHERE action_key=?", (task_id, action_key)
                )
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS due_action_one_open ON due_action(coop_task_id) "
            "WHERE status != 'VERIFIED'"
        )
        case_columns = {
            str(row[1]): int(row[3])
            for row in connection.execute("PRAGMA table_info(case_binding)")
        }
        if case_columns.get("video_task_id") == 1:
            connection.executescript(
                """
                ALTER TABLE case_binding RENAME TO case_binding_legacy_v4;
                CREATE TABLE case_binding (
                    coop_task_id INTEGER PRIMARY KEY, deliverable_key TEXT NOT NULL UNIQUE,
                    video_task_id INTEGER, package_master_id INTEGER,
                    delivery_kind TEXT NOT NULL, attestation TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                INSERT INTO case_binding SELECT * FROM case_binding_legacy_v4;
                DROP TABLE case_binding_legacy_v4;
                """
            )
        connection.execute(
            "INSERT OR REPLACE INTO service_meta(key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        connection.execute(
            "INSERT OR IGNORE INTO state_migration(from_version,to_version,before_digest) "
            "VALUES (?,?,?)",
            (current_version, SCHEMA_VERSION, before_digest),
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


def provider_health_attestation(database: Path, client: Any) -> dict[str, object]:
    from app.vikunja_agent_bridge.bindings import CaseBinding
    from app.vikunja_agent_bridge.calendar_transport import GoogleCalendarClient
    from app.vikunja_agent_bridge.gmail_transport import HttpGmailTransport
    from app.vikunja_agent_bridge.hermes_client import HermesProfileClient

    api = client
    project_id = int(os.environ["VIKUNJA_PROJECT_ID"])
    video_project_id = int(os.environ["VIKUNJA_VIDEO_PROJECT_ID"])
    tasks = api.list_project_tasks(project_id)
    if not tasks:
        raise ValueError("project_inventory_empty")
    labels = api.list_labels()
    mute_id = int(os.environ["VIKUNJA_MUTE_LABEL_ID"])
    mute = [item for item in labels if item.get("id") == mute_id and item.get("title") == "mute"]
    if len(mute) != 1:
        raise ValueError("mute_label_identity_mismatch")
    bindings_path = Path(os.environ["DIALOG_BINDINGS_PATH"])
    inventory = json.loads(bindings_path.read_text(encoding="utf-8"))
    if not isinstance(inventory, list) or not inventory:
        raise ValueError("binding_inventory_invalid")
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as connection:
        persisted = {
            int(row[0]): tuple(row[1:])
            for row in connection.execute(
                "SELECT coop_task_id,deliverable_key,video_task_id,package_master_id,"
                "delivery_kind,attestation FROM case_binding"
            )
        }
    if len(persisted) != len(inventory):
        raise ValueError("binding_inventory_drift")

    def related(task: dict[str, object], kind: str, other: int) -> bool:
        groups = task.get("related_tasks")
        rows = groups.get(kind) if isinstance(groups, dict) else None
        return isinstance(rows, list) and any(
            isinstance(row, dict) and row.get("id") == other for row in rows
        )

    for raw in inventory:
        if not isinstance(raw, dict):
            raise ValueError("binding_inventory_invalid")
        binding = CaseBinding(**raw)
        stored = persisted.get(binding.coop_task_id)
        expected = (
            binding.deliverable_key,
            binding.video_task_id,
            binding.package_master_id,
            binding.delivery_kind,
            binding.attestation,
        )
        if stored != expected:
            raise ValueError("binding_inventory_drift")
        coop = api.get_task(binding.coop_task_id)
        if coop.get("project_id") != project_id:
            raise ValueError("binding_project_mismatch")
        if binding.delivery_kind == "package_master":
            if binding.video_task_id is not None:
                raise ValueError("package_master_video_forbidden")
            continue
        if binding.video_task_id is None:
            raise ValueError("binding_video_missing")
        video = api.get_task(binding.video_task_id)
        if video.get("project_id") != video_project_id:
            raise ValueError("binding_video_project_mismatch")
        if not related(video, "subtask", binding.coop_task_id) or not related(
            coop, "parenttask", binding.video_task_id
        ):
            raise ValueError("binding_relation_mismatch")
        if binding.package_master_id is not None:
            master = api.get_task(binding.package_master_id)
            if not related(master, "subtask", binding.coop_task_id) or not related(
                coop, "parenttask", binding.package_master_id
            ):
                raise ValueError("package_relation_mismatch")
    gmail = HttpGmailTransport()
    gmail.access_token()  # refresh plus live /profile fingerprint attestation
    calendar_id = os.environ["GOOGLE_CALENDAR_ID"]
    GoogleCalendarClient(gmail).attest_calendar(calendar_id)
    capabilities = HermesProfileClient(
        os.environ["HERMES_RUNS_URL"], os.environ["HERMES_API_KEY"]
    ).capabilities()
    features = capabilities.get("features")
    idempotency = features.get("runs_idempotency") if isinstance(features, dict) else None
    if (
        not isinstance(features, dict)
        or features.get("run_submission") is not True
        or not isinstance(idempotency, dict)
        or idempotency.get("durable") is not True
    ):
        raise ValueError("hermes_capabilities_incomplete")
    return {
        "project": project_id,
        "video_project": video_project_id,
        "mute_label": mute_id,
        "bindings": len(inventory),
        "gmail": "attested",
        "calendar": "attested",
        "hermes": "attested",
    }


def health(database: Path, *, identity: dict[str, object] | None = None) -> dict[str, object]:
    if not database.is_file():
        raise ValueError("state_database_missing")
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as connection:
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if version != SCHEMA_VERSION:
            raise ValueError("state_migration_required")
        seen = int(connection.execute("SELECT COUNT(*) FROM seen_comment").fetchone()[0])
        baseline = connection.execute(
            "SELECT COUNT(*) FROM baseline_generation WHERE state='SEALED'"
        ).fetchone()
        if baseline is None or int(baseline[0]) != 1:
            raise ValueError("baseline_not_sealed")
        for table in ("send_intent_v2", "calendar_write", "due_action"):
            status_column = "status"
            unresolved = int(
                connection.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE {status_column} IN "
                    "('SEND_UNCERTAIN','WRITE_UNCERTAIN','RECORDED','RECONCILING','REVIEW')"
                ).fetchone()[0]
            )
            if unresolved:
                raise ValueError(f"{table}_unresolved")
        claimed_approvals = int(
            connection.execute(
                "SELECT COUNT(*) FROM approval_challenge WHERE status='CLAIMED'"
            ).fetchone()[0]
        )
        if claimed_approvals:
            raise ValueError("approval_challenge_unresolved")
        pending_reviews = int(
            connection.execute(
                "SELECT COUNT(*) FROM review_ledger WHERE status='PENDING'"
            ).fetchone()[0]
        )
        if pending_reviews:
            raise ValueError("review_ledger_unresolved")
    human, bot = actor_pins()
    if identity is None:
        raise ValueError("bot_identity_missing")
    if identity.get("id") != bot or identity.get("is_admin") is True:
        raise ValueError("bot_identity_mismatch")
    source_sha = os.environ.get("DIALOG_SOURCE_SHA", "")
    quarantine_path = Path(os.environ.get("DIALOG_QUARANTINE_PATH", ""))
    quarantined = quarantine_path.exists()
    activation_path = Path(os.environ.get("DIALOG_ACTIVATION_PATH", ""))
    try:
        activation = json.loads(activation_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError("activation_invalid") from error
    if not isinstance(activation, dict) or set(activation) != {
        "schema",
        "source_sha",
        "generation",
        "armed",
        "kill_switch",
        "max_external_writes_per_run",
        "max_partner_sends_per_run",
    }:
        raise ValueError("activation_invalid")
    approved_sha = activation.get("source_sha")
    if (
        len(source_sha) != 40
        or source_sha != approved_sha
        or activation.get("schema") != 1
        or not isinstance(activation.get("generation"), int)
        or not isinstance(activation.get("armed"), bool)
        or not isinstance(activation.get("kill_switch"), bool)
    ):
        raise ValueError("release_identity_mismatch")
    return {
        "outcome": "ok",
        "command": "health",
        "schema_version": version,
        "seen_comments": seen,
        "human_user_id": human,
        "bot_user_id": bot,
        "source_sha": source_sha,
        "armed": activation["armed"],
        "kill_switch": activation["kill_switch"],
        "quarantined": quarantined,
        "vikunja_url": os.environ.get("VIKUNJA_URL", "http://127.0.0.1:3456"),
        "hermes_url": os.environ.get("HERMES_RUNS_URL", "http://127.0.0.1:8642/p/coop-dialog"),
    }


def dispatch(argv: list[str]) -> str:
    command = argv[0] if argv else "health"
    database = Path(os.environ["DIALOG_STATE_DB"])
    if command == "migrate":
        return json.dumps(
            {"outcome": "ok", "command": "migrate", "seen_comments": migrate(database)}
        )
    if command == "health":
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
        base = health(database, identity=identity)
        base["checks"] = provider_health_attestation(database, client)
        return json.dumps(base)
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
        receipt = runtime.baseline()
        return json.dumps({"outcome": "ok", "command": command, **receipt})
    else:
        runtime.assert_armed()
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
