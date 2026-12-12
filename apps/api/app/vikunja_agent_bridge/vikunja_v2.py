"""Minimal Vikunja v2 write client for partner-send finalization.

Loopback URL and token come from the environment. This is not an admin client:
it reads one task, paginates its comments, posts one comment, and moves a bucket.
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from app.vikunja_agent_bridge.operations import VideoCreateAction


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
        video_project_id: int | None = None,
        video_view_id: int | None = None,
        video_bucket_id: int | None = None,
        http: HttpTransport | None = None,
        write_gate: Callable[[str], None] | None = None,
    ) -> None:
        self.base_url = (base_url or os.environ.get("VIKUNJA_BASE_URL", "")).rstrip("/")
        self.token = token if token is not None else os.environ.get("VIKUNJA_TOKEN", "")
        self.project_id = project_id or int(os.environ.get("VIKUNJA_PROJECT_ID", "0"))
        self.view_id = view_id or int(os.environ.get("VIKUNJA_VIEW_ID", "0"))
        self.video_project_id = video_project_id or int(
            os.environ.get("VIKUNJA_VIDEO_PROJECT_ID", "2")
        )
        self.video_view_id = video_view_id or int(os.environ.get("VIKUNJA_VIDEO_VIEW_ID", "0"))
        self.video_bucket_id = video_bucket_id or int(
            os.environ.get("VIKUNJA_VIDEO_BUCKET_ID", "0")
        )
        parsed = urllib.parse.urlparse(self.base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise VikunjaError("vikunja_url_invalid")
        if parsed.scheme == "http" and parsed.hostname != "127.0.0.1":
            raise VikunjaError("vikunja_url_invalid")
        if not self.token or self.project_id <= 0 or self.view_id <= 0:
            raise VikunjaError("vikunja_config_missing")
        self._http = http or UrllibTransport()
        self._write_gate = write_gate

    def set_write_gate(self, gate: Callable[[str], None]) -> None:
        self._write_gate = gate

    def _before_write(self, operation: str) -> None:
        if self._write_gate is None:
            raise VikunjaError("write_gate_missing")
        self._write_gate(f"vikunja:{operation}")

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

    def _paginate(self, path: str, *, per_page: int) -> list[dict[str, object]]:
        collected: list[dict[str, object]] = []
        seen_ids: set[int] = set()
        expected_pages: int | None = None
        expected_total: int | None = None
        page = 1
        while True:
            separator = "&" if "?" in path else "?"
            status, payload = self._http.request(
                "GET",
                f"{self.base_url}/api/v2{path}{separator}page={page}&per_page={per_page}",
                headers=self._headers(),
            )
            items = payload.get("items")
            reported_page = payload.get("page")
            reported_pages = payload.get("total_pages")
            reported_total = payload.get("total")
            if (
                status != 200
                or not isinstance(items, list)
                or not all(isinstance(item, dict) for item in items)
                or isinstance(reported_page, bool)
                or not isinstance(reported_page, int)
                or reported_page != page
                or isinstance(reported_pages, bool)
                or not isinstance(reported_pages, int)
                or not 1 <= reported_pages <= 100
                or isinstance(reported_total, bool)
                or not isinstance(reported_total, int)
                or reported_total < 0
            ):
                raise VikunjaError("vikunja_pagination_invalid")
            if expected_pages is None:
                expected_pages = reported_pages
                expected_total = reported_total
            elif reported_pages != expected_pages or reported_total != expected_total:
                raise VikunjaError("vikunja_pagination_invalid")
            for item in items:
                raw_id = item.get("id")
                if (
                    isinstance(raw_id, bool)
                    or not isinstance(raw_id, int)
                    or raw_id <= 0
                    or raw_id in seen_ids
                ):
                    raise VikunjaError("vikunja_pagination_invalid")
                seen_ids.add(raw_id)
                collected.append(item)
            if page == expected_pages:
                break
            page += 1
        if expected_total != len(collected):
            raise VikunjaError("vikunja_pagination_invalid")
        return collected

    def task_bucket(self, task_id: int) -> int:
        task = self.get_task(task_id)
        bucket = task.get("bucket_id")
        if not isinstance(bucket, int):
            raise VikunjaError("vikunja_bucket_missing")
        return bucket

    def _paginate_comments(self, task_id: int, *, per_page: int) -> list[dict[str, object]]:
        """Read Vikunja's comment pages, including its canonical empty page."""
        collected: list[dict[str, object]] = []
        seen_ids: set[int] = set()
        expected_pages: int | None = None
        expected_total: int | None = None
        page = 1
        while True:
            status, payload = self._http.request(
                "GET",
                f"{self.base_url}/api/v2/tasks/{task_id}/comments?page={page}&per_page={per_page}",
                headers=self._headers(),
            )
            items = payload.get("items")
            reported_page = payload.get("page")
            reported_per_page = payload.get("per_page")
            reported_pages = payload.get("total_pages")
            reported_total = payload.get("total")
            if (
                status != 200
                or not isinstance(items, list)
                or not all(isinstance(item, dict) for item in items)
                or isinstance(reported_page, bool)
                or not isinstance(reported_page, int)
                or reported_page != page
                or isinstance(reported_per_page, bool)
                or not isinstance(reported_per_page, int)
                or reported_per_page != per_page
                or isinstance(reported_pages, bool)
                or not isinstance(reported_pages, int)
                or not 0 <= reported_pages <= 100
                or isinstance(reported_total, bool)
                or not isinstance(reported_total, int)
                or reported_total < 0
            ):
                raise VikunjaError("vikunja_pagination_invalid")
            if reported_total == 0:
                if page != 1 or reported_pages != 0 or items:
                    raise VikunjaError("vikunja_pagination_invalid")
                return []
            if reported_pages < 1 or reported_pages != (reported_total + per_page - 1) // per_page:
                raise VikunjaError("vikunja_pagination_invalid")
            if expected_pages is None:
                expected_pages = reported_pages
                expected_total = reported_total
            elif reported_pages != expected_pages or reported_total != expected_total:
                raise VikunjaError("vikunja_pagination_invalid")
            expected_items = (
                per_page
                if page < reported_pages
                else reported_total - per_page * (reported_pages - 1)
            )
            if len(items) != expected_items:
                raise VikunjaError("vikunja_pagination_invalid")
            for item in items:
                raw_id = item.get("id")
                if (
                    isinstance(raw_id, bool)
                    or not isinstance(raw_id, int)
                    or raw_id <= 0
                    or raw_id in seen_ids
                ):
                    raise VikunjaError("vikunja_pagination_invalid")
                seen_ids.add(raw_id)
                collected.append(item)
            if page == expected_pages:
                break
            page += 1
        if expected_total != len(collected):
            raise VikunjaError("vikunja_pagination_invalid")
        return collected

    def list_comments(self, task_id: int) -> list[dict[str, object]]:
        return self._paginate_comments(task_id, per_page=50)

    def _paginate_task_labels(self, task_id: int, *, per_page: int) -> list[dict[str, object]]:
        """Read the authoritative per-task label relation, including empty pages."""
        collected: list[dict[str, object]] = []
        seen_ids: set[int] = set()
        expected_pages: int | None = None
        expected_total: int | None = None
        page = 1
        while True:
            status, payload = self._http.request(
                "GET",
                f"{self.base_url}/api/v2/tasks/{task_id}/labels?page={page}&per_page={per_page}",
                headers=self._headers(),
            )
            items = payload.get("items")
            reported_page = payload.get("page")
            reported_per_page = payload.get("per_page")
            reported_pages = payload.get("total_pages")
            reported_total = payload.get("total")
            if (
                status != 200
                or not isinstance(items, list)
                or not all(isinstance(item, dict) for item in items)
                or isinstance(reported_page, bool)
                or not isinstance(reported_page, int)
                or reported_page != page
                or isinstance(reported_per_page, bool)
                or not isinstance(reported_per_page, int)
                or reported_per_page != per_page
                or isinstance(reported_pages, bool)
                or not isinstance(reported_pages, int)
                or not 0 <= reported_pages <= 100
                or isinstance(reported_total, bool)
                or not isinstance(reported_total, int)
                or reported_total < 0
            ):
                raise VikunjaError("vikunja_label_pagination_invalid")
            if reported_total == 0:
                if page != 1 or reported_pages != 0 or items:
                    raise VikunjaError("vikunja_label_pagination_invalid")
                return []
            if reported_pages < 1 or reported_pages != (reported_total + per_page - 1) // per_page:
                raise VikunjaError("vikunja_label_pagination_invalid")
            if expected_pages is None:
                expected_pages = reported_pages
                expected_total = reported_total
            elif reported_pages != expected_pages or reported_total != expected_total:
                raise VikunjaError("vikunja_label_pagination_invalid")
            expected_items = (
                per_page
                if page < reported_pages
                else reported_total - per_page * (reported_pages - 1)
            )
            if len(items) != expected_items:
                raise VikunjaError("vikunja_label_pagination_invalid")
            for item in items:
                raw_id = item.get("id")
                title = item.get("title")
                item_task_id = item.get("task_id") if "task_id" in item else task_id
                if (
                    isinstance(raw_id, bool)
                    or not isinstance(raw_id, int)
                    or raw_id <= 0
                    or raw_id in seen_ids
                    or not isinstance(title, str)
                    or isinstance(item_task_id, bool)
                    or not isinstance(item_task_id, int)
                    or item_task_id != task_id
                ):
                    raise VikunjaError("vikunja_label_pagination_invalid")
                seen_ids.add(raw_id)
                collected.append(item)
            if page == expected_pages:
                break
            page += 1
        if expected_total != len(collected):
            raise VikunjaError("vikunja_label_pagination_invalid")
        return collected

    def task_labels(self, task_id: int) -> list[dict[str, object]]:
        if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0:
            raise VikunjaError("vikunja_label_pagination_invalid")
        return self._paginate_task_labels(task_id, per_page=50)

    def comments_containing(self, task_id: int, event_key: str) -> list[str]:
        marker = f"Event-Key: {event_key}"
        return [
            str(item.get("comment"))
            for item in self.list_comments(task_id)
            if marker in str(item.get("comment", "")).splitlines()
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
            self._before_write("post_comment")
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
        path = f"/projects/{self.project_id}/views/{self.view_id}/buckets/{bucket_id}/tasks"
        try:
            self._before_write("move_bucket")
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
        return self._paginate(f"/projects/{project_id}/tasks", per_page=100)

    def list_labels(self) -> list[dict[str, object]]:
        payload = self._get("/labels?page=1&per_page=100")
        items = payload.get("items")
        total_pages = payload.get("total_pages")
        if not isinstance(items, list) or total_pages != 1:
            raise VikunjaError("vikunja_label_inventory_invalid")
        return [item for item in items if isinstance(item, dict)]

    @staticmethod
    def _normalized(value: object) -> str:
        text = unicodedata.normalize("NFKD", str(value)).casefold()
        return " ".join(re.findall(r"[a-z0-9]+", text))

    def find_video(
        self,
        title: str,
        *,
        project_id: int | None = None,
        brand: str = "",
        product: str = "",
        source_link: str = "",
        due: str = "",
    ) -> dict[str, object] | str | None:
        requested = {
            token
            for token in self._normalized(" ".join((title, brand, product))).split()
            if len(token) > 1
        }
        scored: list[tuple[int, dict[str, object]]] = []
        for task in self.list_project_tasks(project_id or self.video_project_id):
            haystack = self._normalized(f"{task.get('title', '')} {task.get('description', '')}")
            tokens = set(haystack.split())
            score = len(requested & tokens)
            if requested and requested <= tokens:
                score += len(requested)
            if (
                source_link
                and source_link.casefold() in str(task.get("description", "")).casefold()
            ):
                score += 4
            if due and str(task.get("due_date", ""))[:10] == due[:10]:
                score += 2
            if score:
                scored.append((score, task))
        if not scored:
            return None
        best = max(score for score, _task in scored)
        matches = [task for score, task in scored if score == best]
        if len(matches) > 1:
            return "ambiguous"
        return matches[0] if matches else None

    @staticmethod
    def _video_create_candidate_exact(
        task: dict[str, object], action: VideoCreateAction, *, expected_id: int
    ) -> bool:
        creator = task.get("created_by")
        return bool(
            task.get("id") == expected_id
            and task.get("project_id") == action.project_id
            and task.get("title") == action.title
            and str(task.get("due_date", ""))[:10] == action.due_date
            and task.get("description") == action.marker
            and isinstance(creator, dict)
            and creator.get("id") == action.actor_id
        )

    def create_video_once(self, action: VideoCreateAction) -> dict[str, object]:
        """Dispatch one claimed create. Callers must already be WRITE_UNCERTAIN."""
        self._before_write("create_task")
        status, payload = self._http.request(
            "POST",
            f"{self.base_url}/api/v2/projects/{action.project_id}/tasks",
            headers={**self._headers(), "Content-Type": "application/json"},
            body=json.dumps(
                {
                    "title": action.title,
                    "due_date": action.due_date,
                    "description": action.marker,
                    "hex_color": "009e73",
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode(),
        )
        if status not in {200, 201}:
            raise VikunjaError("video_create_uncertain")
        task_id = payload.get("id")
        if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0:
            raise VikunjaError("video_create_uncertain")
        return payload

    def reconcile_video_create(self, action: VideoCreateAction) -> dict[str, object]:
        """Resolve a sticky create only from the complete exact marker candidate set."""
        exact: list[dict[str, object]] = []
        contradictions = 0
        for listed in self.list_project_tasks(action.project_id):
            description = listed.get("description")
            marker_related = (
                isinstance(description, str) and action.marker in description.splitlines()
            )
            if not marker_related:
                continue
            raw_id = listed.get("id")
            if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id <= 0:
                contradictions += 1
                continue
            observed = self.get_task(raw_id)
            list_exact = self._video_create_candidate_exact(listed, action, expected_id=raw_id)
            read_exact = self._video_create_candidate_exact(observed, action, expected_id=raw_id)
            if list_exact and read_exact:
                exact.append(observed)
            else:
                contradictions += 1
        if contradictions:
            raise VikunjaError("video_create_contradiction")
        if len(exact) > 1:
            raise VikunjaError("video_create_ambiguous")
        if not exact:
            raise VikunjaError("video_create_not_visible")
        return exact[0]

    def create_video(
        self, title: str, due: str, *, project_id: int | None = None
    ) -> dict[str, object]:
        target_project = project_id or self.video_project_id
        if self.video_view_id <= 0 or self.video_bucket_id <= 0:
            raise VikunjaError("video_bucket_config_missing")
        self._before_write("create_task")
        status, payload = self._http.request(
            "POST",
            f"{self.base_url}/api/v2/projects/{target_project}/tasks",
            headers={**self._headers(), "Content-Type": "application/json"},
            body=json.dumps({"title": title, "due_date": due, "hex_color": "009e73"}).encode(),
        )
        raw_task_id = payload.get("id")
        if status not in {200, 201} or not isinstance(raw_task_id, int):
            raise VikunjaError("video_create_failed")
        task_id = raw_task_id
        self.ensure_video_bucket(task_id, project_id=target_project)
        observed = self.get_task(task_id)
        if (
            observed.get("project_id") != target_project
            or observed.get("bucket_id") != self.video_bucket_id
            or str(observed.get("due_date", ""))[:10] != due[:10]
            or observed.get("hex_color") != "009e73"
        ):
            raise VikunjaError("video_create_readback_failed")
        return observed

    def ensure_video_bucket(self, task_id: int, *, project_id: int | None = None) -> None:
        target_project = project_id or self.video_project_id
        if self.task_bucket(task_id) == self.video_bucket_id:
            return
        self._before_write("move_created_task")
        try:
            status, _moved = self._http.request(
                "PUT",
                f"{self.base_url}/api/v2/projects/{target_project}/views/"
                f"{self.video_view_id}/buckets/{self.video_bucket_id}/tasks",
                headers={**self._headers(), "Content-Type": "application/json"},
                body=json.dumps({"task_id": task_id}).encode(),
            )
        except (TimeoutError, urllib.error.URLError) as error:
            if self.task_bucket(task_id) == self.video_bucket_id:
                return
            raise VikunjaError("video_bucket_uncertain") from error
        if status != 200 and self.task_bucket(task_id) != self.video_bucket_id:
            raise VikunjaError("video_bucket_uncertain")

    @staticmethod
    def _has_relation(task: dict[str, object], kind: str, other_id: int) -> bool:
        related = task.get("related_tasks")
        if not isinstance(related, dict):
            return False
        rows = related.get(kind)
        return isinstance(rows, list) and any(
            isinstance(row, dict) and row.get("id") == other_id for row in rows
        )

    def relate(self, parent_id: int, child_id: int) -> None:
        parent = self.get_task(parent_id)
        child = self.get_task(child_id)
        if self._has_relation(parent, "subtask", child_id) and self._has_relation(
            child, "parenttask", parent_id
        ):
            return
        self._before_write("create_relation")
        status, _payload = self._http.request(
            "PUT",
            f"{self.base_url}/api/v2/tasks/{parent_id}/relations",
            headers={**self._headers(), "Content-Type": "application/json"},
            body=json.dumps({"relation_kind": "subtask", "other_task_id": child_id}).encode(),
        )
        if status not in {200, 201}:
            raise VikunjaError("video_relation_failed")
        parent = self.get_task(parent_id)
        child = self.get_task(child_id)
        if not self._has_relation(parent, "subtask", child_id) or not self._has_relation(
            child, "parenttask", parent_id
        ):
            raise VikunjaError("video_relation_readback_failed")

    def current_user(self) -> dict[str, object]:
        status, payload = self._http.request(
            "GET", f"{self.base_url}/api/v2/user", headers=self._headers()
        )
        if status != 200 or not isinstance(payload.get("id"), int):
            raise VikunjaError("vikunja_identity_failed")
        return payload

    def project_owner_id(self, project_id: int) -> int:
        # The project read proves access without requiring share-management
        # permission from the least-privilege automation token.
        project = self._get(f"/projects/{project_id}")
        owner = project.get("owner")
        owner_id = owner.get("id") if isinstance(owner, dict) else None
        if not isinstance(owner_id, int) or isinstance(owner_id, bool) or owner_id <= 0:
            raise VikunjaError("vikunja_identity_failed")
        return owner_id
