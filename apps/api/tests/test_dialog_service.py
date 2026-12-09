from __future__ import annotations

import json
import sqlite3

import pytest

from app.vikunja_agent_bridge.service import dispatch

pytestmark = pytest.mark.no_db


def _legacy_db(path, count: int = 177) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE seen_comment (comment_id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL)"
        )
        connection.executemany(
            "INSERT INTO seen_comment(comment_id, task_id) VALUES (?, 28)",
            [(item, ) for item in range(1, count + 1)],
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


def test_shadow_does_not_submit(tmp_path, monkeypatch) -> None:
    database = tmp_path / "bridge.db"
    _legacy_db(database, 1)
    monkeypatch.setenv("DIALOG_STATE_DB", str(database))
    monkeypatch.setenv("DIALOG_SOURCE_SHA", "b" * 40)

    payload = json.loads(dispatch(["shadow"]))

    assert payload["outcome"] == "shadow"
    assert payload["submitted"] == 0
