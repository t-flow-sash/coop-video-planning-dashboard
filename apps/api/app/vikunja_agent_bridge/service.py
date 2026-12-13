"""Dialog service entrypoint.

Modes: health, baseline, shadow, poll-once, live. An existing bridge.db is
migrated in place. Baseline rows are never deleted.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Protocol

SCHEMA_VERSION = 9


def _execute_script_transactional(connection: sqlite3.Connection, script: str) -> None:
    statement = ""
    for line in script.splitlines():
        statement += line + "\n"
        if sqlite3.complete_statement(statement):
            sql = statement.strip().removesuffix(";").strip()
            if sql:
                connection.execute(sql)
            statement = ""
    if statement.strip():
        raise ValueError("migration_script_incomplete")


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

    def project_owner_id(self, project_id: int) -> int: ...


def migrate(database: Path) -> int:
    database.parent.mkdir(parents=True, exist_ok=True)
    before_digest = sqlite_state_digest(database)
    with sqlite3.connect(database) as connection:
        current_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if current_version > SCHEMA_VERSION:
            raise ValueError("state_schema_newer_than_runtime")
        connection.execute("BEGIN IMMEDIATE")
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
        _execute_script_transactional(
            connection,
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
                generation INTEGER PRIMARY KEY,
                activation_sha256 TEXT NOT NULL,
                external_writes INTEGER NOT NULL DEFAULT 0,
                partner_sends INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS activation_generation (
                generation INTEGER PRIMARY KEY,
                ceremony_id TEXT NOT NULL UNIQUE,
                source_sha TEXT NOT NULL,
                activation_sha256 TEXT NOT NULL UNIQUE,
                receipt_bundle_sha256 TEXT NOT NULL,
                state_digest TEXT NOT NULL,
                binding_digest TEXT NOT NULL,
                credential_fingerprint TEXT NOT NULL,
                baseline_instance_key TEXT NOT NULL,
                baseline_generation INTEGER NOT NULL,
                max_external_writes INTEGER NOT NULL,
                max_partner_sends INTEGER NOT NULL,
                activated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS runtime_execution (
                execution_id TEXT PRIMARY KEY,
                generation INTEGER NOT NULL REFERENCES activation_generation(generation),
                state TEXT NOT NULL CHECK(state IN ('OPEN','CLOSED','ABORTED')),
                started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                finished_at TEXT
            );
            CREATE TABLE IF NOT EXISTS provider_mutation (
                mutation_key TEXT PRIMARY KEY,
                generation INTEGER NOT NULL REFERENCES activation_generation(generation),
                provider TEXT NOT NULL,
                operation TEXT NOT NULL,
                target_key TEXT NOT NULL,
                request_sha256 TEXT NOT NULL,
                status TEXT NOT NULL CHECK(
                    status IN ('RECORDED','WRITE_UNCERTAIN','VERIFIED','REVIEW')
                ),
                provider_receipt TEXT,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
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
            CREATE TABLE IF NOT EXISTS state_migration (
                from_version INTEGER NOT NULL, to_version INTEGER NOT NULL,
                before_digest TEXT NOT NULL, applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(from_version,to_version)
            );
            """,
        )
        budget_columns = {
            str(row[1]) for row in connection.execute("PRAGMA table_info(runtime_write_budget)")
        }
        if "run_id" in budget_columns:
            connection.execute("DROP TABLE runtime_write_budget")
            connection.execute(
                "CREATE TABLE runtime_write_budget (generation INTEGER PRIMARY KEY, "
                "activation_sha256 TEXT NOT NULL, external_writes INTEGER NOT NULL DEFAULT 0, "
                "partner_sends INTEGER NOT NULL DEFAULT 0)"
            )
        review_columns = {
            str(row[1]) for row in connection.execute("PRAGMA table_info(review_ledger)")
        }
        if "body_sha256" not in review_columns:
            connection.execute("ALTER TABLE review_ledger ADD COLUMN body_sha256 TEXT")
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
            _execute_script_transactional(
                connection,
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
                """,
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
    if (
        isinstance(human, bool)
        or not isinstance(human, int)
        or human <= 0
        or isinstance(bot, bool)
        or not isinstance(bot, int)
        or bot <= 0
        or human == bot
        or isinstance(project_id, bool)
        or not isinstance(project_id, int)
        or project_id <= 0
    ):
        raise ValueError("actor_pins_invalid")
    identity = client.current_user()
    current_id = identity.get("id") if isinstance(identity, dict) else None
    if (
        isinstance(current_id, bool)
        or not isinstance(current_id, int)
        or current_id != bot
        or identity.get("is_admin") is not False
    ):
        raise ValueError("bot_identity_mismatch")
    owner_id = client.project_owner_id(project_id)
    if isinstance(owner_id, bool) or not isinstance(owner_id, int) or owner_id != human:
        raise ValueError("human_identity_mismatch")


def all_relation_ids(task: dict[str, object]) -> set[int]:
    groups = task.get("related_tasks")
    if not isinstance(groups, dict) or not all(isinstance(kind, str) for kind in groups):
        raise ValueError("relations_unavailable")
    found: set[int] = set()
    for rows in groups.values():
        if not isinstance(rows, list):
            raise ValueError("relations_unavailable")
        for row in rows:
            other = row.get("id") if isinstance(row, dict) else None
            if (
                isinstance(other, bool)
                or not isinstance(other, int)
                or other <= 0
                or other in found
            ):
                raise ValueError("relations_unavailable")
            found.add(other)
    return found


def provider_health_attestation(database: Path, client: Any) -> dict[str, object]:
    from app.vikunja_agent_bridge.bindings import BindingStore, CaseBinding
    from app.vikunja_agent_bridge.calendar_transport import GoogleCalendarClient
    from app.vikunja_agent_bridge.gmail_transport import HttpGmailTransport
    from app.vikunja_agent_bridge.hermes_client import HermesProfileClient

    api = client
    project_id = int(os.environ["VIKUNJA_PROJECT_ID"])
    video_project_id = int(os.environ["VIKUNJA_VIDEO_PROJECT_ID"])
    tasks = api.list_project_tasks(project_id)
    if not tasks:
        raise ValueError("project_inventory_empty")
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as connection:
        review_rows = connection.execute(
            "SELECT event_key,task_id,vikunja_comment_id,body_sha256,status FROM review_ledger "
            "WHERE status IN ('MATERIALIZED','DRIFT') ORDER BY event_key"
        ).fetchall()
    if review_rows:
        if any(str(row[4]) == "DRIFT" for row in review_rows):
            raise ValueError("review_materialization_drift")
        comments = api.list_project_comments(project_id)
        bot_id = int(os.environ["DIALOG_BOT_USER_ID"])
        for event_key, task_id, comment_id, body_sha256, _status in review_rows:
            marked = [
                item for item in comments if f"Event-Key: {event_key}" in item.text.splitlines()
            ]
            canonical = [
                item
                for item in marked
                if item.task_id == task_id
                and item.comment_id == comment_id
                and item.actor_id == bot_id
                and not item.imported
                and item.provenance_valid
                and hashlib.sha256(item.text.encode()).hexdigest() == body_sha256
            ]
            if len(marked) != 1 or len(canonical) != 1:
                raise ValueError("review_materialization_drift")
    video_tasks = api.list_project_tasks(video_project_id)
    video_task_ids = {item.get("id") for item in video_tasks if isinstance(item, dict)}
    if len(video_task_ids) != len(video_tasks) or any(
        not isinstance(item, int) or isinstance(item, bool) or item <= 0 for item in video_task_ids
    ):
        raise ValueError("video_task_inventory_invalid")
    labels = api.list_labels()
    mute_id = int(os.environ["VIKUNJA_MUTE_LABEL_ID"])
    mute = [item for item in labels if item.get("id") == mute_id and item.get("title") == "mute"]
    if len(mute) != 1:
        raise ValueError("mute_label_identity_mismatch")
    bindings_path = Path(os.environ["DIALOG_BINDINGS_PATH"])
    from app.vikunja_agent_bridge.safety import load_binding_inventory

    inventory = load_binding_inventory(bindings_path)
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

    def related(task: dict[str, object], kind: str, other: int) -> bool:
        all_relation_ids(task)
        groups = task.get("related_tasks")
        rows = groups.get(kind) if isinstance(groups, dict) else None
        return isinstance(rows, list) and any(
            isinstance(row, dict) and row.get("id") == other for row in rows
        )

    if not all(isinstance(raw, dict) for raw in inventory):
        raise ValueError("binding_inventory_invalid")
    parsed_bindings = [CaseBinding(**raw) for raw in inventory]
    BindingStore._validate_topology(parsed_bindings)
    inventory_ids = [binding.coop_task_id for binding in parsed_bindings]
    if len(inventory_ids) != len(set(inventory_ids)) or not set(inventory_ids).issubset(persisted):
        raise ValueError("binding_inventory_drift")
    for binding in parsed_bindings:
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
    effective_bindings = [
        CaseBinding(
            identifier,
            str(values[0]),
            None if values[1] is None else int(values[1]),
            None if values[2] is None else int(values[2]),
            str(values[3]),
        )
        for identifier, values in persisted.items()
    ]
    BindingStore._validate_topology(effective_bindings)
    if any(
        binding.attestation != persisted[binding.coop_task_id][4] for binding in effective_bindings
    ):
        raise ValueError("binding_inventory_drift")
    for binding in effective_bindings:
        coop = api.get_task(binding.coop_task_id)
        if coop.get("project_id") != project_id:
            raise ValueError("binding_project_mismatch")
        coop_relations = all_relation_ids(coop)
        if binding.delivery_kind == "package_master":
            if binding.video_task_id is not None:
                raise ValueError("package_master_video_forbidden")
            if coop_relations & video_task_ids:
                raise ValueError("package_master_video_relation_forbidden")
            for video_task_id in video_task_ids:
                video = api.get_task(video_task_id)
                if binding.coop_task_id in all_relation_ids(video):
                    raise ValueError("package_master_video_relation_forbidden")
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
            if (
                master.get("id") != binding.package_master_id
                or master.get("project_id") != project_id
            ):
                raise ValueError("package_master_binding_mismatch")
            if not related(master, "subtask", binding.coop_task_id) or not related(
                coop, "parenttask", binding.package_master_id
            ):
                raise ValueError("package_relation_mismatch")
            if binding.video_task_id in all_relation_ids(
                master
            ) or binding.package_master_id in all_relation_ids(video):
                raise ValueError("package_master_video_relation_forbidden")
    from app.vikunja_agent_bridge.safety import gmail_credential_snapshot

    credential = gmail_credential_snapshot(dict(os.environ))
    gmail = HttpGmailTransport(
        credential_snapshot=credential,
        expected_credential_digest=credential.digest,
    )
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


def health(
    database: Path,
    *,
    identity: dict[str, object] | None = None,
    require_activation: bool = True,
) -> dict[str, object]:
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
        for table in ("send_intent_v2", "calendar_write", "due_action", "video_create_action"):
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
                "SELECT COUNT(*) FROM review_ledger WHERE status != 'MATERIALIZED'"
            ).fetchone()[0]
        )
        if pending_reviews:
            raise ValueError("review_ledger_unresolved")
        open_admissions = int(
            connection.execute(
                "SELECT COUNT(*) FROM comment_admission WHERE status NOT IN ('DONE','IGNORED')"
            ).fetchone()[0]
        )
        if open_admissions:
            raise ValueError("comment_admission_unresolved")
        undelivered_runs = int(
            connection.execute("SELECT COUNT(*) FROM dialog_run WHERE delivered != 1").fetchone()[0]
        )
        if undelivered_runs:
            raise ValueError("dialog_run_undelivered")
        provider_mutations = int(
            connection.execute(
                "SELECT COUNT(*) FROM provider_mutation WHERE status != 'VERIFIED'"
            ).fetchone()[0]
        )
        if provider_mutations:
            raise ValueError("provider_mutation_unresolved")
    human, bot = actor_pins()
    if identity is None:
        raise ValueError("bot_identity_missing")
    if identity.get("id") != bot or identity.get("is_admin") is True:
        raise ValueError("bot_identity_mismatch")
    source_sha = os.environ.get("DIALOG_SOURCE_SHA", "")
    quarantine_path = Path(os.environ.get("DIALOG_QUARANTINE_PATH", ""))
    quarantined = quarantine_path.exists()
    from app.vikunja_agent_bridge.safety import RuntimeGate

    activation: dict[str, object]
    if require_activation:
        activation = RuntimeGate(
            database,
            os.environ.get("DIALOG_ACTIVATION_PATH", ""),
            quarantine_path,
            source_sha,
            bindings_path=os.environ.get("DIALOG_BINDINGS_PATH", ""),
            environment=dict(os.environ),
            activation_owner_uid=os.geteuid(),
            activation_owner_gid=os.getegid(),
            receipt_directory=os.environ.get("DIALOG_RECEIPT_DIR"),
            evidence_mode=int(os.environ.get("DIALOG_EVIDENCE_MODE", "600"), 8),
        ).status()
    else:
        activation = {"armed": False, "kill_switch": True}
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
    ceremony_id = os.environ.get("DIALOG_CEREMONY_ID", "")
    if ceremony_id and re.fullmatch(r"[A-Za-z0-9_.:-]{16,120}", ceremony_id) is None:
        raise ValueError("ceremony_id_invalid")
    if command == "migrate":
        payload: dict[str, object] = {
            "outcome": "ok",
            "command": "migrate",
            "seen_comments": migrate(database),
        }
        if ceremony_id:
            payload["ceremony_id"] = ceremony_id
        return json.dumps(payload)
    if command == "activation-context":
        from app.vikunja_agent_bridge.safety import (
            binding_digest,
            control_state_digest,
            credential_fingerprint,
        )

        with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as connection:
            rows = connection.execute(
                "SELECT instance_key,generation,watermarks_json FROM baseline_generation "
                "WHERE state='SEALED'"
            ).fetchall()
        if len(rows) != 1:
            raise ValueError("baseline_not_sealed")
        return json.dumps(
            {
                "outcome": "ok",
                "command": command,
                "ceremony_id": ceremony_id,
                "state_digest": control_state_digest(database),
                "binding_digest": binding_digest(Path(os.environ["DIALOG_BINDINGS_PATH"])),
                "watermark_digest": hashlib.sha256(
                    json.dumps(
                        json.loads(str(rows[0][2])), sort_keys=True, separators=(",", ":")
                    ).encode()
                ).hexdigest(),
                "credential_fingerprint": credential_fingerprint(dict(os.environ)),
                "baseline_instance_key": str(rows[0][0]),
                "baseline_generation": int(rows[0][1]),
            }
        )
    if command == "register-activation":
        from app.vikunja_agent_bridge.safety import register_activation

        register_activation(
            database,
            Path(os.environ["DIALOG_ACTIVATION_PATH"]),
            Path(os.environ["DIALOG_BINDINGS_PATH"]),
            expected_source_sha=os.environ["DIALOG_SOURCE_SHA"],
            environment=dict(os.environ),
        )
        return json.dumps({"outcome": "ok", "command": command, "ceremony_id": ceremony_id})
    if command == "activation-smoke":
        from app.vikunja_agent_bridge.cli import build_runtime
        from app.vikunja_agent_bridge.safety import RuntimeGate

        gate = RuntimeGate(
            database,
            os.environ["DIALOG_ACTIVATION_PATH"],
            os.environ["DIALOG_QUARANTINE_PATH"],
            os.environ["DIALOG_SOURCE_SHA"],
            bindings_path=os.environ["DIALOG_BINDINGS_PATH"],
            environment=dict(os.environ),
            activation_owner_uid=os.geteuid(),
            activation_owner_gid=os.getegid(),
            receipt_directory=os.environ.get("DIALOG_RECEIPT_DIR"),
            evidence_mode=int(os.environ.get("DIALOG_EVIDENCE_MODE", "600"), 8),
        )
        registered = gate.assert_registered_quarantined()
        before = sqlite_state_digest(database)
        runtime = build_runtime(database)
        result = runtime.shadow()
        zero_fields = (
            "outbox",
            "send_ready",
            "send_uncertain",
            "writes",
            "submitted",
            "approvals",
            "transitions",
            "provider_mutations",
            "calendar_writes",
            "vikunja_writes",
            "hermes_writes",
            "gmail_business_writes",
        )
        if sqlite_state_digest(database) != before:
            raise ValueError("activation_smoke_database_mutated")
        if any(result.get(key) != 0 for key in zero_fields):
            raise ValueError("activation_smoke_write_attempt")
        attempts = runtime.gate.mutation_attempts
        measured_keys = (
            "outbox",
            "send_ready",
            "send_uncertain",
            "writes",
            "provider_mutations",
            "calendar_writes",
            "vikunja_writes",
            "hermes_writes",
            "gmail_business_writes",
        )
        if any(
            key not in result or isinstance(result[key], bool) or not isinstance(result[key], int)
            for key in measured_keys
        ):
            raise ValueError("activation_smoke_counter_invalid")
        measured = {key: result[key] for key in measured_keys}
        if any(measured.values()) or any(attempts.values()):
            raise ValueError("activation_smoke_transport_mutation_attempt")
        return json.dumps(
            {
                "schema": 1,
                "outcome": "ok",
                "command": command,
                "ceremony_id": ceremony_id,
                **registered,
                **measured,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
    if command in {"health", "preflight"}:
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
        base = health(database, identity=identity, require_activation=command == "health")
        base["command"] = command
        if ceremony_id:
            base["ceremony_id"] = ceremony_id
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
        from app.vikunja_agent_bridge.safety import (
            binding_digest,
            control_state_digest,
            credential_fingerprint,
            shadow_receipt_bytes,
            validate_shadow_receipt,
        )

        with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as connection:
            baseline = connection.execute(
                "SELECT instance_key,generation,source_sha,watermarks_json "
                "FROM baseline_generation WHERE state='SEALED'"
            ).fetchall()
        if len(baseline) != 1 or str(baseline[0][2]) != os.environ["DIALOG_SOURCE_SHA"]:
            raise ValueError("shadow_baseline_invalid")
        watermarks = json.loads(str(baseline[0][3]))
        receipt: dict[str, object] = {
            "schema": 1,
            "outcome": "shadow",
            "command": "shadow",
            "ceremony_id": ceremony_id,
            "source_sha": os.environ["DIALOG_SOURCE_SHA"],
            "baseline_instance_key": str(baseline[0][0]),
            "baseline_generation": int(baseline[0][1]),
            "mapping_digest": binding_digest(Path(os.environ["DIALOG_BINDINGS_PATH"])),
            "watermark_digest": hashlib.sha256(
                json.dumps(watermarks, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest(),
            "state_digest": control_state_digest(database),
            "credential_fingerprint": credential_fingerprint(dict(os.environ)),
            **result,
        }
        encoded = shadow_receipt_bytes(receipt)
        validate_shadow_receipt(encoded)
        return encoded.decode().removesuffix("\n")
    if command == "baseline":
        receipt = runtime.baseline()
        return json.dumps(
            {"outcome": "ok", "command": command, **receipt, "ceremony_id": ceremony_id}
        )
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
