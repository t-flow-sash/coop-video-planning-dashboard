from __future__ import annotations

import pytest

from app.vikunja_agent_bridge.actions import DueAction, apply_due

pytestmark = pytest.mark.no_db


class FakeTasks:
    def __init__(self) -> None:
        self.tasks = {
            28: {"id": 28, "project_id": 3, "title": "Aqara", "due_date": None, "bucket_id": 17},
            12: {
                "id": 12,
                "project_id": 2,
                "title": "Aqara Video",
                "due_date": "2026-12-20",
                "hex_color": "009e73",
            },
        }
        self.relations: list[tuple[int, str, int]] = []
        self.comments: list[tuple[int, str]] = []

    def read(self, task_id: int) -> dict[str, object]:
        return dict(self.tasks[task_id])

    def update_due(self, task_id: int, due: str) -> None:
        self.tasks[task_id]["due_date"] = due

    def find_video(self, title: str) -> dict[str, object] | None:
        for task in self.tasks.values():
            if task["project_id"] == 2 and title.lower() in str(task["title"]).lower():
                return dict(task)
        return None

    def create_video(self, title: str, due: str) -> dict[str, object]:
        task_id = 200 + len(self.tasks)
        task = {
            "id": task_id,
            "project_id": 2,
            "title": title,
            "due_date": due,
            "hex_color": "009e73",
        }
        self.tasks[task_id] = task
        return dict(task)

    def relate(self, parent_id: int, child_id: int) -> None:
        self.relations.append((parent_id, "subtask", child_id))

    def comment(self, task_id: int, body: str) -> int:
        self.comments.append((task_id, body))
        return len(self.comments)


def test_dedicated_video_is_created_once_and_read_back() -> None:
    tasks = FakeTasks()
    result = apply_due(tasks, DueAction(28, "2026-12-20", "dedicated", "Aqara", "de"))
    again = apply_due(tasks, DueAction(28, "2026-12-20", "dedicated", "Aqara", "de"))

    assert result.video_id == again.video_id
    assert tasks.read(result.video_id)["hex_color"] == "009e73"
    assert tasks.read(result.video_id)["due_date"] == tasks.read(28)["due_date"]
    assert (result.video_id, "subtask", 28) in tasks.relations
    assert "2026-12-20" in tasks.comments[0][1]


def test_integration_without_matching_video_does_not_create_one() -> None:
    tasks = FakeTasks()

    with pytest.raises(ValueError, match="integration_video_missing"):
        apply_due(tasks, DueAction(28, "2026-12-21", "integration", "Missing", "en"))

    assert all(task["project_id"] != 2 or task["id"] == 12 for task in tasks.tasks.values())
    assert tasks.comments == []


def test_integration_reuses_matching_parent_and_relates_coop_child() -> None:
    tasks = FakeTasks()

    result = apply_due(tasks, DueAction(28, "2026-12-20", "integration", "Aqara Video", "de"))

    assert result.video_id == 12
    assert (12, "subtask", 28) in tasks.relations


def test_package_master_never_gets_a_video_relation() -> None:
    tasks = FakeTasks()

    with pytest.raises(ValueError, match="package_master_blocked"):
        apply_due(tasks, DueAction(28, "2026-12-20", "package_master", "Aqara", "de"))

    assert tasks.relations == []
