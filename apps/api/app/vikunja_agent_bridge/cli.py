"""Host entrypoint for the persistent Vikunja dialog worker."""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.vikunja_agent_bridge.hermes_client import HermesProfileClient
from app.vikunja_agent_bridge.operations import VideoCreateAction
from app.vikunja_agent_bridge.runtime import DialogRuntime, RuntimeComment


class LiveVikunja:
    def __init__(self, base_url: str, token: str, client: object | None = None) -> None:
        self.base = base_url.rstrip("/") + "/api/v2"
        self.token = token
        self.client = client
        self._write_gate: Callable[[str], None] | None = None

    def set_write_gate(self, gate: Callable[[str], None]) -> None:
        self._write_gate = gate

    def _before_write(self, operation: str) -> None:
        if self._write_gate is None:
            raise ValueError("write_gate_missing")
        self._write_gate(f"vikunja:{operation}")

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
        if self.client is None:
            raise ValueError("vikunja_client_missing")
        client: Any = self.client
        tasks = client.list_project_tasks(project_id)
        comments: list[RuntimeComment] = []
        for item in tasks:
            task_id = item.get("id") if isinstance(item, dict) else None
            if not isinstance(task_id, int) or task_id <= 0:
                raise ValueError("vikunja_task_inventory_invalid")
            rows = client.list_comments(task_id)
            for row in rows:
                if not isinstance(row, dict):
                    raise ValueError("vikunja_comment_inventory_invalid")
                author = row.get("author")
                actor = author.get("id") if isinstance(author, dict) else None
                text = row.get("comment")
                comment_id = row.get("id")
                if (
                    not isinstance(actor, int)
                    or actor <= 0
                    or not isinstance(text, str)
                    or not isinstance(comment_id, int)
                    or comment_id <= 0
                ):
                    raise ValueError("vikunja_comment_inventory_invalid")
                transport_prefix = text.startswith("[IN]") or text.startswith("[OUT]")
                source_id = os.environ.get("GMAIL_SOURCE_ID", "")
                bot_id = int(os.environ.get("DIALOG_BOT_USER_ID", "2"))
                marker = re.compile(
                    rf"^Event-Key: gmail:{re.escape(source_id)}:[^\s]+$", re.MULTILINE
                )
                provenance_valid = bool(
                    not transport_prefix or (source_id and actor == bot_id and marker.search(text))
                )
                comments.append(
                    RuntimeComment(
                        project_id,
                        task_id,
                        comment_id,
                        actor,
                        text,
                        transport_prefix,
                        provenance_valid,
                    )
                )
        return comments

    def task_inventory(self, project_id: int) -> tuple[int, ...]:
        if self.client is None:
            raise ValueError("vikunja_client_missing")
        client: Any = self.client
        tasks = client.list_project_tasks(project_id)
        identifiers = tuple(
            int(item["id"])
            for item in tasks
            if isinstance(item, dict) and isinstance(item.get("id"), int)
        )
        if (
            len(identifiers) != len(tasks)
            or len(identifiers) != len(set(identifiers))
            or any(item <= 0 for item in identifiers)
        ):
            raise ValueError("vikunja_task_inventory_invalid")
        return identifiers

    def write_comment(self, task_id: int, body: str) -> int:
        self._before_write("write_comment")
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
        if self.client is None:
            raise ValueError("vikunja_client_missing")
        client: Any = self.client
        pending = [task_id]
        visited: set[int] = set()
        while pending:
            current = pending.pop()
            if current in visited:
                raise ValueError("task_relation_cycle")
            visited.add(current)
            task = client.get_task(current)
            task_identity = task.get("id") if isinstance(task, dict) else None
            if (
                isinstance(task_identity, bool)
                or not isinstance(task_identity, int)
                or task_identity != current
            ):
                raise ValueError("task_identity_invalid")
            labels = client.task_labels(current)
            if not isinstance(labels, list) or not all(
                isinstance(label, dict)
                and isinstance(label.get("id"), int)
                and not isinstance(label.get("id"), bool)
                and int(label["id"]) > 0
                and isinstance(label.get("title"), str)
                for label in labels
            ):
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

    def assert_actor_pins(self, human_user_id: int, bot_user_id: int) -> None:
        if self.client is None:
            raise ValueError("vikunja_client_missing")
        from app.vikunja_agent_bridge.service import actor_preflight

        client: Any = self.client
        actor_preflight(
            client,
            human=human_user_id,
            bot=bot_user_id,
            project_id=int(os.environ.get("VIKUNJA_PROJECT_ID", "3")),
        )

    def latest_inbound(self, task_id: int) -> str:
        assert self.client is not None
        source_id = os.environ.get("GMAIL_SOURCE_ID", "")
        if re.fullmatch(r"[A-Za-z0-9_.:-]{1,120}", source_id) is None:
            raise ValueError("gmail_source_id_invalid")
        bot_id = int(os.environ.get("DIALOG_BOT_USER_ID", "2"))
        matches: list[tuple[int, str]] = []
        marker = f"Event-Key: gmail:{source_id}:"
        for row in self.client.list_comments(task_id):  # type: ignore[attr-defined]
            comment = row.get("comment")
            comment_id = row.get("id")
            if not isinstance(comment, str) or not isinstance(comment_id, int):
                continue
            author = row.get("author")
            actor_id = author.get("id") if isinstance(author, dict) else None
            if not comment.startswith("[IN]") or marker not in comment or actor_id != bot_id:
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
        self._before_write("update_due")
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

    def create_video_once(self, action: VideoCreateAction) -> dict[str, object]:
        assert self.client is not None
        client: Any = self.client
        created = client.create_video_once(action)
        if not isinstance(created, dict):
            raise ValueError("video_create_failed")
        return created

    def reconcile_video_create(self, action: VideoCreateAction) -> dict[str, object]:
        assert self.client is not None
        client: Any = self.client
        reconciled = client.reconcile_video_create(action)
        if not isinstance(reconciled, dict):
            raise ValueError("video_create_reconciliation_failed")
        return reconciled

    def ensure_video_bucket(self, task_id: int) -> None:
        assert self.client is not None
        client: Any = self.client
        client.ensure_video_bucket(task_id)

    def relate(self, parent_id: int, child_id: int) -> None:
        assert self.client is not None
        self.client.relate(parent_id, child_id)  # type: ignore[attr-defined]

    def comment(self, task_id: int, body: str) -> int:
        return self.write_comment(task_id, body)


class LiveHermes(HermesProfileClient):
    """Backward-compatible name used by the host CLI."""


def build_runtime(database: Path) -> DialogRuntime:
    from app.vikunja_agent_bridge.calendar_transport import CalendarWriter, GoogleCalendarClient
    from app.vikunja_agent_bridge.gmail_transport import HttpGmailTransport
    from app.vikunja_agent_bridge.safety import RuntimeGate, gmail_credential_snapshot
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
    environment = dict(os.environ)
    gmail_snapshot = gmail_credential_snapshot(environment)
    gmail = HttpGmailTransport(
        credential_snapshot=gmail_snapshot,
        expected_credential_digest=gmail_snapshot.digest,
    )
    calendar_client = GoogleCalendarClient(gmail)
    calendar_id = os.environ.get("GOOGLE_CALENDAR_ID", "")
    bindings_path = os.environ.get("DIALOG_BINDINGS_PATH", "")
    if not calendar_id or not bindings_path:
        raise ValueError("dialog_release_inventory_missing")
    runtime = DialogRuntime(
        database,
        gateway,
        LiveHermes(os.environ["HERMES_RUNS_URL"], os.environ["HERMES_API_KEY"]),
        project_id=int(os.environ.get("VIKUNJA_PROJECT_ID", "3")),
        video_project_id=int(os.environ.get("VIKUNJA_VIDEO_PROJECT_ID", "2")),
        human_user_id=human,
        bot_user_id=bot,
        gmail=gmail,
        tasks=gateway,
        calendar=CalendarWriter(database, calendar_client, calendar_id),
        gate=RuntimeGate(
            database,
            os.environ["DIALOG_ACTIVATION_PATH"],
            os.environ["DIALOG_QUARANTINE_PATH"],
            os.environ["DIALOG_SOURCE_SHA"],
            bindings_path=bindings_path,
            environment=dict(os.environ),
            activation_owner_uid=os.geteuid(),
            activation_owner_gid=os.getegid(),
            receipt_directory=os.environ.get("DIALOG_RECEIPT_DIR"),
            evidence_mode=int(os.environ.get("DIALOG_EVIDENCE_MODE", "600"), 8),
            gmail_snapshot=gmail_snapshot,
        ),
    )
    runtime.bindings.import_json(bindings_path)
    vikunja.set_write_gate(runtime.gate.assert_writable)
    gateway.set_write_gate(runtime.gate.assert_writable)
    calendar_client.set_write_gate(runtime.gate.assert_writable)
    return runtime


def main() -> int:
    from app.vikunja_agent_bridge.service import dispatch

    print(dispatch(sys.argv[1:]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
