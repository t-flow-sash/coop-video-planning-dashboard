from __future__ import annotations

import copy
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = ROOT / "scripts" / "coop_due_date_calendar.py"
SPEC = importlib.util.spec_from_file_location("coop_due_date_calendar", MODULE_PATH)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


class FakeCalendar:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.insert_calls = 0
        self.update_calls = 0
        self.get_calls = 0
        self.mutate_readback: Any = None
        self.fail_insert = False

    def verify_primary(
        self, expected_fingerprint: str, expected_timezone: str
    ) -> dict[str, str]:
        return {
            "calendar_id": "primary",
            "timezone": expected_timezone,
            "fingerprint": expected_fingerprint,
        }

    def find(self, dedupe_key: str) -> list[dict[str, Any]]:
        return [
            copy.deepcopy(event)
            for event in self.events
            if event["extendedProperties"]["private"]["coopDueKey"] == dedupe_key
        ]

    def insert(self, body: dict[str, Any]) -> dict[str, Any]:
        self.insert_calls += 1
        if self.fail_insert:
            raise MODULE.ExternalWriteError("calendar_insert_uncertain")
        event = copy.deepcopy(body)
        event.update({"id": "event-1", "htmlLink": "https://calendar.invalid/event-1"})
        self.events.append(event)
        return copy.deepcopy(event)

    def update(self, event_id: str, body: dict[str, Any]) -> dict[str, Any]:
        self.update_calls += 1
        event = copy.deepcopy(body)
        event.update(
            {"id": event_id, "htmlLink": f"https://calendar.invalid/{event_id}"}
        )
        self.events = [
            event if item["id"] == event_id else item for item in self.events
        ]
        return copy.deepcopy(event)

    def get(self, event_id: str) -> dict[str, Any]:
        self.get_calls += 1
        event = next(
            copy.deepcopy(item) for item in self.events if item["id"] == event_id
        )
        if self.mutate_readback:
            self.mutate_readback(event)
        return event


class FakeVikunja:
    def __init__(self) -> None:
        self.task = {"id": 42, "due_date": None}
        self.update_calls = 0
        self.fail_update = False

    def get_task(self, task_id: int) -> dict[str, Any]:
        assert task_id == self.task["id"]
        return copy.deepcopy(self.task)

    def update_due(self, task_id: int, due_date: str) -> dict[str, Any]:
        self.update_calls += 1
        if self.fail_update:
            raise MODULE.ExternalWriteError("vikunja_update_failed")
        self.task["due_date"] = due_date
        return copy.deepcopy(self.task)


def request(start: str, *, end: str | None = None) -> dict[str, Any]:
    value: dict[str, Any] = {
        "case_id": "coop-case-123",
        "vikunja_task_id": 42,
        "authorization": {
            "actor": "sascha",
            "evidence_id": "user-message-987",
            "statement": f"Bitte auf {start} setzen",
        },
        "summary": "Coop-Abgabe Example Brand",
        "description": "Interne Notiz mit vertraulichem Inhalt",
        "start": start,
        "attendees": [],
    }
    if end is not None:
        value["end"] = end
    return value


def handler(calendar: FakeCalendar | None = None, vikunja: FakeVikunja | None = None):
    return MODULE.CoopDueDateHandler(
        calendar=calendar or FakeCalendar(),
        vikunja=vikunja or FakeVikunja(),
        calendar_account_fingerprint="a" * 64,
    )


def test_date_only_is_true_all_day_and_vikunja_uses_berlin_end_of_day() -> None:
    plan = MODULE.build_plan(request("2026-10-25"))

    assert plan.calendar_body["start"] == {"date": "2026-10-25"}
    assert plan.calendar_body["end"] == {"date": "2026-10-26"}
    assert plan.vikunja_due_date == "2026-10-25T22:59:59Z"


def test_berlin_dst_offset_is_explicit() -> None:
    before = MODULE.build_plan(request("2026-03-28T10:00:00"))
    after = MODULE.build_plan(request("2026-03-29T10:00:00"))

    assert before.calendar_body["start"]["dateTime"].endswith("+01:00")
    assert after.calendar_body["start"]["dateTime"].endswith("+02:00")
    assert before.calendar_body["start"]["timeZone"] == "Europe/Berlin"
    assert after.calendar_body["start"]["timeZone"] == "Europe/Berlin"


def test_datetime_without_end_creates_thirty_minute_marker() -> None:
    plan = MODULE.build_plan(request("2026-11-02T14:15:00"))

    assert plan.calendar_body["start"]["dateTime"] == "2026-11-02T14:15:00+01:00"
    assert plan.calendar_body["end"]["dateTime"] == "2026-11-02T14:45:00+01:00"
    assert plan.vikunja_due_date == "2026-11-02T13:15:00Z"


def test_explicit_end_is_respected() -> None:
    plan = MODULE.build_plan(request("2026-11-02T14:15:00", end="2026-11-02T16:00:00"))
    assert plan.calendar_body["end"]["dateTime"] == "2026-11-02T16:00:00+01:00"


def test_stable_case_task_dedupe_key_is_private() -> None:
    first = MODULE.build_plan(request("2026-11-02T14:15:00"))
    changed_date = MODULE.build_plan(request("2026-12-01T10:00:00"))
    private = first.calendar_body["extendedProperties"]["private"]

    assert first.dedupe_key == changed_date.dedupe_key
    assert private == {
        "coopDueKey": first.dedupe_key,
        "coopCaseId": "coop-case-123",
        "vikunjaTaskId": "42",
        "contractVersion": "1",
    }


def test_existing_event_is_updated_instead_of_inserted() -> None:
    calendar = FakeCalendar()
    vikunja = FakeVikunja()
    first = handler(calendar, vikunja).run(request("2026-11-02T14:15:00"))
    second = handler(calendar, vikunja).run(request("2026-12-01T10:00:00"))

    assert first.status == "SUCCESS"
    assert second.status == "SUCCESS"
    assert calendar.insert_calls == 1
    assert calendar.update_calls == 1
    assert len(calendar.events) == 1


def test_events_get_mismatch_returns_review_and_skips_vikunja_write() -> None:
    calendar = FakeCalendar()
    calendar.mutate_readback = lambda event: event["start"].update(
        {"dateTime": "2026-11-02T15:15:00+01:00"}
    )
    vikunja = FakeVikunja()

    result = handler(calendar, vikunja).run(request("2026-11-02T14:15:00"))

    assert result.status == "REVIEW"
    assert result.calendar == "READBACK_MISMATCH"
    assert result.vikunja == "NOT_ATTEMPTED"
    assert calendar.get_calls == 1
    assert vikunja.update_calls == 0


def test_vikunja_failure_after_verified_calendar_is_partial() -> None:
    calendar = FakeCalendar()
    vikunja = FakeVikunja()
    vikunja.fail_update = True

    result = handler(calendar, vikunja).run(request("2026-11-02T14:15:00"))

    assert result.status == "PARTIAL"
    assert result.calendar == "VERIFIED"
    assert result.vikunja == "WRITE_FAILED"
    assert calendar.get_calls == 1


def test_uncertain_calendar_insert_is_partial_and_is_not_blindly_retried() -> None:
    calendar = FakeCalendar()
    calendar.fail_insert = True
    vikunja = FakeVikunja()

    result = handler(calendar, vikunja).run(request("2026-11-02T14:15:00"))

    assert result.status == "PARTIAL"
    assert result.calendar == "WRITE_UNCERTAIN"
    assert result.calendar_action == "INSERT_ATTEMPTED"
    assert calendar.insert_calls == 1
    assert vikunja.update_calls == 0


def test_repeated_run_is_idempotent_and_still_reads_back_both_systems() -> None:
    calendar = FakeCalendar()
    vikunja = FakeVikunja()
    service = handler(calendar, vikunja)

    first = service.run(request("2026-11-02T14:15:00"))
    second = service.run(request("2026-11-02T14:15:00"))

    assert first.status == second.status == "SUCCESS"
    assert calendar.insert_calls == 1
    assert calendar.update_calls == 0
    assert calendar.get_calls == 2
    assert vikunja.update_calls == 1
    assert second.calendar_action == "UNCHANGED"
    assert second.vikunja_action == "UNCHANGED"


def test_dry_run_has_no_writes_and_redacts_sensitive_payload_fields() -> None:
    calendar = FakeCalendar()
    vikunja = FakeVikunja()
    raw = request("2026-11-02T14:15:00")

    result = handler(calendar, vikunja).run(raw, dry_run=True)
    rendered = json.dumps(result.to_dict(), sort_keys=True)

    assert result.status == "DRY_RUN"
    assert calendar.insert_calls == calendar.update_calls == vikunja.update_calls == 0
    assert raw["description"] not in rendered
    assert raw["case_id"] not in rendered
    assert str(raw["vikunja_task_id"]) not in rendered
    assert raw["authorization"]["statement"] not in rendered
    assert "<redacted>" in rendered


def test_authorization_must_be_saschas_concrete_statement() -> None:
    raw = request("2026-11-02T14:15:00")
    raw["authorization"]["actor"] = "partner"

    with pytest.raises(MODULE.ContractError, match="authorization_actor_invalid"):
        MODULE.build_plan(raw)
