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
