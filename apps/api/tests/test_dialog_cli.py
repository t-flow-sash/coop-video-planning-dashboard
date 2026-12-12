from __future__ import annotations

import pytest

from app.vikunja_agent_bridge.cli import LiveVikunja

pytestmark = pytest.mark.no_db


def test_master_mute_is_inherited_by_deliverable() -> None:
    client = LiveVikunja("http://127.0.0.1:3456", "test-token")
    tasks = {
        20: {"id": 20, "labels": [], "related_tasks": {"parenttask": [{"id": 10}]}},
        10: {"id": 10, "labels": [{"title": "Mute"}], "related_tasks": {}},
    }
    client._get = lambda path: tasks[int(path.rsplit("/", 1)[1])]  # type: ignore[method-assign]

    assert client.is_muted(20) is True


def test_missing_label_shape_fails_closed() -> None:
    client = LiveVikunja("http://127.0.0.1:3456", "test-token")
    client._get = lambda _path: {"id": 20, "related_tasks": {}}  # type: ignore[method-assign]

    with pytest.raises(ValueError, match="labels_unavailable"):
        client.is_muted(20)


def test_project_comment_inventory_uses_fully_paginated_v2_client() -> None:
    class Client:
        def list_project_tasks(self, project_id: int):
            assert project_id == 3
            return [{"id": 20}, {"id": 21}]

        def list_comments(self, task_id: int):
            return [
                {
                    "id": task_id * 100,
                    "author": {"id": 1},
                    "comment": f"Kommentar {task_id}",
                }
            ]

    gateway = LiveVikunja("http://127.0.0.1:3456", "test-token", Client())

    comments = gateway.list_project_comments(3)

    assert [(item.task_id, item.comment_id) for item in comments] == [(20, 2000), (21, 2100)]


def test_inbound_provenance_requires_pinned_bot_and_source_event(monkeypatch) -> None:
    monkeypatch.setenv("DIALOG_BOT_USER_ID", "2")
    monkeypatch.setenv("GMAIL_SOURCE_ID", "account-a")

    class Client:
        def list_project_tasks(self, project_id: int):
            return [{"id": 20}]

        def list_comments(self, task_id: int):
            return [
                {"id": 1, "author": {"id": 2}, "comment": "[IN]\nEvent-Key: gmail:account-a:m1"},
                {"id": 2, "author": {"id": 1}, "comment": "[IN]\nEvent-Key: gmail:account-a:m2"},
                {"id": 3, "author": {"id": 2}, "comment": "[IN]\nEvent-Key: gmail:other:m3"},
            ]

    comments = LiveVikunja("http://127.0.0.1:3456", "test-token", Client()).list_project_comments(3)
    assert [item.provenance_valid for item in comments] == [True, False, False]
    assert all(item.imported for item in comments)
