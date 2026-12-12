"""Host entrypoint for the persistent Vikunja dialog worker."""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

from app.vikunja_agent_bridge.hermes_client import HermesProfileClient
from app.vikunja_agent_bridge.runtime import DialogRuntime, RuntimeComment


class LiveVikunja:
    def __init__(self, base_url: str, token: str, client: object | None = None) -> None:
        self.base = base_url.rstrip("/") + "/api/v2"
        self.token = token
        self.client = client

    def _get(self, path: str) -> dict[str, object]:
        request = urllib.request.Request(
            self.base + path, headers={"Authorization": f"Bearer {self.token}"}
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode())
        if not isinstance(payload, dict):
            raise ValueError("vikunja_response_invalid")
        return payload

    def list_project_comments(self, project_id: int) -> list[RuntimeComment]:
        comments: list[RuntimeComment] = []
        page = 1
        while page <= 20:
            payload = self._get(f"/projects/{project_id}/views/16/tasks?per_page=50&page={page}")
            items = payload.get("items")
            if not isinstance(items, list) or not items:
                break
            for item in items:
                if not isinstance(item, dict) or not isinstance(item.get("id"), int):
                    continue
                task_id = item["id"]
                comment_page = self._get(f"/tasks/{task_id}/comments?per_page=100")
                rows = comment_page.get("items")
                if not isinstance(rows, list):
                    continue
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    author = row.get("author")
                    actor = author.get("id") if isinstance(author, dict) else None
                    text = row.get("comment")
                    if not isinstance(actor, int) or not isinstance(text, str):
                        continue
                    comments.append(
                        RuntimeComment(
                            project_id,
                            task_id,
                            int(row["id"]),
                            actor,
                            text,
                            text.startswith("[IN]") or text.startswith("[OUT]"),
                        )
                    )
            total_pages = payload.get("total_pages")
            if not isinstance(total_pages, int) or page >= total_pages:
                break
            page += 1
        return comments

    def write_comment(self, task_id: int, body: str) -> int:
        request = urllib.request.Request(
            f"{self.base}/tasks/{task_id}/comments",
            data=json.dumps({"comment": body}).encode(),
            method="POST",
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode())
        comment_id = payload.get("id")
        if not isinstance(comment_id, int):
            raise ValueError("vikunja_comment_write_uncertain")
        return comment_id

    def is_muted(self, task_id: int) -> bool:
        pending = [task_id]
        visited: set[int] = set()
        while pending:
            current = pending.pop()
            if current in visited:
                raise ValueError("task_relation_cycle")
            visited.add(current)
            task = self._get(f"/tasks/{current}")
            labels = task.get("labels")
            if not isinstance(labels, list) or not all(isinstance(label, dict) for label in labels):
                raise ValueError("labels_unavailable")
            if any(str(label.get("title", "")).casefold() == "mute" for label in labels):
                return True
            relations = task.get("related_tasks")
            if not isinstance(relations, dict):
                raise ValueError("relations_unavailable")
            parents = relations.get("parenttask", [])
            if not isinstance(parents, list):
                raise ValueError("relations_unavailable")
            for parent in parents:
                parent_id = parent.get("id") if isinstance(parent, dict) else None
                if not isinstance(parent_id, int) or parent_id <= 0:
                    raise ValueError("relations_unavailable")
                pending.append(parent_id)
        return False

    def latest_inbound(self, task_id: int) -> str:
        assert self.client is not None
        fingerprint = os.environ.get("GMAIL_ACCOUNT_SHA256", "")
        if re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None:
            raise ValueError("gmail_account_fingerprint_invalid")
        matches: list[tuple[int, str]] = []
        marker = f"Event-Key: gmail:{fingerprint}:"
        for row in self.client.list_comments(task_id):  # type: ignore[attr-defined]
            comment = row.get("comment")
            comment_id = row.get("id")
            if not isinstance(comment, str) or not isinstance(comment_id, int):
                continue
            if not comment.startswith("[IN]") or marker not in comment:
                continue
            message_id = comment.split(marker, 1)[1].splitlines()[0].strip()
            if message_id:
                matches.append((comment_id, message_id))
        return max(matches)[1] if matches else ""

    def task_bucket(self, task_id: int) -> int:
        assert self.client is not None
        return int(self.client.task_bucket(task_id))  # type: ignore[attr-defined]

    def move_bucket(self, task_id: int, bucket_id: int) -> None:
        assert self.client is not None
        self.client.move_bucket(task_id, bucket_id)  # type: ignore[attr-defined]

    def comments_containing(self, task_id: int, event_key: str) -> list[str]:
        assert self.client is not None
        return list(self.client.comments_containing(task_id, event_key))  # type: ignore[attr-defined]

    def post_comment(self, task_id: int, body: str, *, event_key: str) -> int:
        assert self.client is not None
        return int(self.client.post_comment(task_id, body, event_key=event_key))  # type: ignore[attr-defined]

    def read(self, task_id: int) -> dict[str, object]:
        return self._get(f"/tasks/{task_id}")

    def update_due(self, task_id: int, due: str) -> None:
        request = urllib.request.Request(
            f"{self.base}/tasks/{task_id}",
            data=json.dumps({"due_date": due}).encode(),
            method="PATCH",
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=30):
            return None

    def find_video(self, title: str) -> dict[str, object] | None:
        assert self.client is not None
        found = self.client.find_video(title)  # type: ignore[attr-defined]
        if found == "ambiguous":
            raise ValueError("video_match_ambiguous")
        return found if isinstance(found, dict) else None

    def create_video(self, title: str, due: str) -> dict[str, object]:
        assert self.client is not None
        created = self.client.create_video(title, due)  # type: ignore[attr-defined]
        if not isinstance(created, dict):
            raise ValueError("video_create_failed")
        return created

    def relate(self, parent_id: int, child_id: int) -> None:
        assert self.client is not None
        self.client.relate(parent_id, child_id)  # type: ignore[attr-defined]

    def comment(self, task_id: int, body: str) -> int:
        return self.write_comment(task_id, body)


class LiveHermes(HermesProfileClient):
    """Backward-compatible name used by the host CLI."""


def build_runtime(database: Path) -> DialogRuntime:
    from app.vikunja_agent_bridge.gmail_transport import HttpGmailTransport
    from app.vikunja_agent_bridge.service import actor_pins, actor_preflight
    from app.vikunja_agent_bridge.vikunja_v2 import VikunjaV2Client

    human, bot = actor_pins()
    vikunja = VikunjaV2Client(
        os.environ.get("VIKUNJA_URL", "http://127.0.0.1:3456"),
        os.environ["VIKUNJA_TOKEN"],
        project_id=int(os.environ.get("VIKUNJA_PROJECT_ID", "3")),
        view_id=int(os.environ.get("VIKUNJA_VIEW_ID", "16")),
        video_project_id=int(os.environ.get("VIKUNJA_VIDEO_PROJECT_ID", "2")),
        video_view_id=int(os.environ["VIKUNJA_VIDEO_VIEW_ID"]),
        video_bucket_id=int(os.environ["VIKUNJA_VIDEO_BUCKET_ID"]),
    )
    actor_preflight(
        vikunja,
        human=human,
        bot=bot,
        project_id=int(os.environ.get("VIKUNJA_PROJECT_ID", "3")),
    )
    gateway = LiveVikunja(
        os.environ.get("VIKUNJA_URL", "http://127.0.0.1:3456"), os.environ["VIKUNJA_TOKEN"]
    )
    gateway.client = vikunja
    return DialogRuntime(
        database,
        gateway,
        LiveHermes(os.environ["HERMES_RUNS_URL"], os.environ["HERMES_API_KEY"]),
        project_id=int(os.environ.get("VIKUNJA_PROJECT_ID", "3")),
        human_user_id=human,
        bot_user_id=bot,
        gmail=HttpGmailTransport(),
        tasks=gateway,
    )


def main() -> int:
    from app.vikunja_agent_bridge.service import dispatch

    print(dispatch(sys.argv[1:]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
