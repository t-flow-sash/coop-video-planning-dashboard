from __future__ import annotations

import hashlib
from dataclasses import replace
from email.errors import HeaderParseError
from typing import Any, cast

import pytest

from app.due_confirmation.adapters import (
    LiveReadSource,
    _validated_headers,
    _validated_sha256,
    _validated_vikunja_base_url,
    _validated_vikunja_bot_user_id,
)
from app.due_confirmation.core import CaseMapping

pytestmark = pytest.mark.no_db


def test_vikunja_base_url_accepts_exact_pinned_https_and_loopback_http() -> None:
    https_url = "https://vikunja.example.test:8443"
    loopback_url = "http://127.0.0.1:18443"
    assert (
        _validated_vikunja_base_url(https_url, hashlib.sha256(https_url.encode()).hexdigest())
        == https_url
    )
    assert (
        _validated_vikunja_base_url(loopback_url, hashlib.sha256(loopback_url.encode()).hexdigest())
        == loopback_url
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://vikunja.example.test:3456",
        "http://127.0.0.1:18443/api",
        "http://user@127.0.0.1:18443",
        "http://127.0.0.1:18443?token=value",
    ],
)
def test_vikunja_base_url_rejects_untrusted_http_and_url_components(url: str) -> None:
    with pytest.raises(ValueError, match="vikunja_configuration_invalid"):
        _validated_vikunja_base_url(url, hashlib.sha256(url.encode()).hexdigest())


def test_vikunja_base_url_rejects_missing_or_wrong_pin() -> None:
    url = "https://vikunja.example.test"
    for pin in ("", "0" * 64):
        with pytest.raises(ValueError, match="vikunja_configuration_invalid"):
            _validated_vikunja_base_url(url, pin)


@pytest.mark.parametrize("value", [None, "", "wrong", "true", "false", "0", "-1", "02"])
def test_vikunja_bot_user_id_requires_positive_integer_two(value: object) -> None:
    with pytest.raises(ValueError, match="vikunja_bot_identity_configuration_invalid"):
        _validated_vikunja_bot_user_id(value)


def test_vikunja_bot_user_id_accepts_pinned_bot_two() -> None:
    assert _validated_vikunja_bot_user_id("2") == 2


@pytest.mark.parametrize("value", [None, "", "0" * 63, "G" * 64, True])
def test_bot_username_fingerprint_is_required_and_strict(value: object) -> None:
    with pytest.raises(ValueError, match="vikunja_bot_identity_configuration_invalid"):
        _validated_sha256(value, "vikunja_bot_identity_configuration_invalid")


def test_bot_username_fingerprint_accepts_lowercase_sha256() -> None:
    digest = hashlib.sha256(b"due-bot").hexdigest()
    assert _validated_sha256(digest, "vikunja_bot_identity_configuration_invalid") == digest


@pytest.mark.parametrize(
    "profile",
    [
        {"id": 3, "username": "due-bot", "is_admin": False},
        {"id": 2, "username": "renamed-bot", "is_admin": False},
        {"id": 2, "username": "", "is_admin": False},
        {"id": 2, "username": "due-bot", "is_admin": True},
        {"id": True, "username": "due-bot", "is_admin": False},
        {"id": 2, "username": "due-bot", "is_admin": 0},
    ],
)
def test_bot_profile_id_username_and_non_admin_drift_fail_closed(
    profile: dict[str, object],
) -> None:
    instance = LiveReadSource.__new__(LiveReadSource)
    cast(Any, instance)._vikunja_bot_user_id = 2
    cast(Any, instance)._vikunja_bot_username_sha256 = hashlib.sha256(b"due-bot").hexdigest()
    cast(Any, instance)._get_json = lambda path: profile if path == "/user" else None

    with pytest.raises(ValueError, match="vikunja_bot_identity_invalid"):
        instance.assert_bot_identity([mapping()])


def test_separate_non_admin_bot_profile_is_accepted() -> None:
    instance = LiveReadSource.__new__(LiveReadSource)
    cast(Any, instance)._vikunja_bot_user_id = 2
    cast(Any, instance)._vikunja_bot_username_sha256 = hashlib.sha256(b"due-bot").hexdigest()
    cast(Any, instance)._get_json = lambda path: {
        "id": 2,
        "username": "due-bot",
        "is_admin": False,
    }

    instance.assert_bot_identity([mapping()])


def test_empty_bot_username_is_rejected_even_with_matching_fingerprint() -> None:
    instance = LiveReadSource.__new__(LiveReadSource)
    cast(Any, instance)._vikunja_bot_user_id = 2
    cast(Any, instance)._vikunja_bot_username_sha256 = hashlib.sha256(b"").hexdigest()
    cast(Any, instance)._get_json = lambda path: {
        "id": 2,
        "username": "",
        "is_admin": False,
    }

    with pytest.raises(ValueError, match="vikunja_bot_identity_invalid"):
        instance.assert_bot_identity([mapping()])


def test_bot_identity_must_not_collide_with_approval_identity() -> None:
    instance = LiveReadSource.__new__(LiveReadSource)
    cast(Any, instance)._vikunja_bot_user_id = 2
    cast(Any, instance)._vikunja_bot_username_sha256 = hashlib.sha256(b"due-bot").hexdigest()
    cast(Any, instance)._get_json = lambda path: {
        "id": 2,
        "username": "due-bot",
        "is_admin": False,
    }

    with pytest.raises(ValueError, match="vikunja_bot_approval_identity_collision"):
        instance.assert_bot_identity([replace(mapping(), authorized_vikunja_user_id=2)])


def test_shadow_read_source_has_no_write_capability() -> None:
    assert "append_comment" not in LiveReadSource.__dict__


def test_empty_vikunja_page_with_zero_total_pages_is_an_empty_collection() -> None:
    instance = LiveReadSource.__new__(LiveReadSource)
    cast(Any, instance)._get_json = lambda *_args, **_kwargs: {
        "items": [],
        "total": 0,
        "total_pages": 0,
    }
    assert instance._items("/tasks/74/comments") == []


def test_null_task_labels_are_provider_empty_but_missing_labels_fail_closed() -> None:
    assert LiveReadSource._task_has_label({"labels": None}, 3) is False
    with pytest.raises(ValueError, match="mute_label_state_unreadable"):
        LiveReadSource._task_has_label({}, 3)


def test_unpaginated_collection_requires_exact_total() -> None:
    instance = LiveReadSource.__new__(LiveReadSource)
    cast(Any, instance)._get_json = lambda *_args, **_kwargs: {
        "items": [{"id": 1}],
        "total": 1,
    }
    assert instance._unpaginated_items("/buckets/tasks") == [{"id": 1}]
    cast(Any, instance)._get_json = lambda *_args, **_kwargs: {
        "items": [{"id": 1}],
        "total": 2,
    }
    with pytest.raises(ValueError, match="vikunja_collection_invalid"):
        instance._unpaginated_items("/buckets/tasks")


def test_duplicate_participant_headers_are_rejected_before_parsing() -> None:
    entry = {
        "payload": {
            "headers": [
                {"name": "From", "value": "Foreign <foreign@example.test>"},
                {"name": "From", "value": "Partner <partner@example.test>"},
                {"name": "To", "value": "Other <other@example.test>"},
                {"name": "To", "value": "Creator <creator@example.test>"},
                {"name": "Message-ID", "value": "<message@example.test>"},
            ]
        }
    }

    with pytest.raises(ValueError, match="gmail_header_ambiguous"):
        _validated_headers(entry)


@pytest.mark.parametrize("header", ["Cc", "Bcc", "Reply-To"])
def test_additional_participant_headers_are_rejected(header: str) -> None:
    entry = {
        "payload": {
            "headers": [
                {"name": "From", "value": "Partner <partner@example.test>"},
                {"name": "To", "value": "Creator <creator@example.test>"},
                {"name": header, "value": "Foreign <foreign@example.test>"},
                {"name": "Message-ID", "value": "<message@example.test>"},
            ]
        }
    }

    with pytest.raises(ValueError, match="gmail_additional_participant"):
        _validated_headers(entry)


def test_reply_to_is_accepted_only_when_it_is_the_exact_from_mailbox() -> None:
    entry = {
        "payload": {
            "headers": [
                {"name": "From", "value": "Partner <partner@example.test>"},
                {"name": "To", "value": "Creator <creator@example.test>"},
                {"name": "Reply-To", "value": "Replies <PARTNER@example.test>"},
                {"name": "Message-ID", "value": "<message@example.test>"},
            ]
        }
    }

    assert _validated_headers(entry)["reply-to"] == "Replies <PARTNER@example.test>"


@pytest.mark.parametrize(
    ("from_value", "reply_to"),
    [
        ("Friends: partner@example.test;", "partner@example.test"),
        ("partner@example.test", "Friends: partner@example.test;"),
    ],
)
def test_group_syntax_is_rejected_even_when_from_and_reply_to_extract_the_same_mailbox(
    from_value: str,
    reply_to: str,
) -> None:
    entry = {
        "payload": {
            "headers": [
                {"name": "From", "value": from_value},
                {"name": "To", "value": "Creator <creator@example.test>"},
                {"name": "Reply-To", "value": reply_to},
                {"name": "Message-ID", "value": "<message@example.test>"},
            ]
        }
    }

    with pytest.raises(ValueError, match="gmail_additional_participant"):
        _validated_headers(entry)


def test_mailbox_parser_error_is_reported_as_additional_participant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def raise_parse_error(_values: list[str]) -> list[tuple[str, str]]:
        raise HeaderParseError("invalid mailbox")

    monkeypatch.setattr(
        "app.due_confirmation.adapters.getaddresses",
        raise_parse_error,
    )
    entry = {
        "payload": {
            "headers": [
                {"name": "From", "value": "Partner <partner@example.test>"},
                {"name": "To", "value": "Creator <creator@example.test>"},
                {"name": "Reply-To", "value": "partner@example.test"},
                {"name": "Message-ID", "value": "<message@example.test>"},
            ]
        }
    }

    with pytest.raises(ValueError, match="gmail_additional_participant"):
        _validated_headers(entry)


@pytest.mark.parametrize(
    "reply_to",
    [
        "Partner <partner@example.test>, Foreign <foreign@example.test>",
        "malformed",
        "foo..bar@example.test",
    ],
)
def test_ambiguous_or_malformed_same_sender_reply_to_is_rejected(reply_to: str) -> None:
    entry = {
        "payload": {
            "headers": [
                {"name": "From", "value": "Partner <partner@example.test>"},
                {"name": "To", "value": "Creator <creator@example.test>"},
                {"name": "Reply-To", "value": reply_to},
                {"name": "Message-ID", "value": "<message@example.test>"},
            ]
        }
    }

    with pytest.raises(ValueError, match="gmail_additional_participant"):
        _validated_headers(entry)


def test_matching_but_rfc_invalid_reply_to_is_rejected() -> None:
    entry = {
        "payload": {
            "headers": [
                {"name": "From", "value": "foo..bar@example.test"},
                {"name": "To", "value": "Creator <creator@example.test>"},
                {"name": "Reply-To", "value": "foo..bar@example.test"},
                {"name": "Message-ID", "value": "<message@example.test>"},
            ]
        }
    }

    with pytest.raises(ValueError, match="gmail_additional_participant"):
        _validated_headers(entry)


def mapping(*, master: int | None = None) -> CaseMapping:
    return CaseMapping(
        case_id="case",
        mapping_version="v2",
        coop_task_id=101,
        ha_video_task_id=202,
        kind="dedicated",
        source_task_id=202,
        gmail_thread_id="thread",
        account="creator@example.test",
        recipient="partner@example.test",
        language="de",
        template_version="v1",
        signature="Sascha",
        due_date_semantics="partner_publication_date",
        provenance="sascha-approved:test",
        authorized_vikunja_user_id=1,
        coop_project_id=10,
        coop_view_id=20,
        master_project_id=10 if master else None,
        master_view_id=20 if master else None,
        topology="package_deliverable" if master else "single",
        master_task_id=master,
    )


def source(tasks: dict[int, dict[str, Any]], labels: list[dict[str, Any]]) -> LiveReadSource:
    instance = LiveReadSource.__new__(LiveReadSource)
    cast(Any, instance)._vikunja_bot_user_id = 2
    cast(Any, instance)._task_raw = lambda task_id: tasks[task_id]
    cast(Any, instance)._approval_snapshot = lambda *_: (7, 1, "approval-fingerprint")
    cast(Any, instance)._activity_snapshot = lambda *_: (True, "active-fingerprint", "")
    cast(Any, instance)._items = lambda path: labels if path == "/labels" else []
    return instance


def task(
    task_id: int,
    *,
    parents: list[int] | None = None,
    children: list[int] | None = None,
    labels: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    parents = parents or []
    children = children or []
    labels = labels or []
    return {
        "id": task_id,
        "due_date": "2026-03-10T00:00:00+01:00" if task_id == 202 else None,
        "updated": "r1",
        "done": False,
        "project_id": 10,
        "labels": labels,
        "related_tasks": {
            "parenttask": [{"id": value} for value in parents],
            "subtask": [{"id": value} for value in children],
        },
    }


def test_package_topology_and_inherited_master_mute_are_verified() -> None:
    mute = {"id": 3, "title": "MuTe"}
    tasks = {
        202: task(202, children=[101]),
        101: task(101, parents=[202, 300]),
        300: task(300, children=[101], labels=[mute]),
    }

    evidence = source(tasks, [mute]).case(mapping(master=300))

    assert evidence.topology_valid
    assert evidence.muted


def test_deliverable_mute_does_not_depend_on_sibling() -> None:
    mute = {"id": 3, "title": "mute"}
    tasks = {
        202: task(202, children=[101]),
        101: task(101, parents=[202, 300], labels=[mute]),
        300: task(300, children=[101, 102]),
    }

    evidence = source(tasks, [mute]).case(mapping(master=300))

    assert evidence.topology_valid
    assert evidence.muted


def test_master_direct_ha_relation_is_review() -> None:
    mute = {"id": 3, "title": "mute"}
    tasks = {
        202: task(202, children=[101, 300]),
        101: task(101, parents=[202, 300]),
        300: task(300, children=[101, 202]),
    }

    evidence = source(tasks, [mute]).case(mapping(master=300))

    assert not evidence.topology_valid
    assert evidence.review_reason == "topology_master_deliverable_ha_drift"


def test_single_mapping_rejects_unmapped_master_parent() -> None:
    mute = {"id": 3, "title": "mute"}
    tasks = {
        202: task(202, children=[101]),
        101: task(101, parents=[202, 300]),
    }

    evidence = source(tasks, [mute]).case(mapping())

    assert not evidence.topology_valid
    assert evidence.review_reason == "topology_ha_deliverable_drift"


def test_package_rejects_master_ha_relation_in_nonhierarchical_bucket() -> None:
    mute = {"id": 3, "title": "mute"}
    tasks = {
        202: task(202, children=[101]),
        101: task(101, parents=[202, 300]),
        300: task(300, children=[101]),
    }
    tasks[202]["related_tasks"]["related"] = [{"id": 300}]
    tasks[300]["related_tasks"]["related"] = [{"id": 202}]

    evidence = source(tasks, [mute]).case(mapping(master=300))

    assert not evidence.topology_valid
    assert evidence.review_reason == "topology_master_deliverable_ha_drift"


@pytest.mark.parametrize("labels", [[], [{"id": 3, "title": "mute"}, {"id": 4, "title": "MUTE"}]])
def test_missing_or_duplicate_global_mute_definition_is_review(
    labels: list[dict[str, Any]],
) -> None:
    tasks = {202: task(202, children=[101]), 101: task(101, parents=[202])}

    evidence = source(tasks, labels).case(mapping())

    assert not evidence.topology_valid
    assert evidence.review_reason == "mute_label_definition_ambiguous"


def test_ambiguous_task_label_identity_is_review() -> None:
    canonical = {"id": 3, "title": "mute"}
    tasks = {
        202: task(202, children=[101]),
        101: task(101, parents=[202], labels=[{"id": 4, "title": "MUTE"}]),
    }

    evidence = source(tasks, [canonical]).case(mapping())

    assert not evidence.topology_valid
    assert evidence.review_reason == "mute_label_state_ambiguous"


def test_approval_uses_exact_numeric_user_id_and_ignores_username() -> None:
    instance = LiveReadSource.__new__(LiveReadSource)
    cast(Any, instance)._vikunja_bot_user_id = 2
    marker = "[COOP-DUE-APPROVAL v1] task=202 due=2026-03-10 revision=r1"

    def comments(author: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"id": 7, "comment": marker, "author": author}]

    cast(Any, instance)._items = lambda _path: comments({"id": 999, "username": "sascha"})
    assert instance._approval_snapshot(mapping(), 101, 202, "2026-03-10", "r1") is None
    cast(Any, instance)._items = lambda _path: comments({"id": 1, "username": "renamed"})
    snapshot = instance._approval_snapshot(mapping(), 101, 202, "2026-03-10", "r1")
    assert snapshot is not None
    assert snapshot[:2] == (7, 1)


@pytest.mark.parametrize("author", [{}, {"id": "1"}, {"id": True}, {"id": 0}, {"id": -1}])
def test_missing_or_nonnumeric_approval_actor_id_blocks(author: dict[str, Any]) -> None:
    instance = LiveReadSource.__new__(LiveReadSource)
    cast(Any, instance)._vikunja_bot_user_id = 2
    marker = "[COOP-DUE-APPROVAL v1] task=202 due=2026-03-10 revision=r1"
    cast(Any, instance)._items = lambda _path: [{"id": 7, "comment": marker, "author": author}]
    assert instance._approval_snapshot(mapping(), 101, 202, "2026-03-10", "r1") is None


def test_ambiguous_or_imported_approval_provenance_blocks() -> None:
    instance = LiveReadSource.__new__(LiveReadSource)
    cast(Any, instance)._vikunja_bot_user_id = 2
    marker = "[COOP-DUE-APPROVAL v1] task=202 due=2026-03-10 revision=r1"
    variants = [
        [
            {"id": 7, "comment": marker, "author": {"id": 1}},
            {"id": 8, "comment": marker, "author": {"id": 1}},
        ],
        [{"id": 7, "comment": marker, "author": {"id": 1}, "user_id": 1}],
        [{"id": 7, "comment": marker, "author": {"id": 77, "username": "bot"}}],
    ]
    for payload in variants:
        cast(Any, instance)._items = lambda _path, payload=payload: payload
        assert instance._approval_snapshot(mapping(), 101, 202, "2026-03-10", "r1") is None


def test_bot_comment_is_never_an_approval_even_if_mapping_collides() -> None:
    instance = LiveReadSource.__new__(LiveReadSource)
    cast(Any, instance)._vikunja_bot_user_id = 2
    marker = "[COOP-DUE-APPROVAL v1] task=202 due=2026-03-10 revision=r1"
    cast(Any, instance)._items = lambda _path: [
        {"id": 7, "comment": marker, "author": {"id": 2, "username": "due-bot"}}
    ]

    assert (
        instance._approval_snapshot(
            replace(mapping(), authorized_vikunja_user_id=2),
            101,
            202,
            "2026-03-10",
            "r1",
        )
        is None
    )


def test_activity_snapshot_blocks_done_terminal_and_unknown_bucket() -> None:
    instance = LiveReadSource.__new__(LiveReadSource)
    buckets = [
        {
            "id": 1,
            "title": "Entwurf / Freigabe erforderlich",
            "count": 0,
            "tasks": [],
        },
        {
            "id": 7,
            "title": "Abgeschlossen / abgesagt / archiviert",
            "count": 0,
            "tasks": [],
        },
    ]
    task_in_view = {"id": 101, "project_id": 10, "done": False}
    buckets[0]["tasks"] = [task_in_view]
    buckets[0]["count"] = 1

    def items(path: str) -> list[dict[str, Any]]:
        if path.endswith("/buckets/tasks"):
            return buckets
        if path.endswith("/views"):
            return [{"id": 20, "project_id": 10, "view_kind": "kanban"}]
        raise AssertionError(path)

    cast(Any, instance)._items = items
    cast(Any, instance)._unpaginated_items = items
    cast(Any, instance)._get_json = lambda path, **_: {"id": 10, "is_archived": False}
    assert instance._activity_snapshot(task(101), 10, 20)[0] is True
    buckets[1]["tasks"] = None
    assert instance._activity_snapshot(task(101), 10, 20)[0] is True
    task_in_view["done"] = True
    assert instance._activity_snapshot(task(101), 10, 20)[0] is False
    task_in_view["done"] = False
    buckets[0]["tasks"] = []
    buckets[0]["count"] = 0
    buckets[1]["tasks"] = [task_in_view]
    buckets[1]["count"] = 1
    assert instance._activity_snapshot(task(101), 10, 20)[0] is False
    buckets[1]["title"] = "unknown"
    active, _fingerprint, reason = instance._activity_snapshot(task(101), 10, 20)
    assert active is False
    assert reason == "task_activity_unknown"


def test_activity_snapshot_blocks_exact_view_done_or_archive_drift() -> None:
    instance = LiveReadSource.__new__(LiveReadSource)
    buckets = [{"id": 1, "title": "Eingang / Bewertung", "count": 0, "tasks": []}]
    task_in_view: dict[str, Any] = {
        "id": 101,
        "project_id": 10,
        "done": False,
    }
    buckets[0]["tasks"] = [task_in_view]
    buckets[0]["count"] = 1

    def items(path: str) -> list[dict[str, Any]]:
        if path.endswith("/buckets/tasks"):
            return buckets
        if path.endswith("/views"):
            return [{"id": 20, "project_id": 10, "view_kind": "kanban"}]
        raise AssertionError(path)

    cast(Any, instance)._items = items
    cast(Any, instance)._unpaginated_items = items
    cast(Any, instance)._get_json = lambda path, **_: {"id": 10, "is_archived": False}
    exact = task(101)
    exact["done"] = True
    assert instance._activity_snapshot(exact, 10, 20)[2] == "task_activity_unknown"
    exact["done"] = False
    task_in_view["is_archived"] = True
    assert instance._activity_snapshot(exact, 10, 20)[2] == "task_activity_unknown"
    exact["is_archived"] = True
    active, _fingerprint, reason = instance._activity_snapshot(exact, 10, 20)
    assert not active
    assert reason == "task_terminal"


def test_ha_done_is_not_a_coop_terminal_gate() -> None:
    mute = {"id": 3, "title": "mute"}
    tasks = {202: task(202, children=[101]), 101: task(101, parents=[202])}
    tasks[202]["done"] = True
    evidence = source(tasks, [mute]).case(mapping())
    assert evidence.activity_active


def test_single_done_and_package_master_done_are_role_specific() -> None:
    mute = {"id": 3, "title": "mute"}
    single_tasks = {202: task(202, children=[101]), 101: task(101, parents=[202])}
    single = source(single_tasks, [mute])
    cast(Any, single)._activity_snapshot = lambda current, *_: (
        current["id"] != 101,
        f"activity-{current['id']}",
        "task_terminal" if current["id"] == 101 else "",
    )
    single_evidence = single.case(mapping())
    assert not single_evidence.activity_active
    assert single_evidence.review_reason == "coop_task_terminal"

    package_tasks = {
        202: task(202, children=[101]),
        101: task(101, parents=[202, 300]),
        300: task(300, children=[101]),
    }
    package = source(package_tasks, [mute])
    cast(Any, package)._activity_snapshot = lambda current, *_: (
        current["id"] != 300,
        f"activity-{current['id']}",
        "task_terminal" if current["id"] == 300 else "",
    )
    package_evidence = package.case(mapping(master=300))
    assert not package_evidence.activity_active
    assert package_evidence.review_reason == "master_task_terminal"
