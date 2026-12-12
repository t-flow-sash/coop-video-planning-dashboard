from __future__ import annotations

import json

import pytest

from app.vikunja_agent_bridge.vikunja_v2 import VikunjaError, VikunjaV2Client

pytestmark = pytest.mark.no_db


class FakeHttp:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, bytes | None]] = []
        self.fail_post = True
        self.relation_written = False
        self.video_bucket = 1
        self.fail_video_move = False
        self.comments = [
            {"id": 1, "comment": "[IN] alt\nEvent-Key: gmail:acct:in-1"},
        ]
        self.project_pages = {
            1: [
                {
                    "id": 12,
                    "title": "Aqara Hub M3 - Review",
                    "description": "Quelle: https://example.test/aqara-m3",
                    "due_date": "2026-12-20",
                }
            ],
            2: [],
        }

    def request(self, method: str, url: str, *, headers=None, body=None):
        self.calls.append((method, url, body))
        if method == "GET" and "/comments" in url and "page=1" in url:
            return 200, {
                "$schema": "http://127.0.0.1:3456/api/v2/schemas/PaginatedTaskComment.json",
                "items": self.comments,
                "page": 1,
                "per_page": 50,
                "total_pages": 1,
                "total": len(self.comments),
            }
        if method == "GET" and url.endswith("/tasks/28"):
            return 200, {
                "id": 28,
                "bucket_id": 13,
                "related_tasks": {"parenttask": [{"id": 12}]} if self.relation_written else {},
            }
        if method == "GET" and url.endswith("/tasks/12"):
            return 200, {
                "id": 12,
                "related_tasks": {"subtask": [{"id": 28}]} if self.relation_written else {},
            }
        if method == "GET" and url.endswith("/tasks/44"):
            return 200, {
                "id": 44,
                "project_id": 2,
                "bucket_id": self.video_bucket,
                "title": "New Video",
                "due_date": "2026-12-22",
                "hex_color": "009e73",
            }
        if method == "GET" and "/projects/2/tasks" in url:
            page = int(url.split("page=", 1)[1].split("&", 1)[0])
            return 200, {
                "items": self.project_pages[page],
                "page": page,
                "total_pages": 2,
                "total": sum(len(items) for items in self.project_pages.values()),
            }
        if method == "POST" and url.endswith("/comments"):
            if self.fail_post:
                self.fail_post = False
                assert body is not None
                self.comments.append({"id": 3, **json.loads(body.decode())})
                raise TimeoutError("ack_lost")
            return 201, {"id": 9}
        if method == "PUT" and "/buckets/18/tasks" in url:
            return 200, {"task_id": 28, "bucket_id": 18}
        if method == "PUT" and url.endswith("/tasks/12/relations"):
            self.relation_written = True
            return 200, {"relation_kind": "subtask", "other_task_id": 28}
        if method == "POST" and url.endswith("/projects/2/tasks"):
            return 201, {
                "id": 44,
                "project_id": 2,
                "title": "New Video",
                "due_date": "2026-12-22",
                "hex_color": "009e73",
            }
        if method == "PUT" and "/projects/2/views/9/buckets/7/tasks" in url:
            self.video_bucket = 7
            if self.fail_video_move:
                self.fail_video_move = False
                raise TimeoutError("bucket_ack_lost")
            return 200, {"task_id": 44, "bucket_id": 7}
        return 404, {}


def test_comment_read_and_lost_ack_reconcile() -> None:
    http = FakeHttp()
    client = VikunjaV2Client(
        "http://127.0.0.1:3456",
        "token",
        project_id=3,
        view_id=16,
        http=http,
        write_gate=lambda _operation: None,
    )

    rows = client.list_comments(28)
    body = "[OUT] jetzt\nEvent-Key: gmail:thread-1:msg-1"
    comment_id = client.post_comment(28, body, event_key="gmail:thread-1:msg-1")
    again = client.comments_containing(28, "gmail:thread-1:msg-1")

    assert [row["id"] for row in rows] == [1]
    assert comment_id == 0
    assert len(again) == 1
    assert sum(1 for call in http.calls if call[0] == "POST") == 1


def test_move_bucket_uses_v2_put() -> None:
    http = FakeHttp()
    client = VikunjaV2Client(
        "http://127.0.0.1:3456",
        "token",
        project_id=3,
        view_id=16,
        http=http,
        write_gate=lambda _operation: None,
    )

    client.move_bucket(28, 18)

    method, url, body = http.calls[-1]
    assert method == "PUT"
    assert url.endswith("/projects/3/views/16/buckets/18/tasks")
    assert json.loads(body) == {"task_id": 28}
    assert "token" not in url


def test_video_search_paginates_and_normalizes_title() -> None:
    http = FakeHttp()
    client = VikunjaV2Client(
        "http://127.0.0.1:3456",
        "token",
        project_id=3,
        view_id=16,
        http=http,
        write_gate=lambda _operation: None,
    )

    found = client.find_video(
        "AQARA hub-m3 review",
        brand="Aqara",
        product="Hub M3",
        source_link="https://example.test/aqara-m3",
        due="2026-12-20",
    )

    assert isinstance(found, dict) and found["id"] == 12
    assert sum("/projects/2/tasks" in call[1] for call in http.calls) == 2


def test_video_search_returns_ambiguous_for_equal_semantic_matches() -> None:
    http = FakeHttp()
    http.project_pages[2] = [dict(http.project_pages[1][0], id=13)]
    client = VikunjaV2Client(
        "http://127.0.0.1:3456",
        "token",
        project_id=3,
        view_id=16,
        http=http,
        write_gate=lambda _operation: None,
    )

    assert client.find_video("Aqara Hub M3 Review", brand="Aqara", product="Hub M3") == "ambiguous"


def test_relation_is_written_and_both_directions_are_read_back() -> None:
    http = FakeHttp()
    client = VikunjaV2Client(
        "http://127.0.0.1:3456",
        "token",
        project_id=3,
        view_id=16,
        http=http,
        write_gate=lambda _operation: None,
    )

    client.relate(12, 28)

    method, url, body = next(call for call in http.calls if call[1].endswith("/relations"))
    assert method == "PUT"
    assert url.endswith("/tasks/12/relations")
    assert json.loads(body or b"{}") == {"relation_kind": "subtask", "other_task_id": 28}


def test_video_create_sets_green_due_and_configured_bucket() -> None:
    http = FakeHttp()
    mutations: list[str] = []
    client = VikunjaV2Client(
        "http://127.0.0.1:3456",
        "token",
        project_id=3,
        view_id=16,
        video_project_id=2,
        video_view_id=9,
        video_bucket_id=7,
        http=http,
        write_gate=mutations.append,
    )

    created = client.create_video("New Video", "2026-12-22")

    assert created["id"] == 44
    assert mutations == ["vikunja:create_task", "vikunja:move_created_task"]
    assert any("/projects/2/views/9/buckets/7/tasks" in call[1] for call in http.calls)


def test_video_bucket_lost_ack_reconciles_without_second_write() -> None:
    http = FakeHttp()
    http.fail_video_move = True
    writes: list[str] = []
    client = VikunjaV2Client(
        "http://127.0.0.1:3456",
        "token",
        project_id=3,
        view_id=16,
        video_project_id=2,
        video_view_id=9,
        video_bucket_id=7,
        http=http,
        write_gate=writes.append,
    )

    client.ensure_video_bucket(44)

    assert writes == ["vikunja:move_created_task"]
    assert sum(method == "PUT" and "/buckets/7/" in url for method, url, _ in http.calls) == 1


class PageHttp:
    def __init__(self, pages: list[dict[str, object]]) -> None:
        self.pages = pages
        self.calls: list[str] = []

    def request(self, method: str, url: str, *, headers=None, body=None):
        assert method == "GET"
        self.calls.append(url)
        page = int(url.split("page=", 1)[1].split("&", 1)[0])
        return 200, self.pages[page - 1]


def _client(http: PageHttp) -> VikunjaV2Client:
    return VikunjaV2Client(
        "http://127.0.0.1:3456",
        "token",
        project_id=3,
        view_id=16,
        http=http,
        write_gate=lambda _operation: None,
    )


class CommentPageHttp:
    def __init__(self, pages: list[dict[str, object] | tuple[int, dict[str, object]]]) -> None:
        self.pages = pages
        self.calls: list[str] = []

    def request(self, method: str, url: str, *, headers=None, body=None):
        assert method == "GET"
        self.calls.append(url)
        page = int(url.split("page=", 1)[1].split("&", 1)[0])
        response = self.pages[page - 1]
        return response if isinstance(response, tuple) else (200, response)


def _comment_client(http: CommentPageHttp) -> VikunjaV2Client:
    return VikunjaV2Client(
        "http://127.0.0.1:3456",
        "token",
        project_id=3,
        view_id=16,
        http=http,
        write_gate=lambda _operation: None,
    )


def _comment_page(
    *,
    items: list[object],
    page: int = 1,
    per_page: int = 50,
    total: int | None = None,
    total_pages: int = 1,
) -> dict[str, object]:
    return {
        "$schema": "http://127.0.0.1:3456/api/v2/schemas/PaginatedTaskComment.json",
        "items": items,
        "page": page,
        "per_page": per_page,
        "total": len(items) if total is None else total,
        "total_pages": total_pages,
    }


def test_comments_accept_live_vikunja_empty_zero_page_contract() -> None:
    http = CommentPageHttp([_comment_page(items=[], total=0, total_pages=0)])

    assert _comment_client(http).list_comments(28) == []
    assert len(http.calls) == 1


def test_comments_collect_complete_live_multi_page_inventory() -> None:
    http = CommentPageHttp(
        [
            _comment_page(items=[{"id": 1}, {"id": 2}], page=1, per_page=2, total=5, total_pages=3),
            _comment_page(items=[{"id": 3}, {"id": 4}], page=2, per_page=2, total=5, total_pages=3),
            _comment_page(items=[{"id": 5}], page=3, per_page=2, total=5, total_pages=3),
        ]
    )
    client = VikunjaV2Client(
        "http://127.0.0.1:3456",
        "token",
        project_id=3,
        view_id=16,
        http=http,
    )

    assert [row["id"] for row in client._paginate_comments(28, per_page=2)] == [1, 2, 3, 4, 5]
    assert len(http.calls) == 3


@pytest.mark.parametrize(
    "pages",
    [
        [_comment_page(items=["bad"])],
        [_comment_page(items=[{"id": True}])],
        [_comment_page(items=[{"id": 0}])],
        [_comment_page(items=[], page=True, total=0, total_pages=0)],
        [_comment_page(items=[], per_page=True, total=0, total_pages=0)],
        [_comment_page(items=[], per_page=49, total=0, total_pages=0)],
        [_comment_page(items=[{"id": 1}], total=1, total_pages=0)],
        [_comment_page(items=[], total=1, total_pages=0)],
        [_comment_page(items=[{"id": 1}], total=2, total_pages=1)],
        [
            _comment_page(items=[{"id": 1}], page=1, total=2, total_pages=2),
            _comment_page(items=[{"id": 1}], page=2, total=2, total_pages=2),
        ],
        [
            _comment_page(items=[{"id": 1}], page=1, total=2, total_pages=2),
            _comment_page(items=[{"id": 2}], page=1, total=2, total_pages=2),
        ],
        [
            _comment_page(items=[{"id": 1}], page=1, total=2, total_pages=2),
            _comment_page(items=[{"id": 2}], page=2, total=3, total_pages=2),
        ],
        [(500, _comment_page(items=[], total=0, total_pages=0))],
    ],
)
def test_comments_reject_malformed_duplicate_loop_overlap_and_incomplete_pages(
    pages: list[dict[str, object] | tuple[int, dict[str, object]]],
) -> None:
    with pytest.raises(VikunjaError, match="vikunja_pagination_invalid"):
        _comment_client(CommentPageHttp(pages)).list_comments(28)


class IdentityHttp:
    def __init__(self, project: dict[str, object], user: dict[str, object]) -> None:
        self.project = project
        self.user = user
        self.calls: list[str] = []

    def request(self, method: str, url: str, *, headers=None, body=None):
        assert method == "GET"
        self.calls.append(url)
        if url.endswith("/api/v2/projects/3"):
            return 200, self.project
        if url.endswith("/api/v2/user"):
            return 200, self.user
        raise AssertionError(f"unexpected URL: {url}")


class TaskLabelHttp:
    def __init__(self, pages: list[dict[str, object] | tuple[int, dict[str, object]]]) -> None:
        self.pages = pages
        self.calls: list[str] = []

    def request(self, method: str, url: str, *, headers=None, body=None):
        assert method == "GET"
        self.calls.append(url)
        page = int(url.split("page=", 1)[1].split("&", 1)[0])
        response = self.pages[page - 1]
        return response if isinstance(response, tuple) else (200, response)


def _label_page(
    *,
    items: list[object],
    page: int = 1,
    per_page: int = 50,
    total: int | None = None,
    total_pages: int = 1,
) -> dict[str, object]:
    return {
        "$schema": "http://127.0.0.1:3456/api/v2/schemas/PaginatedLabelWithTaskID.json",
        "items": items,
        "page": page,
        "per_page": per_page,
        "total": len(items) if total is None else total,
        "total_pages": total_pages,
    }


def _label_client(http: TaskLabelHttp) -> VikunjaV2Client:
    return VikunjaV2Client(
        "http://127.0.0.1:3456",
        "token",
        project_id=3,
        view_id=16,
        http=http,
    )


def test_task_labels_accept_live_empty_and_nonempty_shapes() -> None:
    empty = TaskLabelHttp([_label_page(items=[], total=0, total_pages=0)])
    present = TaskLabelHttp([_label_page(items=[{"id": 3, "title": "mute", "description": ""}])])

    assert _label_client(empty).task_labels(20) == []
    assert _label_client(present).task_labels(20) == [{"id": 3, "title": "mute", "description": ""}]


def test_task_labels_collect_full_multi_page_inventory() -> None:
    http = TaskLabelHttp(
        [
            _label_page(
                items=[{"id": 1, "title": "a"}, {"id": 2, "title": "b"}],
                page=1,
                per_page=2,
                total=3,
                total_pages=2,
            ),
            _label_page(
                items=[{"id": 3, "title": "c"}],
                page=2,
                per_page=2,
                total=3,
                total_pages=2,
            ),
        ]
    )

    assert [row["id"] for row in _label_client(http)._paginate_task_labels(20, per_page=2)] == [
        1,
        2,
        3,
    ]
    assert len(http.calls) == 2


@pytest.mark.parametrize(
    "pages",
    [
        [_label_page(items=["bad"])],
        [_label_page(items=[{"id": True, "title": "mute"}])],
        [_label_page(items=[{"id": 3, "title": None}])],
        [_label_page(items=[{"id": 3, "title": "mute", "task_id": True}])],
        [_label_page(items=[{"id": 3, "title": "mute", "task_id": 21}])],
        [_label_page(items=[], page=True, total=0, total_pages=0)],
        [_label_page(items=[], per_page=49, total=0, total_pages=0)],
        [_label_page(items=[{"id": 3, "title": "mute"}], total=1, total_pages=0)],
        [_label_page(items=[], total=1, total_pages=0)],
        [_label_page(items=[{"id": 3, "title": "mute"}], total=2, total_pages=1)],
        [
            _label_page(items=[{"id": 3, "title": "mute"}], page=1, total=2, total_pages=2),
            _label_page(items=[{"id": 3, "title": "mute"}], page=2, total=2, total_pages=2),
        ],
        [
            _label_page(items=[{"id": 3, "title": "mute"}], page=1, total=2, total_pages=2),
            _label_page(items=[{"id": 4, "title": "other"}], page=1, total=2, total_pages=2),
        ],
        [
            _label_page(items=[{"id": 3, "title": "mute"}], page=1, total=2, total_pages=2),
            _label_page(items=[{"id": 4, "title": "other"}], page=2, total=3, total_pages=2),
        ],
        [(500, _label_page(items=[], total=0, total_pages=0))],
    ],
)
def test_task_labels_reject_malformed_wrong_task_duplicate_loop_and_count_drift(
    pages: list[dict[str, object] | tuple[int, dict[str, object]]],
) -> None:
    with pytest.raises(VikunjaError, match="vikunja_label_pagination_invalid"):
        _label_client(TaskLabelHttp(pages)).task_labels(20)


def test_project_owner_uses_exact_project_read_without_share_scope() -> None:
    http = IdentityHttp({"id": 3, "owner": {"id": 1}}, {"id": 2})
    client = VikunjaV2Client(
        "http://127.0.0.1:3456",
        "token",
        project_id=3,
        view_id=16,
        http=http,
    )

    assert client.project_owner_id(3) == 1
    assert http.calls == ["http://127.0.0.1:3456/api/v2/projects/3"]


@pytest.mark.parametrize(
    "project",
    [
        {"id": 3},
        {"id": 3, "owner": {"id": True}},
        {"id": 3, "owner": {"id": 0}},
    ],
)
def test_project_owner_rejects_missing_bool_or_invalid_identity(
    project: dict[str, object],
) -> None:
    client = VikunjaV2Client(
        "http://127.0.0.1:3456",
        "token",
        project_id=3,
        view_id=16,
        http=IdentityHttp(project, {"id": 2}),
    )

    with pytest.raises(VikunjaError, match="vikunja_identity_failed"):
        client.project_owner_id(3)


@pytest.mark.parametrize(
    "pages",
    [
        [{"items": [{"id": 1}, "bad"], "page": 1, "total_pages": 1, "total": 2}],
        [{"items": [{"id": 1}], "page": 2, "total_pages": 1, "total": 1}],
        [
            {"items": [{"id": 1}], "page": 1, "total_pages": 2, "total": 2},
            {"items": [{"id": 1}], "page": 2, "total_pages": 2, "total": 2},
        ],
        [
            {"items": [{"id": 1}], "page": 1, "total_pages": 2, "total": 2},
            {"items": [{"id": 2}], "page": 2, "total_pages": 2, "total": 3},
        ],
    ],
)
def test_project_tasks_reject_malformed_page_count_duplicate_and_overlap(
    pages: list[dict[str, object]],
) -> None:
    with pytest.raises(VikunjaError, match="vikunja_pagination_invalid"):
        _client(PageHttp(pages)).list_project_tasks(3)
