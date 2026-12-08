"""Fail-closed Vikunja intake transport.

This module intentionally has no Gmail, Calendar, Discord, drafting or sending
client. It can only read Vikunja and write internal cooperation tasks/comments.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast
from uuid import UUID

import httpx

from app.gmail_vikunja_sync.contract import SyncMode

_CANONICAL_BUCKETS = (
    (17, "Eingang / Bewertung"),
    (12, "Entscheidung / Antwort erforderlich"),
    (13, "Entwurf / Freigabe erforderlich"),
    (18, "Freigegeben / Versand ausstehend"),
    (14, "Gesendet / wartet auf Partner"),
    (15, "Geplant / in Umsetzung"),
    (16, "Abgeschlossen / abgesagt / archiviert"),
)
_MAX_PAGES = 100
_MAX_RESPONSE = 2_000_000


@dataclass(frozen=True)
class RuntimeConfig:
    mode: str
    armed: bool
    base_url: str
    base_url_sha256: str
    token: str
    bot_user_id: int
    bot_username_sha256: str
    project_id: int
    view_id: int
    default_bucket_id: int
    review_label_id: int
    instance_key: str
    source_id: str
    source_revision: str
    approved_source_revision: str

    def validate(self) -> RuntimeConfig:
        parsed = urllib.parse.urlsplit(self.base_url)
        if (
            self.mode not in {mode.value for mode in SyncMode}
            or not self._scheme_allowed(parsed)
            or parsed.username is not None
            or parsed.password is not None
            or not parsed.hostname
            or parsed.port is None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
            or not re.fullmatch(r"[0-9a-f]{64}", self.base_url_sha256)
            or not hmac.compare_digest(
                hashlib.sha256(self.base_url.rstrip("/").encode()).hexdigest(),
                self.base_url_sha256,
            )
            or not self.token
            or not re.fullmatch(r"[0-9a-f]{64}", self.bot_username_sha256)
            or self.project_id != 3
            or self.view_id != 16
            or self.default_bucket_id != 17
            or self.review_label_id <= 0
            or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{2,119}", self.instance_key)
        ):
            raise ValueError("configuration_invalid")
        if self.bot_user_id != 2:
            raise ValueError("bot_identity_invalid")
        try:
            if str(UUID(self.source_id)) != self.source_id:
                raise ValueError
        except ValueError as error:
            raise ValueError("source_id_invalid") from error
        if (
            not re.fullmatch(r"[0-9a-f]{40}", self.source_revision)
            or not re.fullmatch(r"[0-9a-f]{40}", self.approved_source_revision)
            or not hmac.compare_digest(self.source_revision, self.approved_source_revision)
        ):
            raise ValueError("source_revision_invalid")
        return self

    @staticmethod
    def _scheme_allowed(parsed: urllib.parse.SplitResult) -> bool:
        if parsed.scheme == "https":
            return True
        return parsed.scheme == "http" and parsed.hostname == "127.0.0.1"


def classify_cli_preflight(config: RuntimeConfig) -> str:
    config.validate()
    if config.mode == SyncMode.LIVE.value and not config.armed:
        return "NOT_ARMED"
    return "OK"


class VikunjaIntakeClient:
    def __init__(self, config: RuntimeConfig, client: httpx.Client | None = None) -> None:
        self._config = config.validate()
        self._client = client or httpx.Client(timeout=30, follow_redirects=False)
        self._base = self._config.base_url.rstrip("/") + "/api/v2"

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._config.token}"}

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, int] | None = None,
        payload: dict[str, Any] | None = None,
        expected: set[int] | None = None,
    ) -> tuple[int, Any]:
        if expected is None:
            expected = {200}
        try:
            response = self._client.request(
                method,
                f"{self._base}{path}",
                params=params,
                json=payload,
                headers=self._headers,
            )
        except httpx.HTTPError as error:
            raise ValueError("vikunja_unavailable") from error
        if len(response.content) > _MAX_RESPONSE:
            raise ValueError("vikunja_response_invalid")
        if response.status_code not in expected:
            if 300 <= response.status_code < 400:
                raise ValueError("vikunja_redirect_rejected")
            return response.status_code, None
        try:
            return response.status_code, response.json()
        except ValueError as error:
            raise ValueError("vikunja_response_invalid") from error

    def _get(self, path: str, *, params: dict[str, int] | None = None) -> Any:
        status, value = self._request("GET", path, params=params)
        if status != 200:
            raise ValueError("vikunja_read_failed")
        return value

    def _items(self, path: str) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for page in range(1, _MAX_PAGES + 1):
            raw = self._get(path, params={"page": page})
            if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
                raise ValueError("vikunja_pagination_invalid")
            items = raw["items"]
            if not all(isinstance(item, dict) for item in items):
                raise ValueError("vikunja_pagination_invalid")
            total_pages = raw.get("total_pages")
            if total_pages == 0 and raw.get("total") == 0 and not items and page == 1:
                return []
            if not isinstance(total_pages, int) or not 1 <= total_pages <= _MAX_PAGES:
                raise ValueError("vikunja_pagination_invalid")
            result.extend(cast(list[dict[str, Any]], items))
            if page == total_pages:
                return result
        raise ValueError("vikunja_pagination_invalid")

    def attest(self) -> None:
        profile = self._get("/user")
        if (
            not isinstance(profile, dict)
            or profile.get("id") != self._config.bot_user_id
            or profile.get("is_admin") is not False
            or not isinstance(profile.get("username"), str)
            or not hmac.compare_digest(
                hashlib.sha256(profile["username"].encode()).hexdigest(),
                self._config.bot_username_sha256,
            )
        ):
            raise ValueError("bot_identity_invalid")
        views = self._items(f"/projects/{self._config.project_id}/views")
        if views != [
            {
                "id": self._config.view_id,
                "project_id": self._config.project_id,
                "view_kind": "kanban",
            }
        ]:
            raise ValueError("control_plane_invalid")
        buckets_raw = self._get(
            f"/projects/{self._config.project_id}/views/{self._config.view_id}/buckets/tasks"
        )
        if not isinstance(buckets_raw, dict) or not isinstance(buckets_raw.get("items"), list):
            raise ValueError("control_plane_invalid")
        observed = tuple(
            (bucket.get("id"), bucket.get("title"))
            for bucket in buckets_raw["items"]
            if isinstance(bucket, dict)
        )
        if observed != _CANONICAL_BUCKETS:
            raise ValueError("control_plane_invalid")

    def _find_case(self, marker: str) -> list[dict[str, Any]]:
        return [
            task
            for task in self._items(f"/projects/{self._config.project_id}/tasks")
            if isinstance(task.get("description"), str)
            and marker in task["description"].splitlines()
        ]

    def _attest_created_task_id(self, task_id: int, title: str, description: str) -> int:
        readback = self._get(f"/tasks/{task_id}")
        if (
            not isinstance(readback, dict)
            or readback.get("id") != task_id
            or readback.get("project_id") != self._config.project_id
            or readback.get("title") != title
            or readback.get("description") != description
        ):
            raise ValueError("vikunja_task_readback_failed")
        return task_id

    def create_task(
        self,
        *,
        stable_key: str,
        title: str,
        description: str,
        persist_remote_id: Callable[[int], None] | None = None,
    ) -> int:
        del stable_key  # persisted by the local operation ledger, never trusted remotely
        marker = next(
            (line for line in description.splitlines() if line.startswith("case_id: ")), ""
        )
        if not marker or len(title) > 240 or len(description) > 50_000:
            raise ValueError("task_payload_invalid")
        existing = self._find_case(marker)
        if len(existing) > 1:
            raise ValueError("case_marker_duplicate")
        if existing:
            if (
                existing[0].get("title") != title
                or existing[0].get("description") != description
                or not isinstance(existing[0].get("id"), int)
            ):
                raise ValueError("case_marker_conflict")
            task_id = int(existing[0]["id"])
            if persist_remote_id is not None:
                persist_remote_id(task_id)
            return self._attest_created_task_id(task_id, title, description)
        try:
            status, created = self._request(
                "POST",
                f"/projects/{self._config.project_id}/tasks",
                payload={"title": title, "description": description},
                expected={200, 201},
            )
        except ValueError:
            status, created = 0, None
        if status not in {200, 201}:
            matches = self._find_case(marker)
            if (
                len(matches) != 1
                or not isinstance(matches[0].get("id"), int)
                or matches[0].get("project_id") != self._config.project_id
                or matches[0].get("title") != title
                or matches[0].get("description") != description
            ):
                raise ValueError("vikunja_task_write_uncertain")
            task_id = int(matches[0]["id"])
            if persist_remote_id is not None:
                persist_remote_id(task_id)
            return self._attest_created_task_id(task_id, title, description)
        if not isinstance(created, dict) or not isinstance(created.get("id"), int):
            raise ValueError("vikunja_task_write_uncertain")
        task_id = int(created["id"])
        if persist_remote_id is not None:
            persist_remote_id(task_id)
        return self._attest_created_task_id(task_id, title, description)

    def update_task(
        self,
        task_id: int,
        *,
        title: str,
        description: str,
        expected_snapshot_sha256: str,
    ) -> str:
        current = self._get(f"/tasks/{task_id}")
        if not isinstance(current, dict) or current.get("id") != task_id:
            raise ValueError("vikunja_task_read_failed")
        snapshot = hashlib.sha256(
            f"{current.get('title', '')}\x1f{current.get('description', '')}".encode()
        ).hexdigest()
        if not hmac.compare_digest(snapshot, expected_snapshot_sha256):
            raise ValueError("vikunja_task_field_conflict")
        try:
            status, _updated = self._request(
                "PUT",
                f"/tasks/{task_id}",
                payload={"title": title, "description": description},
                expected={200},
            )
        except ValueError:
            status = 0
        if status != 200:
            reconciled = self._get(f"/tasks/{task_id}")
            if (
                not isinstance(reconciled, dict)
                or reconciled.get("title") != title
                or reconciled.get("description") != description
            ):
                raise ValueError("vikunja_task_write_uncertain")
            return hashlib.sha256(f"{title}\x1f{description}".encode()).hexdigest()
        readback = self._get(f"/tasks/{task_id}")
        if (
            not isinstance(readback, dict)
            or readback.get("title") != title
            or readback.get("description") != description
        ):
            raise ValueError("vikunja_task_readback_failed")
        return hashlib.sha256(f"{title}\x1f{description}".encode()).hexdigest()

    def append_in_comment(self, task_id: int, comment: str, key: str) -> int:
        if not key.startswith("gmail:") or "\nEvent-Key: " + key not in comment:
            raise ValueError("event_payload_invalid")
        matches = [
            item
            for item in self._items(f"/tasks/{task_id}/comments")
            if f"Event-Key: {key}" in str(item.get("comment", "")).splitlines()
        ]
        if len(matches) > 1:
            raise ValueError("event_key_duplicate")
        if matches:
            identifier = matches[0].get("id")
            if not isinstance(identifier, int) or matches[0].get("comment") != comment:
                raise ValueError("event_readback_failed")
            return identifier
        try:
            status, created = self._request(
                "POST",
                f"/tasks/{task_id}/comments",
                payload={"comment": comment},
                expected={200, 201},
            )
        except ValueError:
            status, created = 0, None
        if status not in {200, 201} or not isinstance(created, dict):
            retry_matches = [
                item
                for item in self._items(f"/tasks/{task_id}/comments")
                if f"Event-Key: {key}" in str(item.get("comment", "")).splitlines()
            ]
            if (
                len(retry_matches) != 1
                or not isinstance(retry_matches[0].get("id"), int)
                or retry_matches[0].get("comment") != comment
            ):
                raise ValueError("vikunja_comment_write_uncertain")
            return int(retry_matches[0]["id"])
        identifier = created.get("id")
        if not isinstance(identifier, int) or created.get("comment") != comment:
            raise ValueError("vikunja_comment_write_uncertain")
        readback = [
            item
            for item in self._items(f"/tasks/{task_id}/comments")
            if item.get("id") == identifier and item.get("comment") == comment
        ]
        if len(readback) != 1:
            raise ValueError("event_readback_failed")
        return identifier

    def reconcile_created_task(
        self,
        *,
        title: str,
        description: str,
        remote_id: int | None = None,
        persist_remote_id: Callable[[int], None] | None = None,
    ) -> int:
        if remote_id is not None:
            task = self._get(f"/tasks/{remote_id}")
            if (
                not isinstance(task, dict)
                or task.get("id") != remote_id
                or task.get("project_id") != self._config.project_id
                or task.get("title") != title
                or task.get("description") != description
            ):
                raise ValueError("vikunja_task_write_uncertain")
            return remote_id
        marker = next(
            (line for line in description.splitlines() if line.startswith("case_id: ")), ""
        )
        matches = self._find_case(marker) if marker else []
        if (
            len(matches) != 1
            or not isinstance(matches[0].get("id"), int)
            or matches[0].get("title") != title
            or matches[0].get("description") != description
        ):
            raise ValueError("vikunja_task_write_uncertain")
        task_id = int(matches[0]["id"])
        if persist_remote_id is not None:
            persist_remote_id(task_id)
        return self._attest_created_task_id(task_id, title, description)

    def reconcile_updated_task(self, task_id: int, *, title: str, description: str) -> str:
        task = self._get(f"/tasks/{task_id}")
        if task.get("title") != title or task.get("description") != description:
            raise ValueError("vikunja_task_write_uncertain")
        return hashlib.sha256(f"{title}\x1f{description}".encode()).hexdigest()

    def reconcile_comment(self, task_id: int, *, comment: str, key: str) -> int:
        matches = [
            item
            for item in self._items(f"/tasks/{task_id}/comments")
            if f"Event-Key: {key}" in str(item.get("comment", "")).splitlines()
        ]
        if (
            len(matches) != 1
            or not isinstance(matches[0].get("id"), int)
            or matches[0].get("comment") != comment
        ):
            raise ValueError("vikunja_comment_write_uncertain")
        return int(matches[0]["id"])

    def reconcile_relation(self, parent_task_id: int, child_task_id: int) -> None:
        parent = self._get(f"/tasks/{parent_task_id}")
        child = self._get(f"/tasks/{child_task_id}")
        if not self._has_relation(parent, "subtask", child_task_id) or not self._has_relation(
            child, "parenttask", parent_task_id
        ):
            raise ValueError("vikunja_relation_write_uncertain")

    @staticmethod
    def _has_relation(task: dict[str, Any], kind: str, other_task_id: int) -> bool:
        related = task.get("related_tasks")
        if not isinstance(related, dict):
            return False
        values = related.get(kind)
        return isinstance(values, list) and any(
            isinstance(value, dict) and value.get("id") == other_task_id for value in values
        )

    def link_subtask(self, parent_task_id: int, child_task_id: int) -> None:
        parent = self._get(f"/tasks/{parent_task_id}")
        if not isinstance(parent, dict) or parent.get("id") != parent_task_id:
            raise ValueError("vikunja_task_read_failed")
        if not self._has_relation(parent, "subtask", child_task_id):
            status, _created = self._request(
                "PUT",
                f"/tasks/{parent_task_id}/relations",
                payload={"other_task_id": child_task_id, "relation_kind": "subtask"},
                expected={200, 201},
            )
            if status not in {200, 201}:
                raise ValueError("vikunja_relation_write_uncertain")
        parent_readback = self._get(f"/tasks/{parent_task_id}")
        child_readback = self._get(f"/tasks/{child_task_id}")
        if (
            not isinstance(parent_readback, dict)
            or not isinstance(child_readback, dict)
            or not self._has_relation(parent_readback, "subtask", child_task_id)
            or not self._has_relation(child_readback, "parenttask", parent_task_id)
        ):
            raise ValueError("vikunja_relation_readback_failed")
