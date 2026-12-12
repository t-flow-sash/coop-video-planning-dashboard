"""At-most-once Google Calendar due-date projection with authoritative read-back."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class CalendarProjection:
    coop_task_id: int
    deliverable_key: str
    due_date: str
    title: str

    @property
    def event_id(self) -> str:
        stable = f"{self.coop_task_id}:{self.deliverable_key}"
        return "coop" + hashlib.sha256(stable.encode()).hexdigest()[:40]

    @property
    def action_key(self) -> str:
        raw = json.dumps(self.__dict__, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode()).hexdigest()

    def event(self) -> dict[str, object]:
        start = date.fromisoformat(self.due_date)
        return {
            "id": self.event_id,
            "summary": self.title,
            "start": {"date": start.isoformat()},
            "end": {"date": (start + timedelta(days=1)).isoformat()},
            "extendedProperties": {
                "private": {
                    "coop_task_id": str(self.coop_task_id),
                    "deliverable_key": self.deliverable_key,
                    "action_key": self.action_key,
                }
            },
        }


class CalendarClient(Protocol):
    def get_event(self, calendar_id: str, event_id: str) -> dict[str, object] | None: ...

    def insert_event(self, calendar_id: str, event: dict[str, object]) -> None: ...

    def update_event(self, calendar_id: str, event_id: str, event: dict[str, object]) -> None: ...


class TokenProvider(Protocol):
    def access_token(self) -> str: ...


def _matches(actual: dict[str, object] | None, expected: dict[str, object]) -> bool:
    if actual is None:
        return False
    for key in ("id", "summary", "start", "end", "extendedProperties"):
        if actual.get(key) != expected.get(key):
            return False
    return True


class CalendarWriter:
    def __init__(self, database: str | Path, client: CalendarClient, calendar_id: str) -> None:
        if not calendar_id:
            raise ValueError("calendar_id_missing")
        self.database = Path(database)
        self.client = client
        self.calendar_id = calendar_id
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS calendar_write (
                    action_key TEXT PRIMARY KEY,
                    event_id TEXT NOT NULL,
                    projection_json TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('RECORDED','WRITE_UNCERTAIN','VERIFIED')),
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )

    def project(self, projection: CalendarProjection) -> str:
        expected = projection.event()
        encoded = json.dumps(projection.__dict__, sort_keys=True, separators=(",", ":"))
        with sqlite3.connect(self.database) as connection:
            unresolved = connection.execute(
                "SELECT action_key, projection_json FROM calendar_write "
                "WHERE event_id=? AND status='WRITE_UNCERTAIN'",
                (projection.event_id,),
            ).fetchall()
        for old_key, old_json in unresolved:
            old = CalendarProjection(**json.loads(old_json))
            actual = self.client.get_event(self.calendar_id, projection.event_id)
            if not _matches(actual, old.event()):
                raise RuntimeError("CALENDAR_WRITE_UNCERTAIN")
            self._verified(str(old_key))
        with sqlite3.connect(self.database, isolation_level="IMMEDIATE") as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT OR IGNORE INTO calendar_write(action_key,event_id,projection_json,status) "
                "VALUES (?, ?, ?, 'RECORDED')",
                (projection.action_key, projection.event_id, encoded),
            )
            row = connection.execute(
                "SELECT status, projection_json FROM calendar_write WHERE action_key = ?",
                (projection.action_key,),
            ).fetchone()
            if row is None or row[1] != encoded:
                raise RuntimeError("calendar_binding_conflict")
        actual = self.client.get_event(self.calendar_id, projection.event_id)
        if _matches(actual, expected):
            self._verified(projection.action_key)
            return projection.event_id
        if row[0] == "WRITE_UNCERTAIN":
            raise RuntimeError("CALENDAR_WRITE_UNCERTAIN")
        with sqlite3.connect(self.database, isolation_level="IMMEDIATE") as connection:
            connection.execute("BEGIN IMMEDIATE")
            claimed = connection.execute(
                "UPDATE calendar_write SET status='WRITE_UNCERTAIN', updated_at=CURRENT_TIMESTAMP "
                "WHERE action_key=? AND status='RECORDED'",
                (projection.action_key,),
            ).rowcount
        if claimed != 1:
            raise RuntimeError("CALENDAR_WRITE_UNCERTAIN")
        try:
            if actual is None:
                self.client.insert_event(self.calendar_id, expected)
            else:
                self.client.update_event(self.calendar_id, projection.event_id, expected)
        except (TimeoutError, OSError, urllib.error.URLError):
            pass
        readback = self.client.get_event(self.calendar_id, projection.event_id)
        if not _matches(readback, expected):
            raise RuntimeError("CALENDAR_WRITE_UNCERTAIN")
        self._verified(projection.action_key)
        return projection.event_id

    def _verified(self, action_key: str) -> None:
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                "UPDATE calendar_write SET status='VERIFIED', updated_at=CURRENT_TIMESTAMP "
                "WHERE action_key=?",
                (action_key,),
            )


class GoogleCalendarClient:
    """Minimal Calendar v3 client reusing the Gmail OAuth token provider."""

    def __init__(
        self,
        token_provider: TokenProvider,
        write_gate: Callable[[str], None] | None = None,
    ) -> None:
        self.token_provider = token_provider
        self.write_gate = write_gate

    def set_write_gate(self, gate: Callable[[str], None]) -> None:
        self.write_gate = gate

    def _request(
        self, method: str, path: str, payload: dict[str, object] | None = None
    ) -> dict[str, object] | None:
        token = self.token_provider.access_token()
        if method not in {"GET", "HEAD"}:
            if self.write_gate is None:
                raise ValueError("write_gate_missing")
            self.write_gate(f"calendar:{method.casefold()}")
        request = urllib.request.Request(
            "https://www.googleapis.com/calendar/v3" + path,
            data=None if payload is None else json.dumps(payload).encode(),
            method=method,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            raise
        parsed = json.loads(raw) if raw else {}
        if not isinstance(parsed, dict):
            raise ValueError("calendar_response_invalid")
        return parsed

    def get_event(self, calendar_id: str, event_id: str) -> dict[str, object] | None:
        return self._request(
            "GET", f"/calendars/{urllib.parse.quote(calendar_id, safe='')}/events/{event_id}"
        )

    def attest_calendar(self, calendar_id: str) -> str:
        payload = self._request("GET", f"/calendars/{urllib.parse.quote(calendar_id, safe='')}")
        if payload is None or payload.get("id") != calendar_id:
            raise ValueError("calendar_identity_mismatch")
        return calendar_id

    def insert_event(self, calendar_id: str, event: dict[str, object]) -> None:
        self._request(
            "POST", f"/calendars/{urllib.parse.quote(calendar_id, safe='')}/events", event
        )

    def update_event(self, calendar_id: str, event_id: str, event: dict[str, object]) -> None:
        self._request(
            "PUT",
            f"/calendars/{urllib.parse.quote(calendar_id, safe='')}/events/{event_id}",
            event,
        )
