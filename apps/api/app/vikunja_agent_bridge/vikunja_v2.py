"""Minimal Vikunja v2 write client for partner-send finalization.

Loopback URL and token come from the environment. This is not an admin client:
it reads one task, paginates its comments, posts one comment, and moves a bucket.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Protocol


class VikunjaError(RuntimeError):
    pass


class HttpTransport(Protocol):
    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
    ) -> tuple[int, dict[str, object]]: ...


class UrllibTransport:
    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
    ) -> tuple[int, dict[str, object]]:
        request = urllib.request.Request(url, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                raw = response.read()
                status = response.status
        except urllib.error.HTTPError as error:
            raw = error.read()
            status = error.code
        except (urllib.error.URLError, TimeoutError):
            raise
        payload = json.loads(raw.decode()) if raw else {}
        if not isinstance(payload, dict):
            raise VikunjaError("vikunja_response_invalid")
        return status, payload


class VikunjaV2Client:
    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
        *,
        project_id: int | None = None,
        view_id: int | None = None,
        http: HttpTransport | None = None,
    ) -> None:
        self.base_url = (base_url or os.environ.get("VIKUNJA_BASE_URL", "")).rstrip("/")
        self.token = token if token is not None else os.environ.get("VIKUNJA_TOKEN", "")
        self.project_id = project_id or int(os.environ.get("VIKUNJA_PROJECT_ID", "0"))
        self.view_id = view_id or int(os.environ.get("VIKUNJA_VIEW_ID", "0"))
        parsed = urllib.parse.urlparse(self.base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise VikunjaError("vikunja_url_invalid")
        if parsed.scheme == "http" and parsed.hostname != "127.0.0.1":
            raise VikunjaError("vikunja_url_invalid")
        if not self.token or self.project_id <= 0 or self.view_id <= 0:
            raise VikunjaError("vikunja_config_missing")
        self._http = http or UrllibTransport()

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}

    def _get(self, path: str) -> dict[str, object]:
        status, payload = self._http.request(
            "GET", f"{self.base_url}/api/v2{path}", headers=self._headers()
        )
        if status != 200:
            raise VikunjaError("vikunja_read_failed")
        return payload

    def get_task(self, task_id: int) -> dict[str, object]:
        return self._get(f"/tasks/{task_id}")

    def task_bucket(self, task_id: int) -> int:
        task = self.get_task(task_id)
        bucket = task.get("bucket_id")
        if not isinstance(bucket, int):
            raise VikunjaError("vikunja_bucket_missing")
        return bucket

    def list_comments(self, task_id: int) -> list[dict[str, object]]:
        collected: list[dict[str, object]] = []
        page = 1
        total_pages = 1
        while page <= total_pages:
            payload = self._get(f"/tasks/{task_id}/comments?page={page}&per_page=50")
            items = payload.get("items")
            if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
                raise VikunjaError("vikunja_pagination_invalid")
            collected.extend(items)
            reported = payload.get("total_pages")
            if not isinstance(reported, int) or reported < 1:
                raise VikunjaError("vikunja_pagination_invalid")
            total_pages = reported
            page += 1
            if page > 100:
                raise VikunjaError("vikunja_pagination_invalid")
        return collected

    def comments_containing(self, task_id: int, event_key: str) -> list[str]:
        return [
            str(item.get("comment"))
            for item in self.list_comments(task_id)
            if event_key in str(item.get("comment", ""))
        ]

    def post_comment(self, task_id: int, body: str, *, event_key: str) -> int:
        if f"Event-Key: {event_key}" not in body:
            raise VikunjaError("event_key_missing")
        existing = self.comments_containing(task_id, event_key)
        if len(existing) > 1:
            raise VikunjaError("REVIEW")
        if len(existing) == 1:
            return 0
        encoded = json.dumps({"comment": body}).encode()
        try:
            status, payload = self._http.request(
                "POST",
                f"{self.base_url}/api/v2/tasks/{task_id}/comments",
                headers={**self._headers(), "Content-Type": "application/json"},
                body=encoded,
            )
        except (TimeoutError, urllib.error.URLError) as error:
            found = self.comments_containing(task_id, event_key)
            if len(found) == 1:
                return 0
            raise VikunjaError("vikunja_comment_uncertain") from error
        comment_id = payload.get("id")
        if status not in {200, 201} or not isinstance(comment_id, int):
            found = self.comments_containing(task_id, event_key)
            if len(found) == 1:
                return 0
            raise VikunjaError("vikunja_comment_uncertain")
        return comment_id

    def move_bucket(self, task_id: int, bucket_id: int) -> None:
        if self.task_bucket(task_id) == bucket_id:
            return
        encoded = json.dumps({"task_id": task_id}).encode()
        path = (
            f"/projects/{self.project_id}/views/{self.view_id}/buckets/{bucket_id}/tasks"
        )
        try:
            status, payload = self._http.request(
                "PUT",
                f"{self.base_url}/api/v2{path}",
                headers={**self._headers(), "Content-Type": "application/json"},
                body=encoded,
            )
        except (TimeoutError, urllib.error.URLError) as error:
            if self.task_bucket(task_id) == bucket_id:
                return
            raise VikunjaError("vikunja_bucket_uncertain") from error
        if status != 200 or payload.get("bucket_id") != bucket_id:
            if self.task_bucket(task_id) == bucket_id:
                return
            raise VikunjaError("vikunja_bucket_uncertain")

    def list_project_tasks(self, project_id: int) -> list[dict[str, object]]:
        status, payload = self._http.request(
            "GET",
            f"{self.base_url}/api/v2/projects/{project_id}/tasks?per_page=100",
            headers=self._headers(),
        )
        items = payload.get("items")
        if status != 200 or not isinstance(items, list):
            raise VikunjaError("vikunja_read_failed")
        return [item for item in items if isinstance(item, dict)]

    def find_video(self, title: str, *, project_id: int = 2) -> dict[str, object] | str | None:
        needle = title.casefold()
        matches = [
            task
            for task in self.list_project_tasks(project_id)
            if needle and needle in str(task.get("title", "")).casefold()
        ]
        if len(matches) > 1:
            return "ambiguous"
        return matches[0] if matches else None

    def create_video(self, title: str, due: str, *, project_id: int = 2) -> dict[str, object]:
        status, payload = self._http.request(
            "POST",
            f"{self.base_url}/api/v2/projects/{project_id}/tasks",
            headers={**self._headers(), "Content-Type": "application/json"},
            body=json.dumps({"title": title, "due_date": due, "hex_color": "009e73"}).encode(),
        )
        if status not in {200, 201} or not isinstance(payload.get("id"), int):
            raise VikunjaError("video_create_failed")
        return payload

    def current_user(self) -> dict[str, object]:
        status, payload = self._http.request(
            "GET", f"{self.base_url}/api/v2/user", headers=self._headers()
        )
        if status != 200 or not isinstance(payload.get("id"), int):
            raise VikunjaError("vikunja_identity_failed")
        return payload
