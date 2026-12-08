from __future__ import annotations

import hashlib
import json
from typing import Any

import httpx
import pytest

from app.gmail_vikunja_sync.runtime import (
    RuntimeConfig,
    VikunjaIntakeClient,
    classify_cli_preflight,
)

pytestmark = pytest.mark.no_db


BASE_URL = "https://vikunja.internal:3456"
BASE_SHA = hashlib.sha256(BASE_URL.encode()).hexdigest()
BOT_SHA = hashlib.sha256(b"coop-bot").hexdigest()


def _config(**overrides: object) -> RuntimeConfig:
    values: dict[str, object] = {
        "mode": "shadow",
        "armed": False,
        "base_url": BASE_URL,
        "base_url_sha256": BASE_SHA,
        "token": "test-only-token",
        "bot_user_id": 2,
        "bot_username_sha256": BOT_SHA,
        "project_id": 3,
        "view_id": 16,
        "default_bucket_id": 17,
        "review_label_id": 9,
        "instance_key": "production",
        "source_id": "11111111-1111-1111-1111-111111111111",
        "source_revision": "1" * 40,
        "approved_source_revision": "1" * 40,
    }
    values.update(overrides)
    return RuntimeConfig(**values)  # type: ignore[arg-type]


def test_preflight_rejects_live_unarmed_before_database_or_provider() -> None:
    assert classify_cli_preflight(_config(mode="live", armed=False)) == "NOT_ARMED"
    assert classify_cli_preflight(_config(mode="shadow", armed=False)) == "OK"
    assert classify_cli_preflight(_config(mode="baseline", armed=False)) == "OK"


def test_runtime_requires_exact_approved_source_revision() -> None:
    with pytest.raises(ValueError, match="source_revision_invalid"):
        _config(approved_source_revision="2" * 40).validate()


def test_runtime_requires_one_exact_ingestion_source() -> None:
    with pytest.raises(ValueError, match="source_id_invalid"):
        _config(source_id="latest").validate()


def test_runtime_accepts_only_pinned_host_loopback_http() -> None:
    loopback = "http://127.0.0.1:3456"
    accepted = _config(
        base_url=loopback,
        base_url_sha256=hashlib.sha256(loopback.encode()).hexdigest(),
    )
    assert accepted.validate().base_url == loopback
    for rejected in (
        "http://127.0.0.2:3456",
        "http://localhost:3456",
        "http://[::1]:3456",
        "http://127.0.0.1",
        "https://192.0.2.11",
    ):
        with pytest.raises(ValueError, match="configuration_invalid"):
            _config(
                base_url=rejected,
                base_url_sha256=hashlib.sha256(rejected.encode()).hexdigest(),
            ).validate()


def test_config_rejects_unpinned_url_human_actor_and_unknown_mode() -> None:
    with pytest.raises(ValueError, match="configuration_invalid"):
        _config(base_url_sha256="0" * 64).validate()
    with pytest.raises(ValueError, match="bot_identity_invalid"):
        _config(bot_user_id=1).validate()
    with pytest.raises(ValueError, match="configuration_invalid"):
        _config(mode="reply-only").validate()


def test_client_attests_non_admin_bot_and_exact_control_plane() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/v2/user":
            return httpx.Response(200, json={"id": 2, "username": "coop-bot", "is_admin": False})
        if request.url.path == "/api/v2/projects/3/views":
            return httpx.Response(
                200,
                json={
                    "items": [{"id": 16, "project_id": 3, "view_kind": "kanban"}],
                    "total": 1,
                    "total_pages": 1,
                },
            )
        if request.url.path == "/api/v2/projects/3/views/16/buckets/tasks":
            titles = [
                "Eingang / Bewertung",
                "Entscheidung / Antwort erforderlich",
                "Entwurf / Freigabe erforderlich",
                "Freigegeben / Versand ausstehend",
                "Gesendet / wartet auf Partner",
                "Geplant / in Umsetzung",
                "Abgeschlossen / abgesagt / archiviert",
            ]
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": bucket_id, "title": title, "count": 0, "tasks": []}
                        for bucket_id, title in zip(
                            (17, 12, 13, 18, 14, 15, 16), titles, strict=True
                        )
                    ],
                    "total": 7,
                },
            )
        raise AssertionError(request.url)

    client = VikunjaIntakeClient(_config(), httpx.Client(transport=httpx.MockTransport(handler)))
    client.attest()

    assert {request.method for request in requests} == {"GET"}
    assert all(request.headers["Authorization"] == "Bearer test-only-token" for request in requests)


def test_redirect_is_not_swallowed_as_transport_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "https://evil.example/api/v2/user"})

    client = VikunjaIntakeClient(_config(), httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(ValueError, match="vikunja_redirect_rejected") as raised:
        client.attest()
    assert not isinstance(raised.value.__cause__, httpx.HTTPError)


def test_transport_failure_stays_vikunja_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    client = VikunjaIntakeClient(_config(), httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(ValueError, match="vikunja_unavailable"):
        client.attest()


def test_create_task_reads_back_exact_case_marker() -> None:
    calls: list[tuple[str, str, dict[str, Any] | None]] = []
    created = {
        "id": 55,
        "project_id": 3,
        "title": "Reviewed cooperation",
        "description": "case_id: coop:gmail:track.safe-1",
        "labels": [],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        calls.append((request.method, request.url.path, body))
        if request.method == "GET" and request.url.path == "/api/v2/projects/3/tasks":
            return httpx.Response(200, json={"items": [], "total": 0, "total_pages": 1})
        if request.method == "POST":
            return httpx.Response(201, json=created)
        if request.method == "GET" and request.url.path == "/api/v2/tasks/55":
            return httpx.Response(200, json=created)
        raise AssertionError(request.url)

    client = VikunjaIntakeClient(_config(), httpx.Client(transport=httpx.MockTransport(handler)))
    task_id = client.create_task(
        stable_key="case:track.safe-1:create",
        title="Reviewed cooperation",
        description="case_id: coop:gmail:track.safe-1",
    )

    assert task_id == 55
    assert calls == [
        ("GET", "/api/v2/projects/3/tasks", None),
        (
            "POST",
            "/api/v2/projects/3/tasks",
            {
                "title": "Reviewed cooperation",
                "description": "case_id: coop:gmail:track.safe-1",
            },
        ),
        ("GET", "/api/v2/tasks/55", None),
    ]


def test_create_task_rejects_partial_description_readback() -> None:
    created = {
        "id": 55,
        "project_id": 3,
        "title": "Reviewed cooperation",
        "description": "case_id: coop:gmail:track.safe-1\nrecord_key: coop.safe-1",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/api/v2/projects/3/tasks":
            return httpx.Response(200, json={"items": [], "total": 0, "total_pages": 1})
        if request.method == "POST":
            return httpx.Response(201, json=created)
        if request.url.path == "/api/v2/tasks/55":
            return httpx.Response(
                200,
                json={**created, "description": "case_id: coop:gmail:track.safe-1"},
            )
        raise AssertionError(request.url)

    client = VikunjaIntakeClient(_config(), httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(ValueError, match="vikunja_task_readback_failed"):
        client.create_task(
            stable_key="case:track.safe-1:create",
            title="Reviewed cooperation",
            description=str(created["description"]),
        )


def test_create_persists_remote_id_before_failed_readback() -> None:
    persisted: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/api/v2/projects/3/tasks":
            return httpx.Response(200, json={"items": [], "total": 0, "total_pages": 1})
        if request.method == "POST":
            return httpx.Response(
                201,
                json={
                    "id": 55,
                    "project_id": 3,
                    "title": "Reviewed cooperation",
                    "description": "case_id: coop:gmail:track.safe-1",
                },
            )
        if request.url.path == "/api/v2/tasks/55":
            return httpx.Response(503)
        raise AssertionError(request.url)

    client = VikunjaIntakeClient(_config(), httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(ValueError):
        client.create_task(
            stable_key="case:track.safe-1:create",
            title="Reviewed cooperation",
            description="case_id: coop:gmail:track.safe-1",
            persist_remote_id=persisted.append,
        )
    assert persisted == [55]


def test_ambiguous_create_response_reconciles_before_retry() -> None:
    task = {
        "id": 55,
        "project_id": 3,
        "title": "Reviewed cooperation",
        "description": "case_id: coop:gmail:track.safe-1",
    }
    post_count = 0
    list_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal list_count, post_count
        if request.method == "POST":
            post_count += 1
            return httpx.Response(503)
        if request.url.path == "/api/v2/projects/3/tasks":
            list_count += 1
            if list_count == 1:
                return httpx.Response(200, json={"items": [], "total": 0, "total_pages": 1})
            return httpx.Response(200, json={"items": [task], "total": 1, "total_pages": 1})
        if request.url.path == "/api/v2/tasks/55":
            return httpx.Response(200, json=task)
        raise AssertionError(request.url)

    client = VikunjaIntakeClient(_config(), httpx.Client(transport=httpx.MockTransport(handler)))
    assert (
        client.create_task(
            stable_key="case:track.safe-1:create",
            title="Reviewed cooperation",
            description="case_id: coop:gmail:track.safe-1",
        )
        == 55
    )
    assert post_count == 1


def test_ambiguous_create_response_rejects_marker_payload_conflict() -> None:
    conflicting = {
        "id": 55,
        "project_id": 3,
        "title": "Conflicting title",
        "description": "case_id: coop:gmail:track.safe-1",
    }
    list_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal list_count
        if request.method == "POST":
            return httpx.Response(503)
        if request.url.path == "/api/v2/projects/3/tasks":
            list_count += 1
            items = [] if list_count == 1 else [conflicting]
            return httpx.Response(200, json={"items": items, "total": len(items), "total_pages": 1})
        raise AssertionError(request.url)

    client = VikunjaIntakeClient(_config(), httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(ValueError, match="vikunja_task_write_uncertain"):
        client.create_task(
            stable_key="case:track.safe-1:create",
            title="Reviewed cooperation",
            description="case_id: coop:gmail:track.safe-1",
        )


def test_case_and_event_markers_match_exact_lines_only() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/projects/3/tasks"):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": 9, "title": "child", "description": "master_case_id: coop:gmail:t1"}
                    ],
                    "page": 1,
                    "total": 1,
                    "total_pages": 1,
                },
            )
        if request.url.path.endswith("/tasks/4/comments"):
            return httpx.Response(
                200,
                json={
                    "items": [{"id": 8, "comment": "Event-Key: gmail:source:message-long"}],
                    "page": 1,
                    "total": 1,
                    "total_pages": 1,
                },
            )
        if request.method == "POST":
            raise httpx.ConnectError("unknown outcome", request=request)
        raise AssertionError(str(request.url))

    client = VikunjaIntakeClient(_config(), httpx.Client(transport=httpx.MockTransport(handler)))

    with pytest.raises(ValueError, match="vikunja_task_write_uncertain"):
        client.create_task(stable_key="k", title="x", description="case_id: coop:gmail:t1")
    with pytest.raises(ValueError, match="vikunja_comment_write_uncertain"):
        client.append_in_comment(
            4,
            "[IN]\nEvent-Key: gmail:source:message",
            "gmail:source:message",
        )


def test_relation_write_reads_back_both_directions() -> None:
    calls: list[tuple[str, str]] = []
    parent_reads = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal parent_reads
        calls.append((request.method, request.url.path))
        if request.method == "PUT":
            return httpx.Response(200, json={"created": True})
        task_id = int(request.url.path.rsplit("/", 1)[1])
        if task_id == 10:
            parent_reads += 1
            related = {} if parent_reads == 1 else {"subtask": [{"id": 12}]}
        else:
            related = {"parenttask": [{"id": 10}]}
        return httpx.Response(200, json={"id": task_id, "related_tasks": related})

    client = VikunjaIntakeClient(_config(), httpx.Client(transport=httpx.MockTransport(handler)))

    client.link_subtask(10, 12)

    assert calls == [
        ("GET", "/api/v2/tasks/10"),
        ("PUT", "/api/v2/tasks/10/relations"),
        ("GET", "/api/v2/tasks/10"),
        ("GET", "/api/v2/tasks/12"),
    ]


def test_uncertain_create_can_only_reconcile_an_exact_remote_payload() -> None:
    description = "case_id: coop:gmail:t1\nrecord_key: r1"

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        if request.url.path == "/api/v2/tasks/9":
            return httpx.Response(
                200,
                json={
                    "id": 9,
                    "project_id": 3,
                    "title": "Exact",
                    "description": description,
                },
            )
        return httpx.Response(
            200,
            json={
                "items": [{"id": 9, "title": "Exact", "description": description}],
                "page": 1,
                "total": 1,
                "total_pages": 1,
            },
        )

    client = VikunjaIntakeClient(_config(), httpx.Client(transport=httpx.MockTransport(handler)))

    persisted: list[int] = []
    assert (
        client.reconcile_created_task(
            title="Exact",
            description=description,
            persist_remote_id=persisted.append,
        )
        == 9
    )
    assert persisted == [9]
    with pytest.raises(ValueError, match="vikunja_task_write_uncertain"):
        client.reconcile_created_task(title="Different", description=description)


def test_append_in_comment_deduplicates_all_pages_and_reads_back() -> None:
    posts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        if request.method == "GET":
            page = request.url.params.get("page")
            if page == "1":
                return httpx.Response(
                    200,
                    json={"items": [{"id": 1, "comment": "old"}], "total": 2, "total_pages": 2},
                )
            return httpx.Response(
                200,
                json={
                    "items": [{"id": 2, "comment": "[IN]\nEvent-Key: gmail:source:message"}],
                    "total": 2,
                    "total_pages": 2,
                },
            )
        if request.method == "POST":
            posts += 1
        raise AssertionError(request.url)

    client = VikunjaIntakeClient(_config(), httpx.Client(transport=httpx.MockTransport(handler)))
    comment_id = client.append_in_comment(
        55,
        "[IN]\nEvent-Key: gmail:source:message",
        "gmail:source:message",
    )

    assert comment_id == 2
    assert posts == 0


def test_append_in_comment_rejects_same_key_with_different_payload() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": 2,
                        "comment": "manipulated\nEvent-Key: gmail:source:message",
                    }
                ],
                "total": 1,
                "total_pages": 1,
            },
        )

    client = VikunjaIntakeClient(_config(), httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(ValueError, match="event_readback_failed"):
        client.append_in_comment(
            55,
            "[IN]\nEvent-Key: gmail:source:message",
            "gmail:source:message",
        )


def test_client_exposes_no_outbound_gmail_calendar_or_discord_method() -> None:
    names = {name.casefold() for name in dir(VikunjaIntakeClient)}
    for forbidden in ("send", "gmail", "calendar", "discord", "draft"):
        assert all(forbidden not in name for name in names)
