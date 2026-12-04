from __future__ import annotations

import copy
import importlib.util
import json
import sys
import threading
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


class FakeAuthorization:
    def __init__(self) -> None:
        self.calls = 0
        self.proof = MODULE.AuthorizationProof(
            case_id="coop-case-123",
            task_id=42,
            start="2026-11-02T14:15:00",
            end=None,
            evidence_id="123/456/789",
            timestamp="2026-12-04T06:00:00+00:00",
        )

    def resolve(self, reference: dict[str, Any]) -> Any:
        self.calls += 1
        return self.proof


class FakeCalendar:
    def __init__(self) -> None:
        self.events: dict[str, dict[str, Any]] = {}
        self.insert_calls = 0
        self.update_calls = 0
        self.get_calls = 0
        self.verify_calls = 0
        self.mutate_readback: Any = None
        self.lost_ack = False
        self.barrier: threading.Barrier | None = None
        self.lock = threading.Lock()

    def verify_credentials(
        self, expected_account_fingerprint: str, expected_calendar_fingerprint: str
    ) -> dict[str, str]:
        self.verify_calls += 1
        return {"calendar_id": "primary", "timezone": "Europe/Berlin"}

    def insert(self, event_id: str, body: dict[str, Any]) -> dict[str, Any]:
        self.insert_calls += 1
        if self.barrier:
            self.barrier.wait(timeout=2)
        with self.lock:
            if event_id in self.events:
                raise MODULE.CalendarConflict("calendar_event_conflict")
            event = copy.deepcopy(body)
            event.update(
                {"id": event_id, "htmlLink": f"https://calendar.invalid/{event_id}"}
            )
            self.events[event_id] = event
        if self.lost_ack:
            raise MODULE.ExternalWriteError("calendar_insert_uncertain")
        return copy.deepcopy(event)

    def update(self, event_id: str, body: dict[str, Any]) -> dict[str, Any]:
        self.update_calls += 1
        event = copy.deepcopy(body)
        event.update(
            {"id": event_id, "htmlLink": f"https://calendar.invalid/{event_id}"}
        )
        self.events[event_id] = event
        return copy.deepcopy(event)

    def get(self, event_id: str) -> dict[str, Any]:
        self.get_calls += 1
        if event_id not in self.events:
            raise MODULE.NotFoundError("calendar_event_not_found")
        event = copy.deepcopy(self.events[event_id])
        if self.mutate_readback:
            self.mutate_readback(event)
        return event


class FakeVikunja:
    def __init__(self) -> None:
        self.task: dict[str, Any] = {"id": 42, "due_date": None}
        self.update_calls = 0
        self.verify_calls = 0
        self.fail_update = False
        self.lost_ack = False

    def verify_credentials(self) -> dict[str, str]:
        self.verify_calls += 1
        return {"read": "tasks:read", "update": "tasks:update"}

    def get_task(self, task_id: int) -> dict[str, Any]:
        assert task_id == self.task["id"]
        return copy.deepcopy(self.task)

    def update_due(self, task_id: int, due_date: str) -> dict[str, Any]:
        self.update_calls += 1
        if self.fail_update:
            raise MODULE.ExternalWriteError("vikunja_update_failed")
        self.task["due_date"] = due_date
        if self.lost_ack:
            raise MODULE.ExternalWriteError("vikunja_update_uncertain")
        return copy.deepcopy(self.task)


def request(
    start: str = "2026-11-02T14:15:00", *, end: str | None = None
) -> dict[str, Any]:
    value: dict[str, Any] = {
        "case_id": "coop-case-123",
        "authorization": {
            "guild_id": "123",
            "channel_id": "456",
            "message_id": "789",
        },
        "summary": "Coop-Abgabe Example Brand",
        "description": "Interne Notiz mit vertraulichem Inhalt",
        "start": start,
        "attendees": [],
    }
    if end is not None:
        value["end"] = end
    return value


def handler(
    calendar: FakeCalendar | None = None,
    vikunja: FakeVikunja | None = None,
    authorization: FakeAuthorization | None = None,
) -> Any:
    return MODULE.CoopDueDateHandler(
        calendar=calendar or FakeCalendar(),
        vikunja=vikunja or FakeVikunja(),
        authorization=authorization or FakeAuthorization(),
        calendar_account_fingerprint="a" * 64,
        calendar_id_fingerprint="b" * 64,
    )


def test_discord_resolver_accepts_only_immutable_canonical_bound_command() -> None:
    message = {
        "id": "789",
        "guild_id": "123",
        "channel_id": "456",
        "author": {"id": "999"},
        "timestamp": "2026-12-04T06:00:00+00:00",
        "edited_timestamp": None,
        "content": "/coop-termin case=coop-case-123 start=2026-11-02T14:15:00",
    }
    resolver = MODULE.DiscordAuthorizationResolver(
        bot_token="secret",
        expected_guild_id="123",
        expected_channel_id="456",
        expected_user_id="999",
        case_tasks={"coop-case-123": 42},
        fetch_message=lambda channel, message_id: message,
    )

    proof = resolver.resolve(request()["authorization"])

    assert proof.case_id == "coop-case-123"
    assert proof.task_id == 42
    assert proof.start == "2026-11-02T14:15:00"


@pytest.mark.parametrize(
    ("mutation", "reason"),
    [
        (lambda m: m["author"].update(id="998"), "discord_actor_mismatch"),
        (lambda m: m.update(channel_id="455"), "discord_channel_mismatch"),
        (lambda m: m.update(guild_id="122"), "discord_guild_mismatch"),
        (
            lambda m: m.update(edited_timestamp="2026-12-04T06:01:00+00:00"),
            "discord_message_edited",
        ),
        (
            lambda m: m.update(content="Bitte irgendwann nächste Woche"),
            "canonical_command_required",
        ),
    ],
)
def test_discord_resolver_fails_closed_for_untrusted_message(
    mutation: Any, reason: str
) -> None:
    message = {
        "id": "789",
        "guild_id": "123",
        "channel_id": "456",
        "author": {"id": "999"},
        "timestamp": "2026-12-04T06:00:00+00:00",
        "edited_timestamp": None,
        "content": "/coop-termin case=coop-case-123 start=2026-11-02T14:15:00",
    }
    mutation(message)
    resolver = MODULE.DiscordAuthorizationResolver(
        bot_token="secret",
        expected_guild_id="123",
        expected_channel_id="456",
        expected_user_id="999",
        case_tasks={"coop-case-123": 42},
        fetch_message=lambda channel, message_id: message,
    )
    with pytest.raises(MODULE.ContractError, match=reason):
        resolver.resolve(request()["authorization"])


def test_discord_message_not_found_fails_closed() -> None:
    def missing(channel: str, message_id: str) -> dict[str, Any]:
        raise MODULE.NotFoundError("discord_message_not_found")

    resolver = MODULE.DiscordAuthorizationResolver(
        bot_token="secret",
        expected_guild_id="123",
        expected_channel_id="456",
        expected_user_id="999",
        case_tasks={"coop-case-123": 42},
        fetch_message=missing,
    )
    with pytest.raises(MODULE.ContractError, match="discord_message_not_found"):
        resolver.resolve(request()["authorization"])


def test_payload_case_date_and_end_must_match_trusted_proof() -> None:
    auth = FakeAuthorization()
    for key, value, reason in [
        ("case_id", "other", "authorization_case_mismatch"),
        ("start", "2026-11-03", "authorization_start_mismatch"),
        ("end", "2026-11-04", "authorization_end_mismatch"),
    ]:
        raw = request()
        raw[key] = value
        with pytest.raises(MODULE.ContractError, match=reason):
            handler(authorization=auth).run(raw)


def test_payload_cannot_supply_or_override_vikunja_task_id() -> None:
    raw = request()
    raw["vikunja_task_id"] = 77
    with pytest.raises(MODULE.ContractError, match="vikunja_task_id_payload_forbidden"):
        handler().run(raw)


def test_replayed_message_cannot_authorize_conflicting_payload() -> None:
    auth = FakeAuthorization()
    assert handler(authorization=auth).run(request()).status == "SUCCESS"
    with pytest.raises(MODULE.ContractError, match="authorization_start_mismatch"):
        handler(authorization=auth).run(request("2026-12-01"))


def test_date_only_is_true_all_day_and_vikunja_uses_berlin_end_of_day() -> None:
    proof = MODULE.AuthorizationProof("coop-case-123", 42, "2026-10-25", None, "e", "t")
    plan = MODULE.build_plan(request("2026-10-25"), proof)
    assert plan.calendar_body["start"] == {"date": "2026-10-25"}
    assert plan.calendar_body["end"] == {"date": "2026-10-26"}
    assert plan.vikunja_due_date == "2026-10-25T22:59:59Z"


def test_datetime_without_end_creates_thirty_minute_marker() -> None:
    plan = MODULE.build_plan(request(), FakeAuthorization().proof)
    assert plan.calendar_body["start"]["dateTime"] == "2026-11-02T14:15:00+01:00"
    assert plan.calendar_body["end"]["dateTime"] == "2026-11-02T14:45:00+01:00"


def test_explicit_end_before_start_during_fall_fold_is_rejected_by_instant() -> None:
    start = "2026-10-25T02:30:00+01:00"
    end = "2026-10-25T02:45:00+02:00"
    proof = MODULE.AuthorizationProof("coop-case-123", 42, start, end, "e", "t")

    with pytest.raises(MODULE.ContractError, match="end_must_be_after_start"):
        MODULE.build_plan(request(start, end=end), proof)


def test_explicit_end_after_start_during_fall_fold_is_accepted_by_instant() -> None:
    start = "2026-10-25T02:30:00+02:00"
    end = "2026-10-25T02:15:00+01:00"
    proof = MODULE.AuthorizationProof("coop-case-123", 42, start, end, "e", "t")

    plan = MODULE.build_plan(request(start, end=end), proof)

    assert plan.calendar_body["start"]["dateTime"] == start
    assert plan.calendar_body["end"]["dateTime"] == end


def test_thirty_minute_marker_crosses_spring_gap_by_utc_instant() -> None:
    start = "2026-03-29T01:45:00+01:00"
    proof = MODULE.AuthorizationProof("coop-case-123", 42, start, None, "e", "t")

    plan = MODULE.build_plan(request(start), proof)

    assert plan.calendar_body["end"]["dateTime"] == "2026-03-29T03:15:00+02:00"


@pytest.mark.parametrize(
    "value",
    [
        "2026-03-29T02:15:00",
        "2026-03-29T02:15:00+01:00",
        "2026-03-29T02:15:00+02:00",
    ],
)
def test_nonexistent_spring_gap_input_fails_closed(value: str) -> None:
    proof = MODULE.AuthorizationProof("coop-case-123", 42, value, None, "e", "t")

    with pytest.raises(
        MODULE.ContractError, match="start_invalid_nonexistent_berlin_time"
    ):
        MODULE.build_plan(request(value), proof)


def test_nonexistent_spring_gap_end_fails_closed() -> None:
    start = "2026-03-29T01:45:00+01:00"
    end = "2026-03-29T02:15:00+01:00"
    proof = MODULE.AuthorizationProof("coop-case-123", 42, start, end, "e", "t")

    with pytest.raises(
        MODULE.ContractError, match="end_invalid_nonexistent_berlin_time"
    ):
        MODULE.build_plan(request(start, end=end), proof)


def test_ambiguous_fall_fold_input_requires_explicit_offset() -> None:
    start = "2026-10-25T02:30:00"
    proof = MODULE.AuthorizationProof("coop-case-123", 42, start, None, "e", "t")

    with pytest.raises(
        MODULE.ContractError,
        match="start_invalid_ambiguous_berlin_time_requires_offset",
    ):
        MODULE.build_plan(request(start), proof)


def test_ambiguous_fall_fold_end_requires_explicit_offset() -> None:
    start = "2026-10-25T01:45:00+02:00"
    end = "2026-10-25T02:15:00"
    proof = MODULE.AuthorizationProof("coop-case-123", 42, start, end, "e", "t")

    with pytest.raises(
        MODULE.ContractError, match="end_invalid_ambiguous_berlin_time_requires_offset"
    ):
        MODULE.build_plan(request(start, end=end), proof)


@pytest.mark.parametrize(
    ("start", "expected_end"),
    [
        ("2026-10-25T02:30:00+02:00", "2026-10-25T02:00:00+01:00"),
        ("2026-10-25T02:30:00+01:00", "2026-10-25T03:00:00+01:00"),
    ],
)
def test_explicit_fold_offsets_select_distinct_instants(
    start: str, expected_end: str
) -> None:
    proof = MODULE.AuthorizationProof("coop-case-123", 42, start, None, "e", "t")

    plan = MODULE.build_plan(request(start), proof)

    assert plan.calendar_body["start"]["dateTime"] == start
    assert plan.calendar_body["end"]["dateTime"] == expected_end


def test_deterministic_google_event_id_uses_supported_alphabet_and_stable_binding() -> (
    None
):
    first = MODULE.build_plan(request(), FakeAuthorization().proof)
    second = MODULE.build_plan(request(), FakeAuthorization().proof)
    assert first.event_id == second.event_id
    assert 5 <= len(first.event_id) <= 1024
    assert set(first.event_id) <= set("abcdefghijklmnopqrstuvwxyz0123456789")
    assert not (set(first.event_id) - set("abcdefghijklmnopqrstuv0123456789"))


def test_parallel_runs_conflict_get_verify_and_create_exactly_one_event() -> None:
    calendar = FakeCalendar()
    calendar.barrier = threading.Barrier(2)
    vikunja = FakeVikunja()
    results: list[Any] = []

    def run() -> None:
        results.append(handler(calendar, vikunja).run(request()))

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=3)

    assert [result.status for result in results] == ["SUCCESS", "SUCCESS"]
    assert len(calendar.events) == 1
    assert calendar.insert_calls == 2
    assert calendar.get_calls >= 2


def test_calendar_lost_ack_is_reconciled_by_deterministic_get() -> None:
    calendar = FakeCalendar()
    calendar.lost_ack = True
    result = handler(calendar).run(request())
    assert result.status == "SUCCESS"
    assert result.calendar_action == "INSERT_RECONCILED"
    assert len(calendar.events) == 1
    assert calendar.get_calls >= 1


def test_events_get_mismatch_returns_review_and_skips_vikunja_write() -> None:
    calendar = FakeCalendar()
    calendar.mutate_readback = lambda event: event["start"].update(
        {"dateTime": "2026-11-02T15:15:00+01:00"}
    )
    vikunja = FakeVikunja()
    result = handler(calendar, vikunja).run(request())
    assert result.status == "REVIEW"
    assert result.calendar == "READBACK_MISMATCH"
    assert vikunja.update_calls == 0


def test_vikunja_lost_ack_is_read_back_as_reconciled_success() -> None:
    vikunja = FakeVikunja()
    vikunja.lost_ack = True
    result = handler(vikunja=vikunja).run(request())
    assert result.status == "SUCCESS"
    assert result.vikunja == "VERIFIED"
    assert result.vikunja_action == "UPDATE_RECONCILED"


def test_vikunja_uncertain_write_without_target_readback_is_partial_not_not_attempted() -> (
    None
):
    vikunja = FakeVikunja()
    vikunja.fail_update = True
    result = handler(vikunja=vikunja).run(request())
    assert result.status == "PARTIAL"
    assert result.vikunja == "WRITE_UNCERTAIN"
    assert result.vikunja_action == "UPDATE_ATTEMPTED"


def test_identical_vikunja_tokens_fail_closed_without_exposing_values() -> None:
    with pytest.raises(
        MODULE.ContractError, match="vikunja_tokens_must_be_distinct"
    ) as error:
        MODULE.VikunjaClient("https://vikunja.invalid", "same-secret", "same-secret")
    assert "same-secret" not in str(error.value)


def test_vikunja_routes_catalog_is_not_misrepresented_as_granted_scope_proof() -> None:
    client = MODULE.VikunjaClient("https://vikunja.invalid", "read", "update")
    client._request = lambda *args, **kwargs: {
        "tasks": {
            "read_all": {"path": "/tasks/{id}", "method": "GET"},
            "update": {"path": "/tasks/{id}", "method": "POST"},
        }
    }
    with pytest.raises(
        MODULE.ExternalReadError, match="vikunja_granted_scopes_not_provider_verifiable"
    ):
        client.verify_credentials()


def test_credential_gate_runs_before_any_write() -> None:
    class BlockedVikunja(FakeVikunja):
        def verify_credentials(self) -> dict[str, str]:
            raise MODULE.ExternalReadError("scope_proof_blocked")

    calendar = FakeCalendar()
    vikunja = BlockedVikunja()
    result = handler(calendar, vikunja).run(request())
    assert result.status == "FAILED"
    assert calendar.insert_calls == vikunja.update_calls == 0


def test_google_token_scope_and_identity_are_provider_verified() -> None:
    provider = MODULE.OAuthTokenProvider("client", "secret", "refresh")
    provider._access_token = "access"
    provider._token_info_loader = lambda token: {
        "scope": "https://www.googleapis.com/auth/calendar https://www.googleapis.com/auth/gmail.readonly",
        "email": "sascha@example.invalid",
    }
    metadata = provider.verify_grant(
        hashlib_sha256("sascha@example.invalid"),
        {
            "https://www.googleapis.com/auth/calendar",
            "https://www.googleapis.com/auth/gmail.readonly",
        },
    )
    assert metadata["calendar_write"] == "verified"


def test_google_scope_gate_rejects_missing_calendar_write_or_wrong_identity() -> None:
    provider = MODULE.OAuthTokenProvider("client", "secret", "refresh")
    provider._access_token = "access"
    provider._token_info_loader = lambda token: {
        "scope": "https://www.googleapis.com/auth/calendar.readonly",
        "email": "other@example.invalid",
    }
    with pytest.raises(MODULE.ExternalReadError):
        provider.verify_grant("a" * 64, {"https://www.googleapis.com/auth/calendar"})


def test_dry_run_has_no_network_or_writes_and_redacts_sensitive_fields() -> None:
    calendar = FakeCalendar()
    vikunja = FakeVikunja()
    authorization = FakeAuthorization()
    result = handler(calendar, vikunja, authorization).run(request(), dry_run=True)
    rendered = json.dumps(result.to_dict(), sort_keys=True)
    assert result.status == "DRY_RUN"
    assert calendar.verify_calls == calendar.insert_calls == 0
    assert vikunja.verify_calls == vikunja.update_calls == 0
    assert authorization.calls == 0
    assert "coop-case-123" not in rendered
    assert "Example Brand" not in rendered
    assert "<redacted>" in rendered


def hashlib_sha256(value: str) -> str:
    import hashlib

    return hashlib.sha256(value.strip().casefold().encode()).hexdigest()
