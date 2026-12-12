from __future__ import annotations

import json
import sqlite3

import pytest

from app.vikunja_agent_bridge.service import actor_preflight, dispatch, sqlite_state_digest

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


def test_health_reports_baselined_legacy_db(tmp_path, monkeypatch) -> None:
    database = tmp_path / "bridge.db"
    _legacy_db(database)
    monkeypatch.setenv("DIALOG_STATE_DB", str(database))
    monkeypatch.setenv("DIALOG_SOURCE_SHA", "a" * 40)

    payload = json.loads(dispatch(["health"]))

    assert payload["seen_comments"] == 177
    assert payload["schema_version"] >= 2
    assert payload["human_user_id"] == 1
    assert payload["bot_user_id"] == 2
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
    monkeypatch.setenv("DIALOG_STATE_DB", str(database))
    monkeypatch.setenv("DIALOG_SOURCE_SHA", "b" * 40)

    class ShadowRuntime:
        def shadow(self) -> dict[str, int]:
            return {"comments": 177, "inbounds": 1, "submitted": 0}

    monkeypatch.setattr(
        "app.vikunja_agent_bridge.cli.build_runtime", lambda _database: ShadowRuntime()
    )

    payload = json.loads(dispatch(["shadow"]))

    assert payload["outcome"] == "shadow"
    assert payload["submitted"] == 0
    assert payload["comments"] == 177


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
    def __init__(self, bot: int, actors: set[int]) -> None:
        self.bot = bot
        self.actors = actors

    def current_user(self) -> dict[str, object]:
        return {"id": self.bot, "is_admin": False}

    def project_actor_ids(self, project_id: int) -> set[int]:
        assert project_id == 3
        return self.actors


def test_actor_preflight_requires_bot_token_and_current_human_evidence() -> None:
    actor_preflight(ActorEvidence(2, {1, 2}), human=1, bot=2, project_id=3)
    with pytest.raises(ValueError, match="bot_identity_mismatch"):
        actor_preflight(ActorEvidence(1, {1, 2}), human=1, bot=2, project_id=3)
    with pytest.raises(ValueError, match="human_identity_missing"):
        actor_preflight(ActorEvidence(2, {2}), human=1, bot=2, project_id=3)
