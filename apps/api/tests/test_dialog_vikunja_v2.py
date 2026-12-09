from __future__ import annotations

import json

import pytest

from app.vikunja_agent_bridge.vikunja_v2 import VikunjaV2Client

pytestmark = pytest.mark.no_db


class FakeHttp:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, bytes | None]] = []
        self.fail_post = True
        self.comments = [
            {"id": 1, "comment": "[IN] alt\nEvent-Key: gmail:acct:in-1"},
        ]

    def request(self, method: str, url: str, *, headers=None, body=None):
        self.calls.append((method, url, body))
        if method == "GET" and "/comments" in url and "page=1" in url:
            return 200, {"items": self.comments, "page": 1, "total_pages": 2, "total": 2}
        if method == "GET" and "/comments" in url and "page=2" in url:
            return 200, {
                "items": [{"id": 2, "comment": "[IN] neu\nEvent-Key: gmail:acct:in-2"}],
                "page": 2,
                "total_pages": 2,
                "total": 2,
            }
        if method == "GET" and url.endswith("/tasks/28"):
            return 200, {"id": 28, "bucket_id": 13}
        if method == "POST" and url.endswith("/comments"):
            if self.fail_post:
                self.fail_post = False
                self.comments.append(json.loads(body.decode()))
                raise TimeoutError("ack_lost")
            return 201, {"id": 9}
        if method == "PUT" and "/buckets/18/tasks" in url:
            return 200, {"task_id": 28, "bucket_id": 18}
        return 404, {}


def test_comment_pagination_and_lost_ack_reconcile() -> None:
    http = FakeHttp()
    client = VikunjaV2Client("http://127.0.0.1:3456", "token", project_id=3, view_id=16, http=http)

    rows = client.list_comments(28)
    body = "[OUT] jetzt\nEvent-Key: gmail:thread-1:msg-1"
    comment_id = client.post_comment(28, body, event_key="gmail:thread-1:msg-1")
    again = client.comments_containing(28, "gmail:thread-1:msg-1")

    assert [row["id"] for row in rows] == [1, 2]
    assert comment_id == 0
    assert len(again) == 1
    assert sum(1 for call in http.calls if call[0] == "POST") == 1


def test_move_bucket_uses_v2_put() -> None:
    http = FakeHttp()
    client = VikunjaV2Client("http://127.0.0.1:3456", "token", project_id=3, view_id=16, http=http)

    client.move_bucket(28, 18)

    method, url, body = http.calls[-1]
    assert method == "PUT"
    assert url.endswith("/projects/3/views/16/buckets/18/tasks")
    assert json.loads(body) == {"task_id": 28}
    assert "token" not in url
