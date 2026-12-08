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
    }
    values.update(overrides)
    return RuntimeConfig(**values)  # type: ignore[arg-type]


def test_preflight_rejects_live_unarmed_before_database_or_provider() -> None:
    assert classify_cli_preflight(_config(mode="live", armed=False)) == "NOT_ARMED"
    assert classify_cli_preflight(_config(mode="shadow", armed=False)) == "OK"
    assert classify_cli_preflight(_config(mode="baseline", armed=False)) == "OK"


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


def test_ambiguous_create_response_reconciles_before_retry() -> None:
    task = {
        "id": 55,
        "project_id": 3,
        "title": "Reviewed cooperation",
        "description": "case_id: coop:gmail:track.safe-1",
    }
    post_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_count
        if request.method == "POST":
            post_count += 1
            return httpx.Response(503)
        if request.url.path == "/api/v2/projects/3/tasks":
            return httpx.Response(200, json={"items": [task], "total": 1, "total_pages": 1})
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
                    "items": [{"id": 2, "comment": "Event-Key: gmail:source:message"}],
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


def test_client_exposes_no_outbound_gmail_calendar_or_discord_method() -> None:
    names = {name.casefold() for name in dir(VikunjaIntakeClient)}
    for forbidden in ("send", "gmail", "calendar", "discord", "draft"):
        assert all(forbidden not in name for name in names)
