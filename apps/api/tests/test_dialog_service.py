from __future__ import annotations

import json
import sqlite3

import pytest

from app.vikunja_agent_bridge.service import actor_preflight, dispatch, migrate, sqlite_state_digest

pytestmark = pytest.mark.no_db


def _legacy_db(path, count: int = 177) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE seen_comment (comment_id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL)"
        )
        connection.executemany(
            "INSERT INTO seen_comment(comment_id, task_id) VALUES (?, 28)",
            [(item,) for item in range(1, count + 1)],
        )


def test_explicit_migration_preserves_legacy_db(tmp_path, monkeypatch) -> None:
    database = tmp_path / "bridge.db"
    _legacy_db(database)
    monkeypatch.setenv("DIALOG_STATE_DB", str(database))
    monkeypatch.setenv("DIALOG_SOURCE_SHA", "a" * 40)

    payload = json.loads(dispatch(["migrate"]))

    assert payload["seen_comments"] == 177
    assert payload["command"] == "migrate"
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM seen_comment").fetchone()[0] == 177
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {
            "calendar_write",
            "case_binding",
            "comment_admission",
            "draft_binding",
            "send_intent_v2",
            "task_mute_state",
        } <= tables


def test_shadow_reads_live_dependencies_without_submission(tmp_path, monkeypatch) -> None:
    database = tmp_path / "bridge.db"
    _legacy_db(database, 1)
    migrate(database)
    bindings = tmp_path / "bindings.json"
    bindings.write_text("[]")
    bindings.chmod(0o600)
    credential = tmp_path / "gmail-authorized-user.json"
    credential.write_text(
        json.dumps({"client_id": "client", "client_secret": "secret", "refresh_token": "refresh"})
    )
    credential.chmod(0o600)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO baseline_generation(instance_key,generation,state,cutoff,"
            "inventory_digest,binding_inventory_digest,source_sha,denominator,"
            "task_denominator,raw_input_denominator,watermarks_json,runs_at_seal,"
            "drafts_at_seal,approvals_at_seal,outbox_at_seal,sealed_at) "
            "VALUES ('local',1,'SEALED',1,?,?,?,1,1,1,'{}',0,0,0,0,CURRENT_TIMESTAMP)",
            ("a" * 64, "b" * 64, "b" * 40),
        )
    monkeypatch.setenv("DIALOG_STATE_DB", str(database))
    monkeypatch.setenv("DIALOG_SOURCE_SHA", "b" * 40)
    monkeypatch.setenv("DIALOG_CEREMONY_ID", "ceremony-shadow-0001")
    monkeypatch.setenv("DIALOG_BINDINGS_PATH", str(bindings))
    monkeypatch.setenv("GMAIL_AUTHORIZED_USER_PATH", str(credential))
    monkeypatch.setenv("DIALOG_CREDENTIAL_MODE", "600")
    for key, value in {
        "VIKUNJA_URL": "http://127.0.0.1:3456",
        "HERMES_RUNS_URL": "http://127.0.0.1:8642/p/coop-dialog",
        "VIKUNJA_PROJECT_ID": "3",
        "VIKUNJA_VIEW_ID": "16",
        "VIKUNJA_VIDEO_PROJECT_ID": "2",
        "VIKUNJA_VIDEO_VIEW_ID": "9",
        "VIKUNJA_VIDEO_BUCKET_ID": "7",
        "VIKUNJA_MUTE_LABEL_ID": "4",
        "DIALOG_HUMAN_USER_ID": "1",
        "DIALOG_BOT_USER_ID": "2",
        "GMAIL_SOURCE_ID": "primary",
        "GMAIL_ACCOUNT_SHA256": "c" * 64,
        "VIKUNJA_TOKEN": "token",
        "HERMES_API_KEY": "key",
        "GOOGLE_CALENDAR_ID": "calendar",
    }.items():
        monkeypatch.setenv(key, value)

    class ShadowRuntime:
        def shadow(self) -> dict[str, int]:
            return {
                key: 0
                for key in (
                    "comments",
                    "inbounds",
                    "bindings",
                    "package_bindings",
                    "mute",
                    "transitions",
                    "send_ready",
                    "approvals",
                    "send_uncertain",
                    "submitted",
                    "writes",
                    "outbox",
                    "provider_mutations",
                    "calendar_writes",
                    "vikunja_writes",
                    "hermes_writes",
                    "gmail_business_writes",
                )
            }

    monkeypatch.setattr(
        "app.vikunja_agent_bridge.cli.build_runtime", lambda _database: ShadowRuntime()
    )

    payload = json.loads(dispatch(["shadow"]))

    assert payload["outcome"] == "shadow"
    assert payload["submitted"] == 0
    assert payload["comments"] == 0
    assert payload["baseline_generation"] == 1


def test_v4_to_v9_state_migration_preserves_binding_and_allows_package_master(tmp_path) -> None:
    database = tmp_path / "bridge.db"
    _legacy_db(database, 3)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE case_binding (coop_task_id INTEGER PRIMARY KEY, "
            "deliverable_key TEXT NOT NULL UNIQUE, video_task_id INTEGER NOT NULL, "
            "package_master_id INTEGER, delivery_kind TEXT NOT NULL, attestation TEXT NOT NULL, "
            "created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        connection.execute(
            "INSERT INTO case_binding(coop_task_id,deliverable_key,video_task_id,"
            "package_master_id,delivery_kind,attestation) "
            "VALUES (28,'legacy',12,NULL,'dedicated',?)",
            ("a" * 64,),
        )
        connection.execute("PRAGMA user_version=4")

    assert migrate(database) == 3
    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (9,)
        assert connection.execute(
            "SELECT coop_task_id,deliverable_key,video_task_id FROM case_binding"
        ).fetchone() == (28, "legacy", 12)
        connection.execute(
            "INSERT INTO case_binding(coop_task_id,deliverable_key,video_task_id,"
            "package_master_id,delivery_kind,attestation) "
            "VALUES (29,'package',NULL,NULL,'package_master',?)",
            ("b" * 64,),
        )


def test_state_newer_than_runtime_is_rejected_without_mutation(tmp_path) -> None:
    database = tmp_path / "bridge.db"
    _legacy_db(database, 1)
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA user_version=10")
    before = database.read_bytes()
    with pytest.raises(ValueError, match="state_schema_newer_than_runtime"):
        migrate(database)
    assert database.read_bytes() == before


def test_shadow_rejects_runtime_build_state_mutation_with_same_row_count(
    tmp_path, monkeypatch
) -> None:
    database = tmp_path / "bridge.db"
    _legacy_db(database, 1)
    monkeypatch.setenv("DIALOG_STATE_DB", str(database))

    class ShadowRuntime:
        def shadow(self) -> dict[str, int]:
            return {"comments": 1, "submitted": 0, "writes": 0}

    def mutating_builder(_database):
        with sqlite3.connect(database) as connection:
            connection.execute("UPDATE seen_comment SET task_id=29 WHERE comment_id=1")
        return ShadowRuntime()

    monkeypatch.setattr("app.vikunja_agent_bridge.cli.build_runtime", mutating_builder)

    with pytest.raises(ValueError, match="shadow_database_mutated"):
        dispatch(["shadow"])


def test_shadow_digest_covers_schema_and_index_mutation(tmp_path) -> None:
    database = tmp_path / "bridge.db"
    _legacy_db(database, 1)
    before = sqlite_state_digest(database)

    with sqlite3.connect(database) as connection:
        connection.execute("CREATE INDEX unexpected_shadow_index ON seen_comment(task_id)")

    assert sqlite_state_digest(database) != before


class ActorEvidence:
    def __init__(self, current: dict[str, object], owner: object) -> None:
        self.current = current
        self.owner = owner
        self.calls: list[object] = []

    def current_user(self) -> dict[str, object]:
        self.calls.append("current_user")
        return self.current

    def project_owner_id(self, project_id: int) -> object:
        assert project_id == 3
        self.calls.append(("project_owner_id", project_id))
        return self.owner


def test_actor_preflight_requires_bot_token_and_current_human_evidence() -> None:
    evidence = ActorEvidence({"id": 2, "is_admin": False}, 1)
    actor_preflight(evidence, human=1, bot=2, project_id=3)
    assert evidence.calls == ["current_user", ("project_owner_id", 3)]


@pytest.mark.parametrize(
    ("current", "owner", "human", "bot", "reason"),
    [
        ({"id": 1, "is_admin": False}, 1, 1, 2, "bot_identity_mismatch"),
        ({"id": 2, "is_admin": True}, 1, 1, 2, "bot_identity_mismatch"),
        ({"id": 2}, 1, 1, 2, "bot_identity_mismatch"),
        ({"id": True, "is_admin": False}, 1, 1, 2, "bot_identity_mismatch"),
        ({"id": 2, "is_admin": False}, None, 1, 2, "human_identity_mismatch"),
        ({"id": 2, "is_admin": False}, True, 1, 2, "human_identity_mismatch"),
        ({"id": 2, "is_admin": False}, 2, 1, 2, "human_identity_mismatch"),
        ({"id": 2, "is_admin": False}, 1, 2, 2, "actor_pins_invalid"),
    ],
)
def test_actor_preflight_rejects_malformed_missing_admin_or_duplicate_pins(
    current: dict[str, object], owner: object, human: int, bot: int, reason: str
) -> None:
    with pytest.raises(ValueError, match=reason):
        actor_preflight(ActorEvidence(current, owner), human=human, bot=bot, project_id=3)
