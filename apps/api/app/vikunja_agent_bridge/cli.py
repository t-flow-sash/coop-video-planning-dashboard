"""Host entrypoint for the persistent Vikunja dialog worker."""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

from app.vikunja_agent_bridge.runtime import DialogRuntime, RuntimeComment


class LiveVikunja:
    def __init__(self, base_url: str, token: str) -> None:
        self.base = base_url.rstrip("/") + "/api/v2"
        self.token = token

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


class LiveHermes:
    def __init__(self, base_url: str, key: str) -> None:
        self.base = base_url.rstrip("/")
        self.key = key

    def _request(self, method: str, path: str, payload: dict[str, object] | None = None) -> dict[str, object]:
        data = None if payload is None else json.dumps(payload).encode()
        request = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                body = json.loads(response.read().decode())
        except urllib.error.HTTPError as error:
            raise ValueError("hermes_unavailable") from error
        if not isinstance(body, dict):
            raise ValueError("hermes_response_invalid")
        return body

    def capabilities(self) -> dict[str, object]:
        return self._request("GET", "/v1/capabilities")

    def submit(self, *, session_id: str, admission_key: str, text: str) -> str:
        body = self._request(
            "POST",
            "/v1/runs",
            {
                "session_id": session_id,
                "idempotency_key": admission_key,
                "input": text,
            },
        )
        run_id = body.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("hermes_run_uncertain")
        return run_id

    def status_of(self, run_id: str) -> dict[str, object]:
        return self._request("GET", f"/v1/runs/{run_id}")


def main() -> int:
    command = sys.argv[1] if len(sys.argv) > 1 else "poll"
    database = Path(os.environ["DIALOG_STATE_DB"])
    runtime = DialogRuntime(
        database,
        LiveVikunja(os.environ["VIKUNJA_URL"], os.environ["VIKUNJA_TOKEN"]),
        LiveHermes(os.environ["HERMES_RUNS_URL"], os.environ["HERMES_API_KEY"]),
        project_id=int(os.environ.get("VIKUNJA_PROJECT_ID", "3")),
    )
    if command == "baseline":
        runtime.baseline()
    elif command == "poll":
        runtime.poll()
        runtime.deliver()
    else:
        return 2
    print(json.dumps({"outcome": "ok", "command": command}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
