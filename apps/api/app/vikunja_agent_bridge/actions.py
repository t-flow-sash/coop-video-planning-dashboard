"""Vikunja due-date and video actions.

The client is injected. This module decides the topology and verifies the
read-back. It does not send mail.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class DueAction:
    coop_task_id: int
    due_date: str
    video_kind: str
    title: str
    language: str


@dataclass(frozen=True)
class DueResult:
    coop_task_id: int
    video_id: int | None
    draft_comment_id: int | None


class TaskClient(Protocol):
    def read(self, task_id: int) -> dict[str, object]: ...

    def update_due(self, task_id: int, due: str) -> None: ...

    def find_video(self, title: str) -> dict[str, object] | None: ...

    def create_video(self, title: str, due: str) -> dict[str, object]: ...

    def relate(self, parent_id: int, child_id: int) -> None: ...

    def comment(self, task_id: int, body: str) -> int: ...


def _draft(language: str, title: str, due: str) -> str:
    if language == "de":
        return f"Kurzer Entwurf: {title} ist fuer den {due} geplant.\n\ndraft-id:{due}"
    return f"Short draft: {title} is planned for {due}.\n\ndraft-id:{due}"


def apply_due(client: TaskClient, action: DueAction) -> DueResult:
    if action.video_kind == "package_master":
        raise ValueError("package_master_blocked")
    if action.video_kind == "integration":
        existing = client.find_video(action.title)
        if existing is None or existing.get("due_date") != action.due_date:
            raise ValueError("integration_video_missing")
        raw_video_id = existing.get("id")
        if not isinstance(raw_video_id, int):
            raise ValueError("integration_video_invalid")
        video_id = raw_video_id
        client.relate(video_id, action.coop_task_id)
    elif action.video_kind == "dedicated":
        existing = client.find_video(action.title)
        video = existing or client.create_video(action.title, action.due_date)
        raw_video_id = video.get("id")
        if not isinstance(raw_video_id, int):
            raise ValueError("dedicated_video_invalid")
        video_id = raw_video_id
        client.update_due(video_id, action.due_date)
        read_back = client.read(video_id)
        if read_back.get("hex_color") != "009e73" or read_back.get("due_date") != action.due_date:
            raise ValueError("dedicated_video_readback_failed")
        client.relate(video_id, action.coop_task_id)
    else:
        raise ValueError("video_kind_unknown")
    client.update_due(action.coop_task_id, action.due_date)
    coop = client.read(action.coop_task_id)
    video = client.read(video_id)
    if coop.get("due_date") != action.due_date or video.get("due_date") != action.due_date:
        raise ValueError("due_readback_failed")
    comment_id = client.comment(
        action.coop_task_id, _draft(action.language, action.title, action.due_date)
    )
    return DueResult(action.coop_task_id, video_id, comment_id)
