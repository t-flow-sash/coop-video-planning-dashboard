from __future__ import annotations

import pytest

from app.vikunja_agent_bridge.calendar_transport import CalendarProjection, CalendarWriter

pytestmark = pytest.mark.no_db


class FakeCalendar:
    def __init__(self, *, lose_ack: bool = False, accept: bool = True) -> None:
        self.events: dict[str, dict[str, object]] = {}
        self.writes = 0
        self.lose_ack = lose_ack
        self.accept = accept

    def get_event(self, calendar_id: str, event_id: str) -> dict[str, object] | None:
        assert calendar_id == "calendar@test"
        return self.events.get(event_id)

    def insert_event(self, calendar_id: str, event: dict[str, object]) -> None:
        self.writes += 1
        if self.accept:
            self.events[str(event["id"])] = event
        if self.lose_ack:
            raise TimeoutError("lost")

    def update_event(self, calendar_id: str, event_id: str, event: dict[str, object]) -> None:
        self.insert_event(calendar_id, event)


def projection() -> CalendarProjection:
    return CalendarProjection(28, "deliverable-a", "2026-12-21", "Aqara Video")


def test_calendar_write_is_deduplicated_and_read_back(tmp_path) -> None:
    calendar = FakeCalendar()
    writer = CalendarWriter(tmp_path / "state.db", calendar, "calendar@test")

    first = writer.project(projection())
    second = writer.project(projection())

    assert first == second
    assert calendar.writes == 1
    assert calendar.events[first]["start"] == {"date": "2026-12-21"}
    assert calendar.events[first]["end"] == {"date": "2026-12-22"}


def test_calendar_lost_ack_reconciles_without_second_write(tmp_path) -> None:
    calendar = FakeCalendar(lose_ack=True)
    writer = CalendarWriter(tmp_path / "state.db", calendar, "calendar@test")

    writer.project(projection())
    writer.project(projection())

    assert calendar.writes == 1


def test_calendar_uncertain_never_retries_write(tmp_path) -> None:
    calendar = FakeCalendar(lose_ack=True, accept=False)
    writer = CalendarWriter(tmp_path / "state.db", calendar, "calendar@test")

    with pytest.raises(RuntimeError, match="CALENDAR_WRITE_UNCERTAIN"):
        writer.project(projection())
    with pytest.raises(RuntimeError, match="CALENDAR_WRITE_UNCERTAIN"):
        writer.project(projection())

    assert calendar.writes == 1


def test_new_due_date_cannot_bypass_unresolved_old_write(tmp_path) -> None:
    calendar = FakeCalendar(lose_ack=True, accept=False)
    writer = CalendarWriter(tmp_path / "state.db", calendar, "calendar@test")
    with pytest.raises(RuntimeError, match="CALENDAR_WRITE_UNCERTAIN"):
        writer.project(projection())
    changed = CalendarProjection(28, "deliverable-a", "2026-12-22", "Aqara Video")

    with pytest.raises(RuntimeError, match="CALENDAR_WRITE_UNCERTAIN"):
        writer.project(changed)

    assert calendar.writes == 1
