from __future__ import annotations

from typing import Any, cast

import pytest

from app.due_confirmation.adapters import LiveReadSource, _validated_headers
from app.due_confirmation.core import CaseMapping

pytestmark = pytest.mark.no_db


def test_shadow_read_source_has_no_write_capability() -> None:
    assert "append_comment" not in LiveReadSource.__dict__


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
        topology="package_deliverable" if master else "single",
        master_task_id=master,
    )


def source(tasks: dict[int, dict[str, Any]], labels: list[dict[str, Any]]) -> LiveReadSource:
    instance = LiveReadSource.__new__(LiveReadSource)
    cast(Any, instance)._task_raw = lambda task_id: tasks[task_id]
    cast(Any, instance)._approval_proven = lambda *_: True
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
