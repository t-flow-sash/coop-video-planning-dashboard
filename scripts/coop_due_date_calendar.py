#!/usr/bin/env python3
"""One-shot, Discord-authorized Coop due-date Calendar/Vikunja handler."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Protocol, cast
from zoneinfo import ZoneInfo

BERLIN = ZoneInfo("Europe/Berlin")
CALENDAR_ID = "primary"
CONTRACT_VERSION = "2"
SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
SNOWFLAKE_RE = re.compile(r"[0-9]{1,20}\Z")
CASE_RE = r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}"
TIME_VALUE_RE = r"[^\s]+"
COMMAND_RE = re.compile(
    rf"/coop-termin case=(?P<case>{CASE_RE}) start=(?P<start>{TIME_VALUE_RE})"
    rf"(?: end=(?P<end>{TIME_VALUE_RE}))?\Z"
)
GOOGLE_CALENDAR_WRITE_SCOPES = {
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/calendar.events",
}
VIKUNJA_TOKEN_MODES = {"separate_narrow", "approved_full_access"}
VIKUNJA_FULL_ACCESS_APPROVAL_ID = "1578463495840595970"


class ContractError(ValueError):
    pass


class ExternalReadError(RuntimeError):
    pass


class ExternalWriteError(RuntimeError):
    pass


class NotFoundError(ExternalReadError):
    pass


class CalendarConflict(ExternalWriteError):
    pass


@dataclass(frozen=True)
class AuthorizationProof:
    case_id: str
    task_id: int
    start: str
    end: str | None
    evidence_id: str
    timestamp: str


@dataclass(frozen=True)
class DuePlan:
    case_id: str
    task_id: int
    evidence_id: str
    dedupe_key: str
    event_id: str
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


class AuthorizationProtocol(Protocol):
    def resolve(self, reference: dict[str, Any]) -> AuthorizationProof: ...


class CalendarProtocol(Protocol):
    def verify_credentials(
        self, expected_account_fingerprint: str, expected_calendar_fingerprint: str
    ) -> dict[str, str]: ...

    def insert(self, event_id: str, body: dict[str, Any]) -> dict[str, Any]: ...

    def update(self, event_id: str, body: dict[str, Any]) -> dict[str, Any]: ...

    def get(self, event_id: str) -> dict[str, Any]: ...


class VikunjaProtocol(Protocol):
    def verify_credentials(self) -> dict[str, str]: ...

    def get_task(self, task_id: int) -> dict[str, Any]: ...

    def update_due(self, task_id: int, due_date: str) -> dict[str, Any]: ...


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
        parsed = datetime.fromisoformat(value).replace(microsecond=0)
    except ValueError as exc:
        raise ContractError(error) from exc
    local_value = parsed.replace(tzinfo=None)
    fold_zero = local_value.replace(tzinfo=BERLIN, fold=0)
    fold_one = local_value.replace(tzinfo=BERLIN, fold=1)
    valid_candidates = [
        candidate
        for candidate in (fold_zero, fold_one)
        if candidate.astimezone(UTC).astimezone(BERLIN).replace(tzinfo=None)
        == local_value
    ]
    if not valid_candidates:
        raise ContractError(f"{error}_nonexistent_berlin_time")
    valid_offsets = {candidate.utcoffset() for candidate in valid_candidates}
    if len(valid_offsets) > 1:
        if parsed.tzinfo is None:
            raise ContractError(f"{error}_ambiguous_berlin_time_requires_offset")
        matching = [
            candidate
            for candidate in valid_candidates
            if candidate.utcoffset() == parsed.utcoffset()
        ]
        if not matching:
            raise ContractError(f"{error}_ambiguous_berlin_time_requires_offset")
        return matching[0]
    if parsed.tzinfo is not None:
        return parsed.astimezone(BERLIN)
    return fold_zero


def _google_datetime(value: datetime) -> dict[str, str]:
    return {
        "dateTime": value.isoformat(timespec="seconds"),
        "timeZone": "Europe/Berlin",
    }


def _utc_z(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _binding(case_id: str, task_id: int) -> bytes:
    return json.dumps(
        {"case_id": case_id, "vikunja_task_id": task_id},
        sort_keys=True,
        separators=(",", ":"),
    ).encode()


def _dedupe_key(case_id: str, task_id: int) -> str:
    return hashlib.sha256(_binding(case_id, task_id)).hexdigest()


def _event_id(case_id: str, task_id: int) -> str:
    # Google permits lower-case base32hex (a-v, 0-9), length 5..1024.
    encoded = base64.b32hexencode(hashlib.sha256(_binding(case_id, task_id)).digest())
    return "coop" + encoded.decode("ascii").lower().rstrip("=")[:48]


def _validate_authorized_payload(
    raw: dict[str, Any], proof: AuthorizationProof
) -> None:
    if "vikunja_task_id" in raw:
        raise ContractError("vikunja_task_id_payload_forbidden")
    if _required_text(raw, "case_id", "case_id_required") != proof.case_id:
        raise ContractError("authorization_case_mismatch")
    if _required_text(raw, "start", "start_required") != proof.start:
        raise ContractError("authorization_start_mismatch")
    supplied_end = raw.get("end")
    if supplied_end is not None and not isinstance(supplied_end, str):
        raise ContractError("end_invalid")
    normalized_end = supplied_end.strip() if isinstance(supplied_end, str) else None
    if normalized_end != proof.end:
        raise ContractError("authorization_end_mismatch")


def build_plan(raw: dict[str, Any], proof: AuthorizationProof) -> DuePlan:
    if not isinstance(raw, dict):
        raise ContractError("input_invalid")
    _validate_authorized_payload(raw, proof)
    if proof.task_id <= 0:
        raise ContractError("trusted_task_mapping_invalid")
    summary = _required_text(raw, "summary", "summary_required")
    description = raw.get("description", "")
    if not isinstance(description, str):
        raise ContractError("description_invalid")
    attendees = raw.get("attendees", [])
    if not isinstance(attendees, list) or any(
        not isinstance(item, str) or not item.strip() for item in attendees
    ):
        raise ContractError("attendees_invalid")
    normalized_attendees = sorted(
        {cast(str, item).strip().casefold() for item in attendees}
    )
    start_value = proof.start
    end_value = proof.end
    if DATE_RE.fullmatch(start_value):
        start_date = _parse_date(start_value, "start_invalid")
        end_date = (
            start_date + timedelta(days=1)
            if end_value is None
            else _parse_date(end_value, "end_invalid")
        )
        if end_date <= start_date:
            raise ContractError("end_must_be_after_start")
        calendar_start: dict[str, str] = {"date": start_date.isoformat()}
        calendar_end: dict[str, str] = {"date": end_date.isoformat()}
        local_due = datetime.combine(start_date, time(23, 59, 59), tzinfo=BERLIN)
    else:
        start_at = _berlin_datetime(start_value, "start_invalid")
        start_instant = start_at.astimezone(UTC)
        end_at = (
            (start_instant + timedelta(minutes=30)).astimezone(BERLIN)
            if end_value is None
            else _berlin_datetime(end_value, "end_invalid")
        )
        if end_at.astimezone(UTC) <= start_instant:
            raise ContractError("end_must_be_after_start")
        calendar_start = _google_datetime(start_at)
        calendar_end = _google_datetime(end_at)
        local_due = start_at
    dedupe_key = _dedupe_key(proof.case_id, proof.task_id)
    event_id = _event_id(proof.case_id, proof.task_id)
    body: dict[str, Any] = {
        "id": event_id,
        "summary": summary,
        "description": description,
        "start": calendar_start,
        "end": calendar_end,
        "attendees": [{"email": item} for item in normalized_attendees],
        "extendedProperties": {
            "private": {
                "coopDueKey": dedupe_key,
                "coopCaseId": proof.case_id,
                "vikunjaTaskId": str(proof.task_id),
                "authorizationEvidence": proof.evidence_id,
                "authorizationTimestamp": proof.timestamp,
                "contractVersion": CONTRACT_VERSION,
            }
        },
    }
    return DuePlan(
        case_id=proof.case_id,
        task_id=proof.task_id,
        evidence_id=proof.evidence_id,
        dedupe_key=dedupe_key,
        event_id=event_id,
        calendar_body=body,
        vikunja_due_date=_utc_z(local_due),
    )


class DiscordAuthorizationResolver:
    def __init__(
        self,
        *,
        bot_token: str,
        expected_guild_id: str,
        expected_channel_id: str,
        expected_user_id: str,
        case_tasks: dict[str, int],
        fetch_message: Callable[[str, str], dict[str, Any]] | None = None,
    ) -> None:
        values = (bot_token, expected_guild_id, expected_channel_id, expected_user_id)
        if not all(values):
            raise ContractError("discord_configuration_missing")
        if not all(SNOWFLAKE_RE.fullmatch(value) for value in values[1:]):
            raise ContractError("discord_identity_configuration_invalid")
        if not case_tasks or any(
            not re.fullmatch(CASE_RE, case_id)
            or not isinstance(task_id, int)
            or isinstance(task_id, bool)
            or task_id <= 0
            for case_id, task_id in case_tasks.items()
        ):
            raise ContractError("case_task_mapping_invalid")
        self._bot_token = bot_token
        self._guild_id = expected_guild_id
        self._channel_id = expected_channel_id
        self._user_id = expected_user_id
        self._case_tasks = dict(case_tasks)
        self._fetch_message = fetch_message or self._discord_get

    def _discord_get(self, channel_id: str, message_id: str) -> dict[str, Any]:
        quoted_channel = urllib.parse.quote(channel_id, safe="")
        quoted_message = urllib.parse.quote(message_id, safe="")
        request = urllib.request.Request(
            f"https://discord.com/api/v10/channels/{quoted_channel}/messages/{quoted_message}",
            headers={
                "Authorization": f"Bot {self._bot_token}",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                value = json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise NotFoundError("discord_message_not_found") from exc
            raise ExternalReadError("discord_message_read_failed") from exc
        except (OSError, ValueError) as exc:
            raise ExternalReadError("discord_message_read_failed") from exc
        if not isinstance(value, dict):
            raise ExternalReadError("discord_message_response_invalid")
        return value

    def resolve(self, reference: dict[str, Any]) -> AuthorizationProof:
        if not isinstance(reference, dict):
            raise ContractError("authorization_reference_required")
        allowed = {"guild_id", "channel_id", "message_id"}
        if set(reference) != allowed:
            raise ContractError("authorization_reference_fields_invalid")
        guild_id = _required_text(reference, "guild_id", "discord_guild_required")
        channel_id = _required_text(reference, "channel_id", "discord_channel_required")
        message_id = _required_text(reference, "message_id", "discord_message_required")
        if guild_id != self._guild_id:
            raise ContractError("discord_guild_mismatch")
        if channel_id != self._channel_id:
            raise ContractError("discord_channel_mismatch")
        if not SNOWFLAKE_RE.fullmatch(message_id):
            raise ContractError("discord_message_id_invalid")
        try:
            message = self._fetch_message(self._channel_id, message_id)
        except NotFoundError as exc:
            raise ContractError("discord_message_not_found") from exc
        if message.get("id") != message_id:
            raise ContractError("discord_message_id_mismatch")
        if message.get("guild_id") != self._guild_id:
            raise ContractError("discord_guild_mismatch")
        if message.get("channel_id") != self._channel_id:
            raise ContractError("discord_channel_mismatch")
        author = message.get("author")
        if not isinstance(author, dict) or author.get("id") != self._user_id:
            raise ContractError("discord_actor_mismatch")
        if message.get("edited_timestamp") is not None:
            raise ContractError("discord_message_edited")
        timestamp = message.get("timestamp")
        if not isinstance(timestamp, str):
            raise ContractError("discord_timestamp_invalid")
        try:
            parsed_timestamp = datetime.fromisoformat(timestamp)
        except ValueError as exc:
            raise ContractError("discord_timestamp_invalid") from exc
        if parsed_timestamp.tzinfo is None:
            raise ContractError("discord_timestamp_invalid")
        content = message.get("content")
        match = COMMAND_RE.fullmatch(content) if isinstance(content, str) else None
        if match is None:
            raise ContractError("canonical_command_required")
        case_id = match.group("case")
        task_id = self._case_tasks.get(case_id)
        if task_id is None:
            raise ContractError("trusted_case_task_mapping_missing")
        # Parsing validates the exact authorized temporal values before they bind the plan.
        start = match.group("start")
        end = match.group("end")
        if DATE_RE.fullmatch(start):
            _parse_date(start, "authorized_start_invalid")
            if end is not None:
                _parse_date(end, "authorized_end_invalid")
        else:
            _berlin_datetime(start, "authorized_start_invalid")
            if end is not None:
                _berlin_datetime(end, "authorized_end_invalid")
        return AuthorizationProof(
            case_id=case_id,
            task_id=task_id,
            start=start,
            end=end,
            evidence_id=f"{self._guild_id}/{self._channel_id}/{message_id}",
            timestamp=parsed_timestamp.astimezone(UTC).isoformat(timespec="seconds"),
        )


def _event_matches(event: dict[str, Any], body: dict[str, Any]) -> bool:
    for key in ("id", "summary", "start", "end", "extendedProperties"):
        if event.get(key) != body.get(key):
            return False
    if event.get("description", "") != body.get("description", ""):
        return False
    current = sorted(
        str(item.get("email", "")).casefold() for item in event.get("attendees", [])
    )
    desired = sorted(str(item["email"]).casefold() for item in body["attendees"])
    return current == desired


def _verify_event(event: dict[str, Any], plan: DuePlan) -> str:
    if not _event_matches(event, plan.calendar_body):
        raise ExternalReadError("calendar_event_readback_mismatch")
    link = event.get("htmlLink")
    if not isinstance(link, str) or not link.startswith("https://"):
        raise ExternalReadError("calendar_event_link_invalid")
    return link


class CoopDueDateHandler:
    def __init__(
        self,
        *,
        calendar: CalendarProtocol,
        vikunja: VikunjaProtocol,
        authorization: AuthorizationProtocol,
        calendar_account_fingerprint: str,
        calendar_id_fingerprint: str,
    ) -> None:
        if not SHA256_RE.fullmatch(calendar_account_fingerprint):
            raise ContractError("calendar_account_fingerprint_invalid")
        if not SHA256_RE.fullmatch(calendar_id_fingerprint):
            raise ContractError("calendar_id_fingerprint_invalid")
        self.calendar = calendar
        self.vikunja = vikunja
        self.authorization = authorization
        self.calendar_account_fingerprint = calendar_account_fingerprint
        self.calendar_id_fingerprint = calendar_id_fingerprint

    def run(self, raw: dict[str, Any], *, dry_run: bool = False) -> RunResult:
        if dry_run:
            return _dry_run(raw)
        reference = raw.get("authorization")
        if not isinstance(reference, dict):
            raise ContractError("authorization_reference_required")
        proof = self.authorization.resolve(reference)
        plan = build_plan(raw, proof)
        try:
            calendar_contract = self.calendar.verify_credentials(
                self.calendar_account_fingerprint, self.calendar_id_fingerprint
            )
            if calendar_contract != {
                "calendar_id": "primary",
                "timezone": "Europe/Berlin",
            }:
                raise ExternalReadError("calendar_credential_contract_mismatch")
            self.vikunja.verify_credentials()
        except ExternalReadError as exc:
            return RunResult(
                status="FAILED",
                calendar="NOT_ATTEMPTED",
                vikunja="NOT_ATTEMPTED",
                calendar_action="NOT_ATTEMPTED",
                vikunja_action="NOT_ATTEMPTED",
                dedupe_key=plan.dedupe_key,
                reason=str(exc),
            )
        calendar_result = self._upsert_calendar(plan)
        if calendar_result.status != "SUCCESS":
            return calendar_result
        return self._update_vikunja(plan, calendar_result)

    def _upsert_calendar(self, plan: DuePlan) -> RunResult:
        action = "NOT_ATTEMPTED"
        try:
            try:
                existing = self.calendar.get(plan.event_id)
            except NotFoundError:
                existing = None
            if existing is None:
                action = "INSERT_ATTEMPTED"
                try:
                    self.calendar.insert(plan.event_id, plan.calendar_body)
                    action = "INSERTED"
                except CalendarConflict:
                    action = "INSERT_CONFLICT_RECONCILED"
                except ExternalWriteError:
                    action = "INSERT_RECONCILE_ATTEMPTED"
                    readback = self.calendar.get(plan.event_id)
                    link = _verify_event(readback, plan)
                    return self._calendar_success(plan, "INSERT_RECONCILED", link)
            elif _event_matches(existing, plan.calendar_body):
                action = "UNCHANGED"
            else:
                action = "UPDATE_ATTEMPTED"
                try:
                    self.calendar.update(plan.event_id, plan.calendar_body)
                    action = "UPDATED"
                except ExternalWriteError:
                    action = "UPDATE_RECONCILE_ATTEMPTED"
                    readback = self.calendar.get(plan.event_id)
                    link = _verify_event(readback, plan)
                    return self._calendar_success(plan, "UPDATE_RECONCILED", link)
            readback = self.calendar.get(plan.event_id)
            link = _verify_event(readback, plan)
            return self._calendar_success(plan, action, link)
        except ExternalReadError as exc:
            return RunResult(
                status="REVIEW",
                calendar="READBACK_MISMATCH",
                vikunja="NOT_ATTEMPTED",
                calendar_action=action,
                vikunja_action="NOT_ATTEMPTED",
                dedupe_key=plan.dedupe_key,
                event_id=plan.event_id,
                reason=str(exc),
            )
        except ExternalWriteError as exc:
            return RunResult(
                status="PARTIAL",
                calendar="WRITE_UNCERTAIN",
                vikunja="NOT_ATTEMPTED",
                calendar_action=action,
                vikunja_action="NOT_ATTEMPTED",
                dedupe_key=plan.dedupe_key,
                event_id=plan.event_id,
                reason=str(exc),
            )

    @staticmethod
    def _calendar_success(plan: DuePlan, action: str, link: str) -> RunResult:
        return RunResult(
            status="SUCCESS",
            calendar="VERIFIED",
            vikunja="NOT_ATTEMPTED",
            calendar_action=action,
            vikunja_action="NOT_ATTEMPTED",
            dedupe_key=plan.dedupe_key,
            event_id=plan.event_id,
            event_link=link,
        )

    def _update_vikunja(self, plan: DuePlan, calendar_result: RunResult) -> RunResult:
        action = "NOT_ATTEMPTED"
        try:
            before = self.vikunja.get_task(plan.task_id)
            if before.get("id") != plan.task_id:
                raise ExternalReadError("vikunja_task_binding_mismatch")
            if before.get("due_date") == plan.vikunja_due_date:
                action = "UNCHANGED"
            else:
                action = "UPDATE_ATTEMPTED"
                try:
                    self.vikunja.update_due(plan.task_id, plan.vikunja_due_date)
                    action = "UPDATED"
                except ExternalWriteError as write_error:
                    # A dispatch may have reached Vikunja. It is never reported NOT_ATTEMPTED.
                    try:
                        after_uncertain = self.vikunja.get_task(plan.task_id)
                    except ExternalReadError:
                        return self._vikunja_partial(
                            plan, calendar_result, action, write_error
                        )
                    if (
                        after_uncertain.get("id") == plan.task_id
                        and after_uncertain.get("due_date") == plan.vikunja_due_date
                    ):
                        action = "UPDATE_RECONCILED"
                    else:
                        return self._vikunja_partial(
                            plan, calendar_result, action, write_error
                        )
            after = self.vikunja.get_task(plan.task_id)
            if (
                after.get("id") != plan.task_id
                or after.get("due_date") != plan.vikunja_due_date
            ):
                raise ExternalReadError("vikunja_readback_mismatch")
        except ExternalReadError as exc:
            return RunResult(
                status="PARTIAL",
                calendar="VERIFIED",
                vikunja="READBACK_MISMATCH",
                calendar_action=calendar_result.calendar_action,
                vikunja_action=action,
                dedupe_key=plan.dedupe_key,
                event_id=plan.event_id,
                event_link=calendar_result.event_link,
                reason=str(exc),
            )
        return RunResult(
            status="SUCCESS",
            calendar="VERIFIED",
            vikunja="VERIFIED",
            calendar_action=calendar_result.calendar_action,
            vikunja_action=action,
            dedupe_key=plan.dedupe_key,
            event_id=plan.event_id,
            event_link=calendar_result.event_link,
        )

    @staticmethod
    def _vikunja_partial(
        plan: DuePlan,
        calendar_result: RunResult,
        action: str,
        error: ExternalWriteError,
    ) -> RunResult:
        return RunResult(
            status="PARTIAL",
            calendar="VERIFIED",
            vikunja="WRITE_UNCERTAIN",
            calendar_action=calendar_result.calendar_action,
            vikunja_action=action,
            dedupe_key=plan.dedupe_key,
            event_id=plan.event_id,
            event_link=calendar_result.event_link,
            reason=str(error),
        )


def _dry_run(raw: dict[str, Any]) -> RunResult:
    if not isinstance(raw, dict):
        raise ContractError("input_invalid")
    _required_text(raw, "case_id", "case_id_required")
    _required_text(raw, "start", "start_required")
    _required_text(raw, "summary", "summary_required")
    reference = raw.get("authorization")
    if not isinstance(reference, dict):
        raise ContractError("authorization_reference_required")
    return RunResult(
        status="DRY_RUN",
        calendar="NOT_ATTEMPTED",
        vikunja="NOT_ATTEMPTED",
        calendar_action="WOULD_UPSERT_AFTER_LIVE_AUTHORIZATION",
        vikunja_action="WOULD_UPDATE_AFTER_CREDENTIAL_POLICY_GATE",
        dedupe_key="<redacted>",
        payloads={
            "authorization": {"discord_reference": "<redacted>"},
            "calendar": {"calendarId": CALENDAR_ID, "body": "<redacted>"},
            "vikunja": {"task_id": "<trusted-mapping>", "due_date": "<redacted>"},
        },
    )


class OAuthTokenProvider:
    def __init__(self, client_id: str, client_secret: str, refresh_token: str) -> None:
        if not all((client_id, client_secret, refresh_token)):
            raise ContractError("google_oauth_configuration_missing")
        self._client_id = client_id
        self._client_secret = client_secret
        self._refresh_token = refresh_token
        self._access_token: str | None = None
        self._token_info_loader: Callable[[str], dict[str, Any]] = self._load_token_info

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

    @staticmethod
    def _load_token_info(token: str) -> dict[str, Any]:
        query = urllib.parse.urlencode({"access_token": token})
        request = urllib.request.Request(
            f"https://oauth2.googleapis.com/tokeninfo?{query}",
            headers={"Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                value = json.load(response)
        except (OSError, ValueError, urllib.error.HTTPError) as exc:
            raise ExternalReadError("google_tokeninfo_failed") from exc
        if not isinstance(value, dict):
            raise ExternalReadError("google_tokeninfo_invalid")
        return value

    def verify_grant(
        self, expected_identity_fingerprint: str, allowed_scopes: set[str]
    ) -> dict[str, str]:
        if not SHA256_RE.fullmatch(expected_identity_fingerprint):
            raise ContractError("google_account_fingerprint_invalid")
        metadata = self._token_info_loader(self.access_token())
        scope_value = metadata.get("scope")
        email = metadata.get("email")
        if not isinstance(scope_value, str) or not isinstance(email, str):
            raise ExternalReadError("google_grant_metadata_incomplete")
        granted = set(scope_value.split())
        if not (granted & GOOGLE_CALENDAR_WRITE_SCOPES):
            raise ExternalReadError("google_calendar_write_scope_missing")
        if not granted <= allowed_scopes:
            raise ExternalReadError("google_oauth_scope_not_approved")
        fingerprint = hashlib.sha256(email.strip().casefold().encode()).hexdigest()
        if fingerprint != expected_identity_fingerprint:
            raise ExternalReadError("google_account_identity_mismatch")
        return {
            "calendar_write": "verified",
            "account": "verified",
            "scopes": "verified",
        }


class GoogleCalendarClient:
    def __init__(
        self,
        token_provider: OAuthTokenProvider,
        allowed_scopes: set[str],
    ) -> None:
        self._tokens = token_provider
        self._allowed_scopes = allowed_scopes

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        write: bool = False,
    ) -> dict[str, Any]:
        request = urllib.request.Request(
            f"https://www.googleapis.com/calendar/v3/{path.lstrip('/')}",
            data=json.dumps(body, separators=(",", ":")).encode()
            if body is not None
            else None,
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
        except urllib.error.HTTPError as exc:
            if exc.code == 404 and not write:
                raise NotFoundError("calendar_event_not_found") from exc
            if exc.code == 409 and write:
                raise CalendarConflict("calendar_event_conflict") from exc
            error = ExternalWriteError if write else ExternalReadError
            raise error(
                f"google_calendar_{'write' if write else 'read'}_failed"
            ) from exc
        except (OSError, ValueError) as exc:
            error = ExternalWriteError if write else ExternalReadError
            raise error(
                f"google_calendar_{'write' if write else 'read'}_failed"
            ) from exc
        if not isinstance(value, dict):
            error = ExternalWriteError if write else ExternalReadError
            raise error("google_calendar_response_invalid")
        return value

    def verify_credentials(
        self, expected_account_fingerprint: str, expected_calendar_fingerprint: str
    ) -> dict[str, str]:
        self._tokens.verify_grant(expected_account_fingerprint, self._allowed_scopes)
        value = self._request("GET", "users/me/calendarList/primary")
        calendar_id = value.get("id")
        timezone = value.get("timeZone")
        if not isinstance(calendar_id, str) or not isinstance(timezone, str):
            raise ExternalReadError("primary_calendar_metadata_invalid")
        fingerprint = hashlib.sha256(
            calendar_id.strip().casefold().encode()
        ).hexdigest()
        if fingerprint != expected_calendar_fingerprint:
            raise ExternalReadError("primary_calendar_identity_mismatch")
        if timezone != "Europe/Berlin":
            raise ExternalReadError("primary_calendar_timezone_mismatch")
        return {"calendar_id": CALENDAR_ID, "timezone": timezone}

    def insert(self, event_id: str, body: dict[str, Any]) -> dict[str, Any]:
        if body.get("id") != event_id:
            raise ContractError("calendar_event_id_body_mismatch")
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
    def __init__(
        self,
        base_url: str,
        read_token: str,
        update_token: str,
        *,
        token_mode: str = "separate_narrow",
        full_access_approval_id: str | None = None,
        expected_identity_fingerprint: str | None = None,
        expected_url_fingerprint: str | None = None,
    ) -> None:
        parsed = urllib.parse.urlsplit(base_url.rstrip("/"))
        if parsed.scheme != "https" and parsed.hostname not in {
            "127.0.0.1",
            "localhost",
            "::1",
        }:
            raise ContractError("vikunja_url_must_use_https")
        if (
            not parsed.netloc
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
            or not read_token
            or not update_token
        ):
            raise ContractError("vikunja_configuration_missing")
        if token_mode not in VIKUNJA_TOKEN_MODES:
            raise ContractError("vikunja_token_mode_invalid")
        if token_mode == "approved_full_access" and (
            full_access_approval_id != VIKUNJA_FULL_ACCESS_APPROVAL_ID
        ):
            raise ContractError("vikunja_full_access_approval_required")
        if token_mode == "separate_narrow" and read_token == update_token:
            raise ContractError("vikunja_tokens_must_be_distinct")
        self._base_url = base_url.rstrip("/")
        self._read_token = read_token
        self._update_token = update_token
        self._token_mode = token_mode
        self._expected_identity_fingerprint = expected_identity_fingerprint
        self._expected_url_fingerprint = expected_url_fingerprint

    def _request(
        self,
        method: str,
        path: str,
        token: str,
        *,
        body: dict[str, Any] | None = None,
        write: bool = False,
    ) -> dict[str, Any]:
        task_match = re.fullmatch(r"tasks/([1-9][0-9]*)", path)
        metadata_read = (
            method == "GET"
            and path in {"user", "routes"}
            and body is None
            and not write
            and token in {self._read_token, self._update_token}
        )
        task_read = (
            method == "GET"
            and task_match is not None
            and body is None
            and not write
            and token == self._read_token
        )
        due_update = (
            method == "POST"
            and task_match is not None
            and isinstance(body, dict)
            and set(body) == {"due_date"}
            and isinstance(body.get("due_date"), str)
            and bool(body["due_date"])
            and write
            and token == self._update_token
        )
        if not (metadata_read or task_read or due_update):
            raise ContractError("vikunja_operation_forbidden")
        request = urllib.request.Request(
            f"{self._base_url}/api/v1/{path.lstrip('/')}",
            data=json.dumps(body, separators=(",", ":")).encode()
            if body is not None
            else None,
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

    def _verify_pins(self) -> None:
        if not SHA256_RE.fullmatch(self._expected_identity_fingerprint or ""):
            raise ContractError("vikunja_identity_fingerprint_invalid")
        if not SHA256_RE.fullmatch(self._expected_url_fingerprint or ""):
            raise ContractError("vikunja_url_fingerprint_invalid")
        actual_url_fingerprint = hashlib.sha256(self._base_url.encode()).hexdigest()
        if actual_url_fingerprint != self._expected_url_fingerprint:
            raise ExternalReadError("vikunja_url_identity_mismatch")

    def _verify_user(self, token: str) -> None:
        user = self._request("GET", "user", token)
        user_id = user.get("id")
        if not isinstance(user_id, int) or isinstance(user_id, bool) or user_id <= 0:
            raise ExternalReadError("vikunja_user_identity_invalid")
        identity_fingerprint = hashlib.sha256(str(user_id).encode()).hexdigest()
        if identity_fingerprint != self._expected_identity_fingerprint:
            raise ExternalReadError("vikunja_user_identity_mismatch")

    @staticmethod
    def _verify_routes(catalog: dict[str, Any], permission: str) -> None:
        tasks = catalog.get("tasks")
        if not isinstance(tasks, dict) or permission not in tasks:
            raise ExternalReadError(f"vikunja_tasks_{permission}_route_unavailable")

    def verify_credentials(self) -> dict[str, str]:
        self._verify_pins()
        self._verify_user(self._read_token)
        if self._token_mode == "approved_full_access":
            catalog = self._request("GET", "routes", self._read_token)
            self._verify_routes(catalog, "read_all")
            self._verify_routes(catalog, "update")
            return {
                "mode": self._token_mode,
                "approval": VIKUNJA_FULL_ACCESS_APPROVAL_ID,
                "identity": "verified",
                "url": "verified",
                "least_privilege": "not_claimed",
            }

        self._verify_user(self._update_token)
        read_catalog = self._request("GET", "routes", self._read_token)
        update_catalog = self._request("GET", "routes", self._update_token)
        self._verify_routes(read_catalog, "read_all")
        self._verify_routes(update_catalog, "update")
        return {
            "mode": self._token_mode,
            "approval": "not-required",
            "identity": "verified",
            "url": "verified",
            "least_privilege": "operator-provisioned-not-provider-attested",
        }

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


def _load_secret_json(path: Path) -> dict[str, Any]:
    if stat.S_IMODE(path.stat().st_mode) != 0o600:
        raise ContractError("secret_file_mode_must_be_0600")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ContractError("secret_json_invalid")
    return value


def _load_env_file(path: Path) -> None:
    if stat.S_IMODE(path.stat().st_mode) != 0o600:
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


def _calendar_from_env() -> tuple[GoogleCalendarClient, str, str]:
    scopes = {item for item in _required_env("GOOGLE_APPROVED_SCOPES").split() if item}
    tokens = OAuthTokenProvider(
        _required_env("GOOGLE_CALENDAR_CLIENT_ID"),
        _required_env("GOOGLE_CALENDAR_CLIENT_SECRET"),
        _required_env("GOOGLE_CALENDAR_REFRESH_TOKEN"),
    )
    return (
        GoogleCalendarClient(tokens, scopes),
        _required_env("GOOGLE_ACCOUNT_SHA256"),
        _required_env("GOOGLE_CALENDAR_ID_SHA256"),
    )


def _vikunja_from_env() -> VikunjaClient:
    mode = _required_env("VIKUNJA_TOKEN_MODE")
    common = {
        "expected_identity_fingerprint": _required_env("VIKUNJA_IDENTITY_SHA256"),
        "expected_url_fingerprint": _required_env("VIKUNJA_URL_SHA256"),
    }
    if mode == "approved_full_access":
        token = _required_env("VIKUNJA_FULL_ACCESS_TOKEN")
        return VikunjaClient(
            _required_env("VIKUNJA_URL"),
            token,
            token,
            token_mode=mode,
            full_access_approval_id=_required_env("VIKUNJA_FULL_ACCESS_APPROVAL_ID"),
            **common,
        )
    if mode == "separate_narrow":
        return VikunjaClient(
            _required_env("VIKUNJA_URL"),
            _required_env("VIKUNJA_TASK_READ_TOKEN"),
            _required_env("VIKUNJA_TASK_UPDATE_TOKEN"),
            token_mode=mode,
            **common,
        )
    raise ContractError("vikunja_token_mode_invalid")


def _execute_clients_from_env() -> tuple[
    GoogleCalendarClient, VikunjaClient, DiscordAuthorizationResolver, str, str
]:
    calendar, account_fingerprint, calendar_fingerprint = _calendar_from_env()
    case_tasks_raw = _load_secret_json(Path(_required_env("COOP_CASE_TASK_MAP_FILE")))
    case_tasks: dict[str, int] = {}
    for key, value in case_tasks_raw.items():
        if (
            not isinstance(key, str)
            or not isinstance(value, int)
            or isinstance(value, bool)
        ):
            raise ContractError("case_task_mapping_invalid")
        case_tasks[key] = value
    authorization = DiscordAuthorizationResolver(
        bot_token=_required_env("DISCORD_BOT_TOKEN"),
        expected_guild_id=_required_env("DISCORD_GUILD_ID"),
        expected_channel_id=_required_env("DISCORD_AUTHORIZATION_CHANNEL_ID"),
        expected_user_id=_required_env("DISCORD_SASCHA_USER_ID"),
        case_tasks=case_tasks,
    )
    vikunja = _vikunja_from_env()
    return calendar, vikunja, authorization, account_fingerprint, calendar_fingerprint


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path)
    parser.add_argument("--env-file", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--preflight", action="store_true")
    mode.add_argument("--execute", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.env_file:
            _load_env_file(args.env_file)
        if args.input is None and not args.preflight:
            raise ContractError("input_required")
        raw = json.loads(args.input.read_text(encoding="utf-8")) if args.input else {}
        if args.dry_run:
            result = _dry_run(raw)
        elif args.preflight:
            calendar, account_fingerprint, calendar_fingerprint = _calendar_from_env()
            contract = calendar.verify_credentials(
                account_fingerprint, calendar_fingerprint
            )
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
            (
                calendar,
                vikunja,
                authorization,
                account_fingerprint,
                calendar_fingerprint,
            ) = _execute_clients_from_env()
            result = CoopDueDateHandler(
                calendar=calendar,
                vikunja=vikunja,
                authorization=authorization,
                calendar_account_fingerprint=account_fingerprint,
                calendar_id_fingerprint=calendar_fingerprint,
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
