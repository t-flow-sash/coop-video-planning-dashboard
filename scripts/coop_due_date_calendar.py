#!/usr/bin/env python3
"""Explicit, user-authorized Coop due-date to Vikunja/Google Calendar handler.

This is deliberately a one-shot CLI. It is not imported by, or wired to, a scheduler.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo

BERLIN = ZoneInfo("Europe/Berlin")
CALENDAR_ID = "primary"
CONTRACT_VERSION = "1"
SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")


class ContractError(ValueError):
    pass


class ExternalReadError(RuntimeError):
    pass


class ExternalWriteError(RuntimeError):
    pass


class CalendarProtocol(Protocol):
    def verify_primary(
        self, expected_fingerprint: str, expected_timezone: str
    ) -> dict[str, str]: ...

    def find(self, dedupe_key: str) -> list[dict[str, Any]]: ...

    def insert(self, body: dict[str, Any]) -> dict[str, Any]: ...

    def update(self, event_id: str, body: dict[str, Any]) -> dict[str, Any]: ...

    def get(self, event_id: str) -> dict[str, Any]: ...


class VikunjaProtocol(Protocol):
    def get_task(self, task_id: int) -> dict[str, Any]: ...

    def update_due(self, task_id: int, due_date: str) -> dict[str, Any]: ...


@dataclass(frozen=True)
class DuePlan:
    case_id: str
    task_id: int
    evidence_id: str
    dedupe_key: str
    calendar_body: dict[str, Any]
    vikunja_due_date: str


@dataclass(frozen=True)
class RunResult:
    status: str
    calendar: str
    vikunja: str
    calendar_action: str
    vikunja_action: str
    dedupe_key: str
    event_id: str | None = None
    event_link: str | None = None
    payloads: dict[str, Any] | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {key: value for key, value in asdict(self).items() if value is not None}


def _required_text(mapping: dict[str, Any], key: str, error: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ContractError(error)
    return value.strip()


def _parse_date(value: str, error: str) -> date:
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ContractError(error) from exc
    if parsed.isoformat() != value:
        raise ContractError(error)
    return parsed


def _berlin_datetime(value: str, error: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ContractError(error) from exc
    if parsed.tzinfo is not None:
        return parsed.astimezone(BERLIN).replace(microsecond=0)

    parsed = parsed.replace(microsecond=0)
    fold_zero = parsed.replace(tzinfo=BERLIN, fold=0)
    fold_one = parsed.replace(tzinfo=BERLIN, fold=1)
    if fold_zero.utcoffset() != fold_one.utcoffset():
        roundtrips = {
            candidate.astimezone(UTC).astimezone(BERLIN).replace(tzinfo=None)
            for candidate in (fold_zero, fold_one)
        }
        if parsed not in roundtrips:
            raise ContractError(f"{error}_nonexistent_berlin_time")
        raise ContractError(f"{error}_ambiguous_berlin_time_requires_offset")
    return fold_zero


def _google_datetime(value: datetime) -> dict[str, str]:
    return {
        "dateTime": value.isoformat(timespec="seconds"),
        "timeZone": "Europe/Berlin",
    }


def _utc_z(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _dedupe_key(case_id: str, task_id: int) -> str:
    canonical = json.dumps(
        {"case_id": case_id, "vikunja_task_id": task_id},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def build_plan(raw: dict[str, Any]) -> DuePlan:
    if not isinstance(raw, dict):
        raise ContractError("input_invalid")
    case_id = _required_text(raw, "case_id", "case_id_required")
    if len(case_id) > 200:
        raise ContractError("case_id_invalid")
    task_id = raw.get("vikunja_task_id")
    if not isinstance(task_id, int) or isinstance(task_id, bool) or task_id <= 0:
        raise ContractError("vikunja_task_id_invalid")

    authorization = raw.get("authorization")
    if not isinstance(authorization, dict):
        raise ContractError("authorization_required")
    actor = _required_text(authorization, "actor", "authorization_actor_required")
    if actor.casefold() != "sascha":
        raise ContractError("authorization_actor_invalid")
    evidence_id = _required_text(
        authorization, "evidence_id", "authorization_evidence_required"
    )
    _required_text(authorization, "statement", "authorization_statement_required")

    summary = _required_text(raw, "summary", "summary_required")
    description = raw.get("description", "")
    if not isinstance(description, str):
        raise ContractError("description_invalid")
    attendees = raw.get("attendees", [])
    if not isinstance(attendees, list) or any(
        not isinstance(item, str) or not item.strip() for item in attendees
    ):
        raise ContractError("attendees_invalid")
    normalized_attendees = sorted({item.strip().casefold() for item in attendees})

    start_value = _required_text(raw, "start", "start_required")
    end_value = raw.get("end")
    if end_value is not None and (
        not isinstance(end_value, str) or not end_value.strip()
    ):
        raise ContractError("end_invalid")

    if DATE_RE.fullmatch(start_value):
        start_date = _parse_date(start_value, "start_invalid")
        if end_value is None:
            end_date = start_date + timedelta(days=1)
        elif DATE_RE.fullmatch(end_value):
            end_date = _parse_date(end_value, "end_invalid")
        else:
            raise ContractError("all_day_end_must_be_date")
        if end_date <= start_date:
            raise ContractError("end_must_be_after_start")
        calendar_start: dict[str, str] = {"date": start_date.isoformat()}
        calendar_end: dict[str, str] = {"date": end_date.isoformat()}
        local_due = datetime.combine(start_date, time(23, 59, 59), tzinfo=BERLIN)
    else:
        start_at = _berlin_datetime(start_value, "start_invalid")
        if end_value is None:
            end_at = start_at + timedelta(minutes=30)
        elif DATE_RE.fullmatch(end_value):
            raise ContractError("timed_end_must_be_datetime")
        else:
            end_at = _berlin_datetime(end_value, "end_invalid")
        if end_at <= start_at:
            raise ContractError("end_must_be_after_start")
        calendar_start = _google_datetime(start_at)
        calendar_end = _google_datetime(end_at)
        local_due = start_at

    dedupe_key = _dedupe_key(case_id, task_id)
    body: dict[str, Any] = {
        "summary": summary,
        "description": description,
        "start": calendar_start,
        "end": calendar_end,
        "attendees": [{"email": item} for item in normalized_attendees],
        "extendedProperties": {
            "private": {
                "coopDueKey": dedupe_key,
                "coopCaseId": case_id,
                "vikunjaTaskId": str(task_id),
                "contractVersion": CONTRACT_VERSION,
            }
        },
    }
    return DuePlan(
        case_id=case_id,
        task_id=task_id,
        evidence_id=evidence_id,
        dedupe_key=dedupe_key,
        calendar_body=body,
        vikunja_due_date=_utc_z(local_due),
    )


def _event_matches(event: dict[str, Any], body: dict[str, Any]) -> bool:
    for key in ("summary", "start", "end", "extendedProperties"):
        if event.get(key) != body.get(key):
            return False
    if event.get("description", "") != body.get("description", ""):
        return False
    current_attendees = sorted(
        str(item.get("email", "")).casefold() for item in event.get("attendees", [])
    )
    desired_attendees = sorted(item["email"].casefold() for item in body["attendees"])
    return current_attendees == desired_attendees


def _verify_event(event: dict[str, Any], event_id: str, plan: DuePlan) -> str:
    if event.get("id") != event_id or not _event_matches(event, plan.calendar_body):
        raise ExternalReadError("calendar_event_readback_mismatch")
    link = event.get("htmlLink")
    if not isinstance(link, str) or not link.startswith("https://"):
        raise ExternalReadError("calendar_event_link_invalid")
    private = event.get("extendedProperties", {}).get("private", {})
    if private.get("coopDueKey") != plan.dedupe_key:
        raise ExternalReadError("calendar_dedupe_readback_mismatch")
    return link


class CoopDueDateHandler:
    def __init__(
        self,
        *,
        calendar: CalendarProtocol,
        vikunja: VikunjaProtocol,
        calendar_account_fingerprint: str,
    ) -> None:
        if not SHA256_RE.fullmatch(calendar_account_fingerprint):
            raise ContractError("calendar_account_fingerprint_invalid")
        self.calendar = calendar
        self.vikunja = vikunja
        self.calendar_account_fingerprint = calendar_account_fingerprint

    def run(self, raw: dict[str, Any], *, dry_run: bool = False) -> RunResult:
        plan = build_plan(raw)
        if dry_run:
            return RunResult(
                status="DRY_RUN",
                calendar="NOT_ATTEMPTED",
                vikunja="NOT_ATTEMPTED",
                calendar_action="WOULD_UPSERT",
                vikunja_action="WOULD_UPDATE",
                dedupe_key=plan.dedupe_key,
                payloads=_redacted_payloads(plan, raw),
            )

        event_id: str | None = None
        event_link: str | None = None
        calendar_action = "NOT_ATTEMPTED"
        calendar_write_attempted = False
        try:
            contract = self.calendar.verify_primary(
                self.calendar_account_fingerprint, "Europe/Berlin"
            )
            if contract.get("calendar_id") != CALENDAR_ID:
                raise ExternalReadError("calendar_id_mismatch")
            matches = self.calendar.find(plan.dedupe_key)
            if len(matches) > 1:
                return RunResult(
                    status="REVIEW",
                    calendar="DEDUPE_AMBIGUOUS",
                    vikunja="NOT_ATTEMPTED",
                    calendar_action="NOT_ATTEMPTED",
                    vikunja_action="NOT_ATTEMPTED",
                    dedupe_key=plan.dedupe_key,
                    reason="multiple_calendar_events",
                )
            if not matches:
                calendar_write_attempted = True
                calendar_action = "INSERT_ATTEMPTED"
                created = self.calendar.insert(plan.calendar_body)
                calendar_action = "INSERTED"
                event_id = created.get("id")
            else:
                event_id = matches[0].get("id")
                if not isinstance(event_id, str) or not event_id:
                    raise ExternalReadError("calendar_event_id_invalid")
                if _event_matches(matches[0], plan.calendar_body):
                    calendar_action = "UNCHANGED"
                else:
                    calendar_write_attempted = True
                    calendar_action = "UPDATE_ATTEMPTED"
                    updated = self.calendar.update(event_id, plan.calendar_body)
                    calendar_action = "UPDATED"
                    event_id = updated.get("id")
            if not isinstance(event_id, str) or not event_id:
                raise ExternalReadError("calendar_event_id_invalid")
            readback = self.calendar.get(event_id)
            event_link = _verify_event(readback, event_id, plan)
        except ExternalReadError as exc:
            return RunResult(
                status="REVIEW",
                calendar="READBACK_MISMATCH",
                vikunja="NOT_ATTEMPTED",
                calendar_action=calendar_action,
                vikunja_action="NOT_ATTEMPTED",
                dedupe_key=plan.dedupe_key,
                event_id=event_id,
                reason=str(exc),
            )
        except ExternalWriteError as exc:
            return RunResult(
                status="PARTIAL" if calendar_write_attempted else "FAILED",
                calendar=(
                    "WRITE_UNCERTAIN" if calendar_write_attempted else "WRITE_FAILED"
                ),
                vikunja="NOT_ATTEMPTED",
                calendar_action=calendar_action,
                vikunja_action="NOT_ATTEMPTED",
                dedupe_key=plan.dedupe_key,
                event_id=event_id,
                reason=str(exc),
            )

        vikunja_action = "NOT_ATTEMPTED"
        try:
            before = self.vikunja.get_task(plan.task_id)
            if before.get("id") != plan.task_id:
                raise ExternalReadError("vikunja_task_binding_mismatch")
            if before.get("due_date") == plan.vikunja_due_date:
                vikunja_action = "UNCHANGED"
            else:
                self.vikunja.update_due(plan.task_id, plan.vikunja_due_date)
                vikunja_action = "UPDATED"
            after = self.vikunja.get_task(plan.task_id)
            if (
                after.get("id") != plan.task_id
                or after.get("due_date") != plan.vikunja_due_date
            ):
                raise ExternalReadError("vikunja_readback_mismatch")
        except ExternalWriteError as exc:
            return RunResult(
                status="PARTIAL",
                calendar="VERIFIED",
                vikunja="WRITE_FAILED",
                calendar_action=calendar_action,
                vikunja_action=vikunja_action,
                dedupe_key=plan.dedupe_key,
                event_id=event_id,
                event_link=event_link,
                reason=str(exc),
            )
        except ExternalReadError as exc:
            return RunResult(
                status="PARTIAL",
                calendar="VERIFIED",
                vikunja="READBACK_MISMATCH",
                calendar_action=calendar_action,
                vikunja_action=vikunja_action,
                dedupe_key=plan.dedupe_key,
                event_id=event_id,
                event_link=event_link,
                reason=str(exc),
            )

        return RunResult(
            status="SUCCESS",
            calendar="VERIFIED",
            vikunja="VERIFIED",
            calendar_action=calendar_action,
            vikunja_action=vikunja_action,
            dedupe_key=plan.dedupe_key,
            event_id=event_id,
            event_link=event_link,
        )


def _redacted_payloads(plan: DuePlan, raw: dict[str, Any]) -> dict[str, Any]:
    calendar = json.loads(json.dumps(plan.calendar_body))
    calendar["summary"] = "<redacted>"
    calendar["description"] = "<redacted>"
    calendar["attendees"] = ["<redacted>" for _ in calendar["attendees"]]
    private = calendar["extendedProperties"]["private"]
    private["coopCaseId"] = "<redacted>"
    private["vikunjaTaskId"] = "<redacted>"
    authorization = {
        "actor": raw["authorization"]["actor"],
        "evidence_id": "<redacted>",
        "statement": "<redacted>",
    }
    return {
        "authorization": authorization,
        "calendar": {"calendarId": CALENDAR_ID, "body": calendar},
        "vikunja": {"task_id": "<redacted>", "due_date": plan.vikunja_due_date},
    }


class OAuthTokenProvider:
    def __init__(self, client_id: str, client_secret: str, refresh_token: str) -> None:
        if not all((client_id, client_secret, refresh_token)):
            raise ContractError("google_oauth_configuration_missing")
        self._client_id = client_id
        self._client_secret = client_secret
        self._refresh_token = refresh_token
        self._access_token: str | None = None

    def access_token(self) -> str:
        if self._access_token is not None:
            return self._access_token
        payload = urllib.parse.urlencode(
            {
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "refresh_token": self._refresh_token,
                "grant_type": "refresh_token",
            }
        ).encode()
        request = urllib.request.Request(
            "https://oauth2.googleapis.com/token",
            data=payload,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                value = json.load(response)
        except (OSError, ValueError, urllib.error.HTTPError) as exc:
            raise ExternalReadError("google_oauth_refresh_failed") from exc
        token = value.get("access_token") if isinstance(value, dict) else None
        if not isinstance(token, str) or not token:
            raise ExternalReadError("google_oauth_refresh_invalid")
        self._access_token = token
        return token


class GoogleCalendarClient:
    def __init__(self, token_provider: OAuthTokenProvider) -> None:
        self._tokens = token_provider

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
        write: bool = False,
    ) -> dict[str, Any]:
        url = f"https://www.googleapis.com/calendar/v3/{path.lstrip('/')}"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = (
            json.dumps(body, separators=(",", ":")).encode()
            if body is not None
            else None
        )
        request = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self._tokens.access_token()}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                value = json.load(response)
        except (OSError, ValueError, urllib.error.HTTPError) as exc:
            error = ExternalWriteError if write else ExternalReadError
            raise error(
                f"google_calendar_{'write' if write else 'read'}_failed"
            ) from exc
        if not isinstance(value, dict):
            error = ExternalWriteError if write else ExternalReadError
            raise error("google_calendar_response_invalid")
        return value

    def verify_primary(
        self, expected_fingerprint: str, expected_timezone: str
    ) -> dict[str, str]:
        value = self._request("GET", "users/me/calendarList/primary")
        calendar_id = value.get("id")
        zone = value.get("timeZone")
        if not isinstance(calendar_id, str) or not calendar_id:
            raise ExternalReadError("primary_calendar_id_invalid")
        if not isinstance(zone, str):
            raise ExternalReadError("primary_calendar_timezone_invalid")
        fingerprint = hashlib.sha256(
            calendar_id.strip().casefold().encode()
        ).hexdigest()
        if fingerprint != expected_fingerprint:
            raise ExternalReadError("primary_calendar_account_mismatch")
        if zone != expected_timezone:
            raise ExternalReadError("primary_calendar_timezone_mismatch")
        return {
            "calendar_id": CALENDAR_ID,
            "timezone": zone,
            "fingerprint": fingerprint,
        }

    def find(self, dedupe_key: str) -> list[dict[str, Any]]:
        value = self._request(
            "GET",
            "calendars/primary/events",
            query={
                "privateExtendedProperty": f"coopDueKey={dedupe_key}",
                "showDeleted": "false",
                "singleEvents": "true",
                "maxResults": "3",
            },
        )
        items = value.get("items", [])
        if not isinstance(items, list) or any(
            not isinstance(item, dict) for item in items
        ):
            raise ExternalReadError("calendar_search_response_invalid")
        return items

    def insert(self, body: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "calendars/primary/events", body=body, write=True)

    def update(self, event_id: str, body: dict[str, Any]) -> dict[str, Any]:
        quoted = urllib.parse.quote(event_id, safe="")
        return self._request(
            "PUT", f"calendars/primary/events/{quoted}", body=body, write=True
        )

    def get(self, event_id: str) -> dict[str, Any]:
        quoted = urllib.parse.quote(event_id, safe="")
        return self._request("GET", f"calendars/primary/events/{quoted}")


class VikunjaClient:
    def __init__(self, base_url: str, read_token: str, update_token: str) -> None:
        parsed = urllib.parse.urlsplit(base_url.rstrip("/"))
        if parsed.scheme != "https" and parsed.hostname not in {
            "127.0.0.1",
            "localhost",
            "::1",
        }:
            raise ContractError("vikunja_url_must_use_https")
        if not parsed.netloc or not read_token or not update_token:
            raise ContractError("vikunja_configuration_missing")
        self._base_url = base_url.rstrip("/")
        self._read_token = read_token
        self._update_token = update_token

    def _request(
        self,
        method: str,
        path: str,
        token: str,
        *,
        body: dict[str, Any] | None = None,
        write: bool = False,
    ) -> dict[str, Any]:
        data = (
            json.dumps(body, separators=(",", ":")).encode()
            if body is not None
            else None
        )
        request = urllib.request.Request(
            f"{self._base_url}/api/v1/{path.lstrip('/')}",
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                value = json.load(response)
        except (OSError, ValueError, urllib.error.HTTPError) as exc:
            error = ExternalWriteError if write else ExternalReadError
            raise error(f"vikunja_{'write' if write else 'read'}_failed") from exc
        if not isinstance(value, dict):
            error = ExternalWriteError if write else ExternalReadError
            raise error("vikunja_response_invalid")
        return value

    def get_task(self, task_id: int) -> dict[str, Any]:
        return self._request("GET", f"tasks/{task_id}", self._read_token)

    def update_due(self, task_id: int, due_date: str) -> dict[str, Any]:
        return self._request(
            "POST",
            f"tasks/{task_id}",
            self._update_token,
            body={"due_date": due_date},
            write=True,
        )


def _load_env_file(path: Path) -> None:
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode != 0o600:
        raise ContractError("env_file_mode_must_be_0600")
    for number, line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in stripped:
            raise ContractError(f"env_file_invalid_line_{number}")
        key, value = stripped.split("=", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
            raise ContractError(f"env_file_invalid_key_line_{number}")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        os.environ.setdefault(key, value)


def _required_env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise ContractError(f"{name.lower()}_missing")
    return value


def _calendar_from_env() -> tuple[GoogleCalendarClient, str]:
    fingerprint = _required_env("GOOGLE_CALENDAR_ACCOUNT_SHA256")
    tokens = OAuthTokenProvider(
        _required_env("GOOGLE_CALENDAR_CLIENT_ID"),
        _required_env("GOOGLE_CALENDAR_CLIENT_SECRET"),
        _required_env("GOOGLE_CALENDAR_REFRESH_TOKEN"),
    )
    return GoogleCalendarClient(tokens), fingerprint


def _clients_from_env() -> tuple[GoogleCalendarClient, VikunjaClient, str]:
    calendar, fingerprint = _calendar_from_env()
    vikunja = VikunjaClient(
        _required_env("VIKUNJA_URL"),
        _required_env("VIKUNJA_TASK_READ_TOKEN"),
        _required_env("VIKUNJA_TASK_UPDATE_TOKEN"),
    )
    return calendar, vikunja, fingerprint


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--input", type=Path, help="JSON request containing Sascha's authorization"
    )
    parser.add_argument(
        "--env-file", type=Path, help="optional mode-0600 environment file"
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--dry-run", action="store_true", help="validate and render redacted payloads"
    )
    mode.add_argument(
        "--preflight",
        action="store_true",
        help="read-only primary-calendar contract check",
    )
    mode.add_argument(
        "--execute", action="store_true", help="perform the explicit one-shot upsert"
    )
    args = parser.parse_args(argv)

    try:
        if args.env_file:
            _load_env_file(args.env_file)
        if args.dry_run:
            if args.input is None:
                raise ContractError("input_required")
            raw = json.loads(args.input.read_text(encoding="utf-8"))
            plan = build_plan(raw)
            result = RunResult(
                status="DRY_RUN",
                calendar="NOT_ATTEMPTED",
                vikunja="NOT_ATTEMPTED",
                calendar_action="WOULD_UPSERT",
                vikunja_action="WOULD_UPDATE",
                dedupe_key=plan.dedupe_key,
                payloads=_redacted_payloads(plan, raw),
            )
        elif args.preflight:
            calendar, fingerprint = _calendar_from_env()
            contract = calendar.verify_primary(fingerprint, "Europe/Berlin")
            result = RunResult(
                status="PREFLIGHT_OK",
                calendar="VERIFIED",
                vikunja="NOT_ATTEMPTED",
                calendar_action="READ_ONLY",
                vikunja_action="NOT_ATTEMPTED",
                dedupe_key="not-applicable",
                payloads={"calendar": contract},
            )
        else:
            calendar, vikunja, fingerprint = _clients_from_env()
            if args.input is None:
                raise ContractError("input_required")
            raw = json.loads(args.input.read_text(encoding="utf-8"))
            result = CoopDueDateHandler(
                calendar=calendar,
                vikunja=vikunja,
                calendar_account_fingerprint=fingerprint,
            ).run(raw)
        print(json.dumps(result.to_dict(), sort_keys=True, separators=(",", ":")))
        return 0 if result.status in {"SUCCESS", "DRY_RUN", "PREFLIGHT_OK"} else 2
    except (ContractError, ExternalReadError, json.JSONDecodeError, OSError) as exc:
        print(
            json.dumps({"status": "FAILED", "reason": str(exc)}, sort_keys=True),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
