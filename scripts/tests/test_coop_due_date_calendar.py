from __future__ import annotations

import copy
import http.server
import importlib.util
import json
import ssl
import stat
import subprocess
import sys
import threading
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Self

import pytest

ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = ROOT / "scripts" / "coop_due_date_calendar.py"
SPEC = importlib.util.spec_from_file_location("coop_due_date_calendar", MODULE_PATH)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


class RedirectTestServer(http.server.ThreadingHTTPServer):
    requests: list[dict[str, Any]]
    response_status: int
    response_location: str | None
    response_body: bytes


class RedirectTestHandler(http.server.BaseHTTPRequestHandler):
    def _respond(self) -> None:
        server = self.server
        assert isinstance(server, RedirectTestServer)
        length = int(self.headers.get("Content-Length", "0"))
        server.requests.append(
            {
                "method": self.command,
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "body": self.rfile.read(length),
            }
        )
        self.send_response(server.response_status)
        if server.response_location is not None:
            self.send_header("Location", server.response_location)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(server.response_body)

    do_GET = _respond
    do_POST = _respond
    do_PUT = _respond

    def log_message(self, format: str, *args: object) -> None:
        return None


@contextmanager
def redirect_server(
    *,
    status: int = 200,
    location: str | None = None,
    tls_context: ssl.SSLContext | None = None,
) -> Any:
    server = RedirectTestServer(("127.0.0.1", 0), RedirectTestHandler)
    server.requests = []
    server.response_status = status
    server.response_location = location
    server.response_body = b'{"ok":true}'
    if tls_context is not None:
        server.socket = tls_context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


def server_url(server: RedirectTestServer, *, https: bool = False) -> str:
    scheme = "https" if https else "http"
    return f"{scheme}://localhost:{server.server_port}"


def local_tls_context(tmp_path: Path) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    cert = tmp_path / "localhost.crt"
    key = tmp_path / "localhost.key"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
    )
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(cert, key)
    return server_context, ssl.create_default_context(cafile=cert)


@pytest.mark.parametrize(
    ("status", "location_kind"),
    [
        (301, "cross_host"),
        (302, "same_host_alternate_path"),
        (303, "relative"),
        (307, "cross_host"),
        (308, "cross_host"),
    ],
)
def test_sensitive_transport_rejects_redirect_without_followup(
    status: int, location_kind: str
) -> None:
    with redirect_server() as target, redirect_server(status=status) as origin:
        if location_kind == "cross_host":
            origin.response_location = f"{server_url(target)}/credential-capture"
        elif location_kind == "same_host_alternate_path":
            origin.response_location = f"{server_url(origin)}/alternate"
        else:
            origin.response_location = "/relative"
        request = urllib.request.Request(
            f"{server_url(origin)}/allowed",
            headers={"Authorization": "Bot discord-secret"},
        )

        with pytest.raises(MODULE.urllib.error.HTTPError) as error:
            MODULE._urlopen_no_redirect(request, timeout=30)

    assert error.value.code == status
    assert str(error.value) == f"HTTP Error {status}: redirect response rejected"
    assert len(origin.requests) == 1
    assert origin.requests[0]["authorization"] == "Bot discord-secret"
    assert target.requests == []


def test_sensitive_transport_rejects_https_to_http_downgrade_without_followup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tls_context, client_context = local_tls_context(tmp_path)
    monkeypatch.setattr(
        MODULE,
        "_NO_REDIRECT_OPENER",
        urllib.request.build_opener(
            MODULE._RejectRedirectProcessor(),
            urllib.request.HTTPSHandler(context=client_context),
        ),
    )
    with (
        redirect_server() as target,
        redirect_server(
            status=300,
            location=f"{server_url(target)}/credential-capture?secret=must-not-leak",
            tls_context=tls_context,
        ) as origin,
    ):
        request = urllib.request.Request(
            f"{server_url(origin, https=True)}/allowed",
            headers={"Authorization": "Bearer google-secret"},
        )

        with pytest.raises(MODULE.urllib.error.HTTPError) as error:
            MODULE._urlopen_no_redirect(request, timeout=30)

    assert error.value.code == 300
    assert "secret=must-not-leak" not in str(error.value)
    assert len(origin.requests) == 1
    assert origin.requests[0]["authorization"] == "Bearer google-secret"
    assert target.requests == []


@pytest.mark.parametrize(("status", "method"), [(307, "POST"), (308, "PUT")])
def test_sensitive_transport_never_replays_body_on_307_or_308(
    status: int, method: str
) -> None:
    with (
        redirect_server() as target,
        redirect_server(
            status=status, location=f"{server_url(target)}/credential-capture"
        ) as origin,
    ):
        request = urllib.request.Request(
            f"{server_url(origin)}/allowed",
            data=b'{"sensitive":"body"}',
            method=method,
            headers={"Authorization": "Bearer vikunja-secret"},
        )

        with pytest.raises(MODULE.urllib.error.HTTPError):
            MODULE._urlopen_no_redirect(request, timeout=30)

    assert origin.requests == [
        {
            "method": method,
            "path": "/allowed",
            "authorization": "Bearer vikunja-secret",
            "body": b'{"sensitive":"body"}',
        }
    ]
    assert target.requests == []


def test_sensitive_transport_preserves_normal_200_response() -> None:
    with redirect_server() as origin:
        request = urllib.request.Request(
            f"{server_url(origin)}/allowed",
            headers={"Authorization": "Bearer google-secret"},
        )
        with MODULE._urlopen_no_redirect(request, timeout=30) as response:
            assert json.load(response) == {"ok": True}

    assert len(origin.requests) == 1


def test_google_sensitive_requests_all_use_central_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[urllib.request.Request] = []

    class Response:
        def __init__(self, value: dict[str, Any]) -> None:
            self.value = value

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self, *args: Any) -> bytes:
            return json.dumps(self.value).encode()

    def transport(req: urllib.request.Request, *, timeout: int) -> Response:
        assert timeout == 30
        calls.append(req)
        if req.full_url == "https://oauth2.googleapis.com/token":
            return Response({"access_token": "google-access"})
        if req.full_url.startswith("https://oauth2.googleapis.com/tokeninfo?"):
            return Response({"scope": "calendar", "email": "owner@example.invalid"})
        if req.full_url.endswith("/calendar/v3/calendars/primary/events/event-id"):
            return Response({"id": "event-id"})
        raise AssertionError(f"unexpected URL: {req.full_url}")

    monkeypatch.setattr(MODULE, "_urlopen_no_redirect", transport)
    provider = MODULE.OAuthTokenProvider("client-id", "client-secret", "refresh-secret")
    assert provider.access_token() == "google-access"
    assert (
        provider._load_token_info("google-access")["email"] == "owner@example.invalid"
    )
    calendar = MODULE.GoogleCalendarClient(provider, set())
    assert calendar.get("event-id") == {"id": "event-id"}

    assert len(calls) == 3
    assert calls[0].get_method() == "POST"
    assert isinstance(calls[0].data, bytes)
    assert b"client_secret=client-secret" in calls[0].data
    assert "access_token=google-access" in calls[1].full_url
    assert calls[2].get_header("Authorization") == "Bearer google-access"


def test_handler_has_no_redirect_capable_urlopen_callsite() -> None:
    source = MODULE_PATH.read_text()
    assert "urllib.request.urlopen(" not in source
    assert source.count("with _urlopen_no_redirect(request, timeout=30)") == 6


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
            project_id=7,
            view_id=11,
            title="Coop-Abgabe Example Brand",
            partner="Example Brand",
            source_url="https://coop.invalid/cases/123",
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
        return {
            "calendar_id": "primary",
            "timezone": "Europe/Berlin",
            "identity_source": "tokeninfo",
        }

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
        self.task: dict[str, Any] = {
            "id": 42,
            "project_id": 7,
            "title": "Coop-Abgabe Example Brand",
            "description": (
                "Coop-Case-ID: coop-case-123\nPartner: Example Brand\n"
                "Source: https://coop.invalid/cases/123"
            ),
            "done": False,
            "due_date": None,
        }
        self.update_calls = 0
        self.create_calls = 0
        self.search_calls = 0
        self.verify_calls = 0
        self.fail_update = False
        self.lost_ack = False

    def verify_credentials(self) -> dict[str, str]:
        self.verify_calls += 1
        return {"read": "tasks:read", "update": "tasks:update"}

    def get_task(self, task_id: int) -> dict[str, Any]:
        assert task_id == self.task["id"]
        return copy.deepcopy(self.task)

    def resolve_task(self, proof: Any) -> dict[str, Any]:
        self.search_calls += 1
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


def discord_message(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "id": "789",
        "channel_id": "456",
        "author": {"id": "999"},
        "timestamp": "2026-12-04T06:00:00+00:00",
        "edited_timestamp": None,
        "content": "/coop-termin case=coop-case-123 start=2026-11-02T14:15:00",
    }
    value.update(overrides)
    return value


def discord_resolver(
    message: dict[str, Any] | None = None,
    channel: dict[str, Any] | None = None,
) -> Any:
    return MODULE.DiscordAuthorizationResolver(
        bot_token="secret",
        expected_guild_id="123",
        expected_channel_id="456",
        expected_user_id="999",
        case_tasks={"coop-case-123": 42},
        fetch_message=lambda channel_id, message_id: message or discord_message(),
        fetch_channel=lambda channel_id: channel or {"id": "456", "guild_id": "123"},
    )


def test_discord_rest_uses_constant_discord_user_agent_and_allows_live_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str, str | None]] = []

    class Response:
        def __init__(self, value: dict[str, Any]) -> None:
            self.value = value

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self, *args: Any) -> bytes:
            return json.dumps(self.value).encode()

    def discord(req: Any, timeout: int) -> Response:
        user_agent = req.get_header("User-agent")
        calls.append((req.get_method(), req.full_url, user_agent))
        if user_agent != MODULE.DISCORD_USER_AGENT:
            raise MODULE.urllib.error.HTTPError(
                req.full_url, 403, "Forbidden", {}, None
            )
        if req.full_url.endswith("/messages/789"):
            return Response(discord_message())
        if req.full_url.endswith("/channels/456"):
            return Response({"id": "456", "guild_id": "123", "type": 0})
        raise AssertionError("unexpected Discord endpoint")

    monkeypatch.setattr(MODULE, "_urlopen_no_redirect", discord)
    without_user_agent = MODULE.urllib.request.Request(
        "https://discord.com/api/v10/channels/456/messages/789",
        headers={"Authorization": "Bot secret", "Accept": "application/json"},
    )
    with pytest.raises(MODULE.urllib.error.HTTPError) as forbidden:
        discord(without_user_agent, timeout=30)
    assert forbidden.value.code == 403
    calls.clear()
    resolver = MODULE.DiscordAuthorizationResolver(
        bot_token="secret",
        expected_guild_id="123",
        expected_channel_id="456",
        expected_user_id="999",
        case_tasks={"coop-case-123": 42},
    )

    assert resolver.resolve(request()["authorization"]).case_id == "coop-case-123"
    assert calls == [
        (
            "GET",
            "https://discord.com/api/v10/channels/456/messages/789",
            MODULE.DISCORD_USER_AGENT,
        ),
        (
            "GET",
            "https://discord.com/api/v10/channels/456",
            MODULE.DISCORD_USER_AGENT,
        ),
    ]
    assert MODULE.DISCORD_USER_AGENT.startswith("DiscordBot (")
    assert "secret" not in MODULE.DISCORD_USER_AGENT


def test_discord_message_without_guild_is_bound_by_verified_channel_get() -> None:
    assert (
        discord_resolver().resolve(request()["authorization"]).case_id
        == "coop-case-123"
    )


@pytest.mark.parametrize(
    ("channel", "reason"),
    [
        ({"id": "455", "guild_id": "123", "type": 0}, "discord_channel_mismatch"),
        ({"id": "456", "guild_id": "122", "type": 0}, "discord_guild_mismatch"),
        ({"id": "456", "guild_id": "123", "type": 1}, "discord_guild_mismatch"),
    ],
)
def test_discord_channel_binding_fails_closed(
    channel: dict[str, Any], reason: str
) -> None:
    with pytest.raises(MODULE.ContractError, match=reason):
        discord_resolver(channel=channel).resolve(request()["authorization"])


def test_discord_transport_rejects_all_other_endpoints_before_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver = discord_resolver()
    network_calls = 0

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        nonlocal network_calls
        network_calls += 1
        raise AssertionError("network must not be reached")

    monkeypatch.setattr(MODULE, "_urlopen_no_redirect", forbidden)
    for path in ("guilds/123", "channels/455", "channels/456/messages", "users/@me"):
        with pytest.raises(MODULE.ContractError, match="discord_operation_forbidden"):
            resolver._discord_request("GET", path)
    with pytest.raises(MODULE.ContractError, match="discord_operation_forbidden"):
        resolver._discord_request("POST", "channels/456")
    assert network_calls == 0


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
        fetch_channel=lambda channel: {"id": "456", "guild_id": "123"},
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
        fetch_channel=lambda channel: {"id": "456", "guild_id": "123"},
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
        fetch_channel=lambda channel: {"id": "456", "guild_id": "123"},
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


@pytest.mark.parametrize(
    "field", ["project_id", "view_id", "title", "partner", "source_url"]
)
def test_payload_cannot_attest_trusted_case_mapping_fields(field: str) -> None:
    raw = request()
    raw[field] = "attacker-controlled"
    with pytest.raises(MODULE.ContractError, match=f"{field}_payload_forbidden"):
        handler().run(raw)


def test_missing_or_incomplete_trusted_case_mapping_fails_closed() -> None:
    with pytest.raises(MODULE.ContractError, match="case_task_mapping_invalid"):
        MODULE.DiscordAuthorizationResolver(
            bot_token="secret",
            expected_guild_id="123",
            expected_channel_id="456",
            expected_user_id="999",
            case_tasks={
                "coop-case-123": {
                    "project_id": 7,
                    "title": "Coop-Abgabe Example Brand",
                    "partner": "Example Brand",
                }
            },
            fetch_message=lambda channel, message_id: {},
        )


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


def test_full_access_vikunja_token_without_approval_pin_fails_closed() -> None:
    with pytest.raises(
        MODULE.ContractError, match="vikunja_full_access_approval_required"
    ):
        MODULE.VikunjaClient(
            "https://vikunja.invalid",
            "full-access-secret",
            "full-access-secret",
            token_mode="approved_full_access",
            full_access_approval_id=None,
            expected_identity_fingerprint="a" * 64,
            expected_url_fingerprint=hashlib_sha256("https://vikunja.invalid"),
        )


def test_full_access_vikunja_token_with_wrong_approval_pin_fails_closed() -> None:
    with pytest.raises(
        MODULE.ContractError, match="vikunja_full_access_approval_required"
    ):
        MODULE.VikunjaClient(
            "https://vikunja.invalid",
            "full-access-secret",
            "full-access-secret",
            token_mode="approved_full_access",
            full_access_approval_id="1578463495840595971",
            expected_identity_fingerprint="a" * 64,
            expected_url_fingerprint=hashlib_sha256("https://vikunja.invalid"),
        )


def test_separate_narrow_mode_verifies_both_token_identities_without_scope_claim() -> (
    None
):
    client = MODULE.VikunjaClient(
        "https://vikunja.invalid",
        "read",
        "update",
        expected_identity_fingerprint=hashlib_sha256("42"),
        expected_url_fingerprint=hashlib_sha256("https://vikunja.invalid"),
    )
    calls: list[tuple[str, str, str]] = []

    def request_stub(
        method: str, path: str, token: str, **kwargs: Any
    ) -> dict[str, Any]:
        calls.append((method, path, token))
        if path == "user":
            return {"id": 42}
        return {
            "tasks": {
                "read_all": {"path": "/tasks/{id}", "method": "GET"},
                "update": {"path": "/tasks/{id}", "method": "POST"},
            }
        }

    client._request = request_stub

    assert client.verify_credentials() == {
        "mode": "separate_narrow",
        "approval": "not-required",
        "identity": "verified",
        "url": "verified",
        "least_privilege": "operator-provisioned-not-provider-attested",
    }
    assert calls == [
        ("GET", "user", "read"),
        ("GET", "user", "update"),
        ("GET", "routes", "read"),
        ("GET", "routes", "update"),
    ]


def test_approved_full_access_mode_verifies_identity_without_claiming_minimal_scope() -> (
    None
):
    client = MODULE.VikunjaClient(
        "https://vikunja.invalid",
        "full-access-secret",
        "full-access-secret",
        token_mode="approved_full_access",
        full_access_approval_id="1578463495840595970",
        expected_identity_fingerprint=hashlib_sha256("42"),
        expected_url_fingerprint=hashlib_sha256("https://vikunja.invalid"),
    )
    calls: list[tuple[str, str, str]] = []

    def request_stub(
        method: str, path: str, token: str, **kwargs: Any
    ) -> dict[str, Any]:
        calls.append((method, path, token))
        if path == "user":
            return {"id": 42, "username": "sascha"}
        return {
            "tasks": {
                "read_all": {"path": "/tasks/{id}", "method": "GET"},
                "update": {"path": "/tasks/{id}", "method": "POST"},
                "create": {"path": "/projects/{id}/tasks", "method": "PUT"},
            }
        }

    client._request = request_stub

    contract = client.verify_credentials()

    assert contract == {
        "mode": "approved_full_access",
        "approval": "1578463495840595970",
        "identity": "verified",
        "url": "verified",
        "least_privilege": "not_claimed",
    }
    assert calls == [
        ("GET", "user", "full-access-secret"),
        ("GET", "routes", "full-access-secret"),
    ]


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("DELETE", "tasks/42", None),
        ("POST", "projects", {"title": "forbidden"}),
        ("PUT", "tasks/42", {"due_date": "2030-01-01T00:00:00Z"}),
        ("GET", "tasks/42/comments", None),
        ("POST", "tasks/42", {"title": "forbidden"}),
    ],
)
def test_vikunja_transport_rejects_every_non_due_date_operation_before_network(
    method: str, path: str, body: dict[str, Any] | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "full-access-secret"
    client = MODULE.VikunjaClient(
        "https://vikunja.invalid",
        secret,
        secret,
        token_mode="approved_full_access",
        full_access_approval_id="1578463495840595970",
        expected_identity_fingerprint=hashlib_sha256("42"),
        expected_url_fingerprint=hashlib_sha256("https://vikunja.invalid"),
    )
    network_calls = 0

    def forbidden_network(*args: Any, **kwargs: Any) -> Any:
        nonlocal network_calls
        network_calls += 1
        raise AssertionError("network must not be reached")

    monkeypatch.setattr(MODULE, "_urlopen_no_redirect", forbidden_network)

    with pytest.raises(
        MODULE.ContractError, match="vikunja_operation_forbidden"
    ) as error:
        client._request(method, path, secret, body=body, write=method != "GET")

    assert network_calls == 0
    assert secret not in str(error.value)


def test_vikunja_full_access_env_requires_explicit_mode_and_exact_approval(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    tmp_path.chmod(0o700)
    values = {
        "VIKUNJA_URL": "https://vikunja.invalid",
        "VIKUNJA_TOKEN_MODE": "approved_full_access",
        "VIKUNJA_FULL_ACCESS_TOKEN": "full-access-secret",
        "VIKUNJA_IDENTITY_SHA256": hashlib_sha256("42"),
        "VIKUNJA_URL_SHA256": hashlib_sha256("https://vikunja.invalid"),
        "VIKUNJA_TASK_CREATE_APPROVAL_ID": "1578472313781878958",
        "COOP_VIKUNJA_CLAIM_DIR": str(tmp_path),
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("VIKUNJA_FULL_ACCESS_APPROVAL_ID", raising=False)
    monkeypatch.delenv("VIKUNJA_TOKEN_MODE")

    with pytest.raises(MODULE.ContractError, match="vikunja_token_mode_missing"):
        MODULE._vikunja_from_env()

    monkeypatch.setenv("VIKUNJA_TOKEN_MODE", "approved_full_access")
    with pytest.raises(
        MODULE.ContractError, match="vikunja_full_access_approval_id_missing"
    ):
        MODULE._vikunja_from_env()

    monkeypatch.setenv("VIKUNJA_FULL_ACCESS_APPROVAL_ID", "1578463495840595971")
    with pytest.raises(
        MODULE.ContractError, match="vikunja_full_access_approval_required"
    ):
        MODULE._vikunja_from_env()

    monkeypatch.setenv("VIKUNJA_FULL_ACCESS_APPROVAL_ID", "1578463495840595970")
    client = MODULE._vikunja_from_env()
    assert client._token_mode == "approved_full_access"
    assert client._read_token == client._update_token == "full-access-secret"


def test_approved_full_access_transport_uses_only_identity_routes_and_due_date_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = MODULE.VikunjaClient(
        "https://vikunja.invalid",
        "full-access-secret",
        "full-access-secret",
        token_mode="approved_full_access",
        full_access_approval_id="1578463495840595970",
        expected_identity_fingerprint=hashlib_sha256("42"),
        expected_url_fingerprint=hashlib_sha256("https://vikunja.invalid"),
    )
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    class Response:
        def __init__(self, value: dict[str, Any]) -> None:
            self.value = value

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self, *args: Any) -> bytes:
            return json.dumps(self.value).encode()

    def urlopen(req: Any, timeout: int) -> Response:
        body = json.loads(req.data) if req.data is not None else None
        calls.append((req.get_method(), req.full_url, body))
        if req.full_url.endswith("/user"):
            return Response({"id": 42})
        if req.full_url.endswith("/routes"):
            return Response({"tasks": {"read_all": {}, "update": {}, "create": {}}})
        return Response({"id": 42, "due_date": "2030-01-01T00:00:00Z"})

    monkeypatch.setattr(MODULE, "_urlopen_no_redirect", urlopen)

    assert client.verify_credentials()["least_privilege"] == "not_claimed"
    assert client.get_task(42)["id"] == 42
    assert client.update_due(42, "2030-01-01T00:00:00Z")["id"] == 42
    assert calls == [
        ("GET", "https://vikunja.invalid/api/v1/user", None),
        ("GET", "https://vikunja.invalid/api/v1/routes", None),
        ("GET", "https://vikunja.invalid/api/v1/tasks/42", None),
        (
            "POST",
            "https://vikunja.invalid/api/v1/tasks/42",
            {"due_date": "2030-01-01T00:00:00Z"},
        ),
    ]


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
    assert metadata["identity_source"] == "tokeninfo"


def test_google_identity_falls_back_to_gmail_profile_with_same_access_token() -> None:
    provider = MODULE.OAuthTokenProvider("client", "secret", "refresh")
    provider._access_token = "same-access-token"
    provider._token_info_loader = lambda token: {
        "scope": "https://www.googleapis.com/auth/calendar https://www.googleapis.com/auth/gmail.readonly"
    }
    profile_tokens: list[str] = []

    def profile(token: str) -> dict[str, Any]:
        profile_tokens.append(token)
        return {"emailAddress": "sascha@example.invalid"}

    provider._gmail_profile_loader = profile

    metadata = provider.verify_grant(
        hashlib_sha256("sascha@example.invalid"),
        {
            "https://www.googleapis.com/auth/calendar",
            "https://www.googleapis.com/auth/gmail.readonly",
        },
    )

    assert metadata == {
        "calendar_write": "verified",
        "account": "verified",
        "scopes": "verified",
        "identity_source": "gmail_profile",
    }
    assert profile_tokens == ["same-access-token"]


@pytest.mark.parametrize(
    ("profile", "reason"),
    [
        ({"emailAddress": "other@example.invalid"}, "google_account_identity_mismatch"),
        ({}, "google_gmail_profile_email_missing"),
    ],
)
def test_google_gmail_profile_fallback_fails_closed(
    profile: dict[str, Any], reason: str
) -> None:
    provider = MODULE.OAuthTokenProvider("client", "secret", "refresh")
    provider._access_token = "access-secret"
    provider._token_info_loader = lambda token: {
        "scope": "https://www.googleapis.com/auth/calendar https://www.googleapis.com/auth/gmail.readonly"
    }
    provider._gmail_profile_loader = lambda token: profile

    with pytest.raises(MODULE.ExternalReadError, match=reason) as error:
        provider.verify_grant(
            hashlib_sha256("sascha@example.invalid"),
            {
                "https://www.googleapis.com/auth/calendar",
                "https://www.googleapis.com/auth/gmail.readonly",
            },
        )
    assert "access-secret" not in str(error.value)


def test_google_gmail_profile_failure_blocks_without_secret_leak() -> None:
    provider = MODULE.OAuthTokenProvider("client", "secret", "refresh")
    provider._access_token = "access-secret"
    provider._token_info_loader = lambda token: {
        "scope": "https://www.googleapis.com/auth/calendar https://www.googleapis.com/auth/gmail.readonly"
    }

    def failed(token: str) -> dict[str, Any]:
        raise MODULE.ExternalReadError("google_gmail_profile_failed")

    provider._gmail_profile_loader = failed
    with pytest.raises(
        MODULE.ExternalReadError, match="google_gmail_profile_failed"
    ) as error:
        provider.verify_grant(
            hashlib_sha256("sascha@example.invalid"),
            {
                "https://www.googleapis.com/auth/calendar",
                "https://www.googleapis.com/auth/gmail.readonly",
            },
        )
    assert "access-secret" not in str(error.value)


def test_google_tokeninfo_identity_mismatch_never_uses_fallback() -> None:
    provider = MODULE.OAuthTokenProvider("client", "secret", "refresh")
    provider._access_token = "access"
    provider._token_info_loader = lambda token: {
        "scope": "https://www.googleapis.com/auth/calendar https://www.googleapis.com/auth/gmail.readonly",
        "email": "other@example.invalid",
    }
    fallback_calls = 0

    def forbidden_fallback(token: str) -> dict[str, Any]:
        nonlocal fallback_calls
        fallback_calls += 1
        raise AssertionError("mismatched tokeninfo identity must not fall back")

    provider._gmail_profile_loader = forbidden_fallback
    with pytest.raises(
        MODULE.ExternalReadError, match="google_account_identity_mismatch"
    ):
        provider.verify_grant(
            hashlib_sha256("sascha@example.invalid"),
            {
                "https://www.googleapis.com/auth/calendar",
                "https://www.googleapis.com/auth/gmail.readonly",
            },
        )
    assert fallback_calls == 0


def test_google_fallback_requires_gmail_profile_scope_capability() -> None:
    provider = MODULE.OAuthTokenProvider("client", "secret", "refresh")
    provider._access_token = "access"
    provider._token_info_loader = lambda token: {
        "scope": "https://www.googleapis.com/auth/calendar"
    }
    provider._gmail_profile_loader = lambda token: {
        "emailAddress": "sascha@example.invalid"
    }
    with pytest.raises(
        MODULE.ExternalReadError, match="google_gmail_profile_scope_missing"
    ):
        provider.verify_grant(
            hashlib_sha256("sascha@example.invalid"),
            {"https://www.googleapis.com/auth/calendar"},
        )


def test_google_gmail_profile_transport_is_exact_read_only_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str, str | None]] = []

    class Response:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self, *args: Any) -> bytes:
            return b'{"emailAddress":"sascha@example.invalid"}'

    def urlopen(req: Any, timeout: int) -> Response:
        calls.append((req.get_method(), req.full_url, req.get_header("Authorization")))
        return Response()

    monkeypatch.setattr(MODULE, "_urlopen_no_redirect", urlopen)
    assert MODULE.OAuthTokenProvider._load_gmail_profile("same-token") == {
        "emailAddress": "sascha@example.invalid"
    }
    assert calls == [
        (
            "GET",
            "https://gmail.googleapis.com/gmail/v1/users/me/profile",
            "Bearer same-token",
        )
    ]


def test_google_identity_fallback_still_requires_primary_berlin_calendar() -> None:
    provider = MODULE.OAuthTokenProvider("client", "secret", "refresh")
    provider._access_token = "same-token"
    provider._token_info_loader = lambda token: {
        "scope": "https://www.googleapis.com/auth/calendar https://www.googleapis.com/auth/gmail.readonly"
    }
    provider._gmail_profile_loader = lambda token: {
        "emailAddress": "sascha@example.invalid"
    }
    client = MODULE.GoogleCalendarClient(
        provider,
        {
            "https://www.googleapis.com/auth/calendar",
            "https://www.googleapis.com/auth/gmail.readonly",
        },
    )
    calendar_reads: list[tuple[str, str]] = []

    def calendar(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        calendar_reads.append((method, path))
        return {"id": "sascha@example.invalid", "timeZone": "Europe/Berlin"}

    client._request = calendar
    result = client.verify_credentials(
        hashlib_sha256("sascha@example.invalid"),
        hashlib_sha256("sascha@example.invalid"),
    )

    assert result == {
        "calendar_id": "primary",
        "timezone": "Europe/Berlin",
        "identity_source": "gmail_profile",
    }
    assert calendar_reads == [("GET", "users/me/calendarList/primary")]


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


def unmapped_proof() -> Any:
    return MODULE.AuthorizationProof(
        case_id="coop-case-123",
        task_id=0,
        start="2026-11-02T14:15:00",
        end=None,
        evidence_id="123/456/789",
        timestamp="2026-12-04T06:00:00+00:00",
        project_id=7,
        view_id=11,
        title="Coop-Abgabe Example Brand",
        partner="Example Brand",
        source_url="https://coop.invalid/cases/123",
    )


def full_access_client(claim_dir: Path) -> Any:
    return MODULE.VikunjaClient(
        "https://vikunja.invalid",
        "full-access-secret",
        "full-access-secret",
        token_mode="approved_full_access",
        full_access_approval_id="1578463495840595970",
        create_approval_id="1578472313781878958",
        expected_identity_fingerprint=hashlib_sha256("42"),
        expected_url_fingerprint=hashlib_sha256("https://vikunja.invalid"),
        claim_dir=claim_dir,
        trusted_project_ids=frozenset({7}),
    )


def trusted_task(task_id: int = 42) -> dict[str, Any]:
    return {
        "id": task_id,
        "project_id": 7,
        "title": "Coop-Abgabe Example Brand",
        "description": (
            "Coop-Case-ID: coop-case-123\nPartner: Example Brand\n"
            "Source: https://coop.invalid/cases/123"
        ),
        "done": False,
        "due_date": None,
    }


def test_vikunja_existing_deduplicated_match_is_reused_without_create(
    tmp_path: Path,
) -> None:
    tmp_path.chmod(0o700)
    client = full_access_client(tmp_path)
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def request_stub(
        method: str, path: str, token: str, **kwargs: Any
    ) -> dict[str, Any] | list[dict[str, Any]]:
        calls.append((method, path, kwargs.get("body")))
        if method == "GET" and path.startswith("projects/7/tasks?"):
            return [trusted_task()]
        if method == "GET" and path == "tasks/42":
            return trusted_task()
        raise AssertionError((method, path, kwargs))

    client._request = request_stub
    task = client.resolve_task(unmapped_proof())
    assert task["id"] == 42
    assert not [call for call in calls if call[0] == "PUT"]


def test_vikunja_search_paginates_before_reusing_or_creating(tmp_path: Path) -> None:
    tmp_path.chmod(0o700)
    client = full_access_client(tmp_path)
    requested_pages: list[int] = []

    def request_stub(
        method: str, path: str, token: str, **kwargs: Any
    ) -> dict[str, Any] | list[dict[str, Any]]:
        if method == "GET" and path.startswith("projects/7/tasks?"):
            page = int(path.split("&page=", 1)[1].split("&", 1)[0])
            requested_pages.append(page)
            if page == 1:
                return [
                    {
                        **trusted_task(1000 + number),
                        "title": f"unrelated {number}",
                        "description": f"unrelated description {number}",
                    }
                    for number in range(50)
                ]
            return [trusted_task()]
        if method == "GET" and path == "tasks/42":
            return trusted_task()
        raise AssertionError((method, path, kwargs))

    client._request = request_stub
    task = client.resolve_task(unmapped_proof())
    assert task["id"] == 42
    assert 2 in requested_pages


def test_vikunja_pinned_existing_task_missing_never_falls_through_to_create(
    tmp_path: Path,
) -> None:
    tmp_path.chmod(0o700)
    client = full_access_client(tmp_path)
    writes = 0

    def request_stub(
        method: str, path: str, token: str, **kwargs: Any
    ) -> dict[str, Any] | list[dict[str, Any]]:
        nonlocal writes
        if method == "GET" and path.startswith("projects/7/tasks?"):
            return []
        writes += 1
        raise AssertionError("a missing pinned task must not be recreated")

    client._request = request_stub
    proof = MODULE.AuthorizationProof(**{**unmapped_proof().__dict__, "task_id": 42})
    with pytest.raises(MODULE.ExternalReviewError, match="trusted_task_id_missing"):
        client.resolve_task(proof)
    assert writes == 0


def test_vikunja_no_match_creates_minimal_task_once_and_repetition_reuses_it(
    tmp_path: Path,
) -> None:
    tmp_path.chmod(0o700)
    client = full_access_client(tmp_path)
    tasks: dict[int, dict[str, Any]] = {}
    create_bodies: list[dict[str, Any]] = []

    def request_stub(
        method: str, path: str, token: str, **kwargs: Any
    ) -> dict[str, Any] | list[dict[str, Any]]:
        if method == "GET" and path.startswith("projects/7/tasks?"):
            return list(tasks.values())
        if method == "PUT" and path == "projects/7/tasks":
            body = copy.deepcopy(kwargs["body"])
            create_bodies.append(body)
            tasks[42] = {
                "id": 42,
                "project_id": 7,
                "done": False,
                "due_date": None,
                **body,
            }
            return copy.deepcopy(tasks[42])
        if method == "GET" and path == "tasks/42":
            return copy.deepcopy(tasks[42])
        raise AssertionError((method, path, kwargs))

    client._request = request_stub
    first = client.resolve_task(unmapped_proof())
    second = client.resolve_task(unmapped_proof())

    assert first["id"] == second["id"] == 42
    assert create_bodies == [
        {
            "title": "Coop-Abgabe Example Brand",
            "description": (
                "Coop-Case-ID: coop-case-123\nPartner: Example Brand\n"
                "Source: https://coop.invalid/cases/123"
            ),
        }
    ]
    assert "Interne Notiz" not in json.dumps(create_bodies)
    assert "full-access-secret" not in json.dumps(create_bodies)


def test_vikunja_multiple_or_inconsistent_matches_block_create(tmp_path: Path) -> None:
    tmp_path.chmod(0o700)
    client = full_access_client(tmp_path)
    network_writes = 0

    def request_stub(
        method: str, path: str, token: str, **kwargs: Any
    ) -> dict[str, Any] | list[dict[str, Any]]:
        nonlocal network_writes
        if method == "GET" and path.startswith("projects/7/tasks?"):
            return [trusted_task(42), trusted_task(43)]
        network_writes += 1
        raise AssertionError("must not write")

    client._request = request_stub
    with pytest.raises(
        MODULE.ExternalReviewError, match="vikunja_task_matches_ambiguous"
    ):
        client.resolve_task(unmapped_proof())
    assert network_writes == 0


def test_vikunja_create_lost_ack_researches_and_parallel_runs_create_exactly_once(
    tmp_path: Path,
) -> None:
    tmp_path.chmod(0o700)
    client = full_access_client(tmp_path)
    tasks: dict[int, dict[str, Any]] = {}
    lock = threading.Lock()
    creates = 0
    results: list[int] = []

    def request_stub(
        method: str, path: str, token: str, **kwargs: Any
    ) -> dict[str, Any] | list[dict[str, Any]]:
        nonlocal creates
        if method == "GET" and path.startswith("projects/7/tasks?"):
            with lock:
                return copy.deepcopy(list(tasks.values()))
        if method == "PUT" and path == "projects/7/tasks":
            with lock:
                creates += 1
                tasks[42] = {
                    "id": 42,
                    "project_id": 7,
                    "done": False,
                    "due_date": None,
                    **kwargs["body"],
                }
            raise MODULE.ExternalWriteError("vikunja_write_failed")
        if method == "GET" and path == "tasks/42":
            with lock:
                return copy.deepcopy(tasks[42])
        raise AssertionError((method, path, kwargs))

    client._request = request_stub

    def run() -> None:
        results.append(client.resolve_task(unmapped_proof())["id"])

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=3)

    assert results == [42, 42]
    assert creates == 1


def test_vikunja_create_readback_mismatch_is_review(tmp_path: Path) -> None:
    tmp_path.chmod(0o700)
    client = full_access_client(tmp_path)

    def request_stub(
        method: str, path: str, token: str, **kwargs: Any
    ) -> dict[str, Any] | list[dict[str, Any]]:
        if method == "GET" and path.startswith("projects/7/tasks?"):
            return []
        if method == "PUT":
            return trusted_task()
        if method == "GET" and path == "tasks/42":
            return {**trusted_task(), "project_id": 99}
        raise AssertionError((method, path, kwargs))

    client._request = request_stub
    with pytest.raises(
        MODULE.ExternalReviewError, match="vikunja_created_task_readback_mismatch"
    ):
        client.resolve_task(unmapped_proof())


def test_vikunja_create_readback_failure_is_review(tmp_path: Path) -> None:
    tmp_path.chmod(0o700)
    client = full_access_client(tmp_path)

    def request_stub(
        method: str, path: str, token: str, **kwargs: Any
    ) -> dict[str, Any] | list[dict[str, Any]]:
        if method == "GET" and path.startswith("projects/7/tasks?"):
            return []
        if method == "PUT":
            return trusted_task()
        if method == "GET" and path == "tasks/42":
            raise MODULE.ExternalReadError("vikunja_read_failed")
        raise AssertionError((method, path, kwargs))

    client._request = request_stub
    with pytest.raises(
        MODULE.ExternalReviewError, match="vikunja_created_task_readback_unavailable"
    ):
        client.resolve_task(unmapped_proof())


def claim_state_path(claim_dir: Path, proof: Any | None = None) -> Path:
    import hashlib

    value = proof or unmapped_proof()
    key = hashlib.sha256(
        f"{value.project_id}\0{value.case_id}\0{value.source_url}".encode()
    ).hexdigest()
    return claim_dir / f"{key}.claim.json"


def test_vikunja_delayed_visibility_across_two_runs_dispatches_create_once(
    tmp_path: Path,
) -> None:
    tmp_path.chmod(0o700)
    client = full_access_client(tmp_path)
    created = trusted_task()
    creates = 0
    visible = False

    def request_stub(
        method: str, path: str, token: str, **kwargs: Any
    ) -> dict[str, Any] | list[dict[str, Any]]:
        nonlocal creates
        if method == "GET" and path.startswith("projects/7/tasks?"):
            return [copy.deepcopy(created)] if visible else []
        if method == "PUT" and path == "projects/7/tasks":
            creates += 1
            raise MODULE.ExternalWriteError("lost_ack")
        if method == "GET" and path == "tasks/42":
            return copy.deepcopy(created)
        raise AssertionError((method, path, kwargs))

    client._request = request_stub

    with pytest.raises(
        MODULE.ExternalReviewError, match="vikunja_task_create_write_uncertain"
    ):
        client.resolve_task(unmapped_proof())

    state_path = claim_state_path(tmp_path)
    first_state = json.loads(state_path.read_text(encoding="utf-8"))
    assert first_state["status"] == "WRITE_UNCERTAIN"
    assert first_state["case_id"] == "coop-case-123"
    assert first_state["project_id"] == 7
    assert first_state["dispatch"]["method"] == "PUT"
    assert "token" not in json.dumps(first_state).casefold()

    visible = True
    assert client.resolve_task(unmapped_proof())["id"] == 42
    assert creates == 1
    assert json.loads(state_path.read_text(encoding="utf-8")) == {
        **first_state,
        "status": "RESOLVED",
        "task_id": 42,
    }


def test_vikunja_requested_task_id_must_equal_get_readback_id(tmp_path: Path) -> None:
    tmp_path.chmod(0o700)
    client = full_access_client(tmp_path)
    proof = MODULE.AuthorizationProof(**{**unmapped_proof().__dict__, "task_id": 42})

    def request_stub(
        method: str, path: str, token: str, **kwargs: Any
    ) -> dict[str, Any] | list[dict[str, Any]]:
        if method == "GET" and path.startswith("projects/7/tasks?"):
            return [trusted_task(42)]
        if method == "GET" and path == "tasks/42":
            return trusted_task(99)
        raise AssertionError((method, path, kwargs))

    client._request = request_stub
    with pytest.raises(
        MODULE.ExternalReviewError, match="vikunja_task_id_readback_mismatch"
    ):
        client.resolve_task(proof)


def test_vikunja_created_task_id_must_equal_get_readback_id(tmp_path: Path) -> None:
    tmp_path.chmod(0o700)
    client = full_access_client(tmp_path)

    def request_stub(
        method: str, path: str, token: str, **kwargs: Any
    ) -> dict[str, Any] | list[dict[str, Any]]:
        if method == "GET" and path.startswith("projects/7/tasks?"):
            return []
        if method == "PUT" and path == "projects/7/tasks":
            return trusted_task(42)
        if method == "GET" and path == "tasks/42":
            return trusted_task(99)
        raise AssertionError((method, path, kwargs))

    client._request = request_stub
    with pytest.raises(
        MODULE.ExternalReviewError, match="vikunja_created_task_id_readback_mismatch"
    ):
        client.resolve_task(unmapped_proof())
    assert (
        json.loads(claim_state_path(tmp_path).read_text(encoding="utf-8"))["status"]
        == "WRITE_UNCERTAIN"
    )


def test_vikunja_exact_plus_contradictory_candidate_blocks_reuse(
    tmp_path: Path,
) -> None:
    tmp_path.chmod(0o700)
    client = full_access_client(tmp_path)
    contradictory = {
        **trusted_task(43),
        "project_id": 99,
        "title": "Conflicting title",
        "description": (
            "Coop-Case-ID: other-case\nPartner: Other Brand\n"
            "Source: https://coop.invalid/cases/123"
        ),
    }
    reads = 0

    def request_stub(
        method: str, path: str, token: str, **kwargs: Any
    ) -> dict[str, Any] | list[dict[str, Any]]:
        nonlocal reads
        if method == "GET" and path.startswith("projects/7/tasks?"):
            return [trusted_task(42), contradictory]
        if method == "GET" and path.startswith("tasks/"):
            reads += 1
        raise AssertionError((method, path, kwargs))

    client._request = request_stub
    with pytest.raises(
        MODULE.ExternalReviewError, match="vikunja_task_matches_inconsistent"
    ):
        client.resolve_task(unmapped_proof())
    assert reads == 0


def test_vikunja_resolved_claim_still_blocks_new_contradictory_candidate(
    tmp_path: Path,
) -> None:
    tmp_path.chmod(0o700)
    client = full_access_client(tmp_path)
    tasks = [trusted_task(42)]

    def request_stub(
        method: str, path: str, token: str, **kwargs: Any
    ) -> dict[str, Any] | list[dict[str, Any]]:
        if method == "GET" and path.startswith("projects/7/tasks?"):
            return copy.deepcopy(tasks)
        if method == "GET" and path == "tasks/42":
            return trusted_task(42)
        raise AssertionError((method, path, kwargs))

    client._request = request_stub
    assert client.resolve_task(unmapped_proof())["id"] == 42
    tasks.append(
        {
            **trusted_task(43),
            "title": "Conflicting title",
            "description": "Coop-Case-ID: coop-case-123\nPartner: Other\nSource: other",
        }
    )

    with pytest.raises(
        MODULE.ExternalReviewError, match="vikunja_task_matches_inconsistent"
    ):
        client.resolve_task(unmapped_proof())


def test_vikunja_claim_state_corruption_and_wrong_mode_fail_closed(
    tmp_path: Path,
) -> None:
    tmp_path.chmod(0o700)
    client = full_access_client(tmp_path)
    state_path = claim_state_path(tmp_path)
    state_path.write_text("not-json", encoding="utf-8")
    state_path.chmod(0o600)

    with pytest.raises(
        MODULE.ExternalReviewError, match="vikunja_create_claim_corrupt"
    ):
        client.resolve_task(unmapped_proof())

    state_path.write_text("{}", encoding="utf-8")
    state_path.chmod(0o644)
    with pytest.raises(MODULE.ContractError, match="vikunja_create_claim_file_invalid"):
        client.resolve_task(unmapped_proof())


def test_vikunja_claim_state_is_atomically_replaced_and_owner_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp_path.chmod(0o700)
    client = full_access_client(tmp_path)
    tasks: dict[int, dict[str, Any]] = {}
    replacements: list[tuple[str, str]] = []
    real_replace = MODULE.os.replace

    def tracked_replace(source: str | Path, destination: str | Path) -> None:
        replacements.append((str(source), str(destination)))
        real_replace(source, destination)

    def request_stub(
        method: str, path: str, token: str, **kwargs: Any
    ) -> dict[str, Any] | list[dict[str, Any]]:
        if method == "GET" and path.startswith("projects/7/tasks?"):
            return list(tasks.values())
        if method == "PUT" and path == "projects/7/tasks":
            tasks[42] = {**trusted_task(), **kwargs["body"]}
            return copy.deepcopy(tasks[42])
        if method == "GET" and path == "tasks/42":
            return copy.deepcopy(tasks[42])
        raise AssertionError((method, path, kwargs))

    monkeypatch.setattr(MODULE.os, "replace", tracked_replace)
    client._request = request_stub
    assert client.resolve_task(unmapped_proof())["id"] == 42

    state_path = claim_state_path(tmp_path)
    assert replacements
    assert all(destination == str(state_path) for _, destination in replacements)
    assert stat.S_IMODE(state_path.stat().st_mode) == 0o600
    assert not list(tmp_path.glob("*.tmp"))


def test_vikunja_parallel_uncertain_runs_never_dispatch_second_create(
    tmp_path: Path,
) -> None:
    tmp_path.chmod(0o700)
    client = full_access_client(tmp_path)
    creates = 0
    lock = threading.Lock()
    outcomes: list[str] = []

    def request_stub(
        method: str, path: str, token: str, **kwargs: Any
    ) -> dict[str, Any] | list[dict[str, Any]]:
        nonlocal creates
        if method == "GET" and path.startswith("projects/7/tasks?"):
            return []
        if method == "PUT" and path == "projects/7/tasks":
            with lock:
                creates += 1
            raise MODULE.ExternalWriteError("lost_ack")
        raise AssertionError((method, path, kwargs))

    client._request = request_stub

    def run() -> None:
        try:
            client.resolve_task(unmapped_proof())
        except MODULE.ExternalReviewError as error:
            outcomes.append(str(error))

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=3)

    assert creates == 1
    assert outcomes == [
        "vikunja_task_create_write_uncertain",
        "vikunja_task_create_write_uncertain",
    ]


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "projects/99/tasks?s=case&page=1&per_page=50", None),
        ("PUT", "projects/99/tasks", {"title": "x", "description": "y"}),
        (
            "PUT",
            "projects/7/tasks",
            {"title": "x", "description": "y", "due_date": "x"},
        ),
        ("POST", "projects/7/tasks", {"title": "x", "description": "y"}),
    ],
)
def test_vikunja_wrong_project_field_or_endpoint_is_blocked_before_network(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    body: dict[str, Any] | None,
) -> None:
    tmp_path.chmod(0o700)
    client = full_access_client(tmp_path)
    calls = 0

    def network(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        raise AssertionError("network must not be reached")

    monkeypatch.setattr(MODULE, "_urlopen_no_redirect", network)
    with pytest.raises(MODULE.ContractError, match="vikunja_operation_forbidden"):
        client._request(
            method, path, client._update_token, body=body, write=method != "GET"
        )
    assert calls == 0


def test_wrong_create_approval_is_blocked_before_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp_path.chmod(0o700)
    client = MODULE.VikunjaClient(
        "https://vikunja.invalid",
        "full-access-secret",
        "full-access-secret",
        token_mode="approved_full_access",
        full_access_approval_id="1578463495840595970",
        create_approval_id="1578472313781878959",
        expected_identity_fingerprint=hashlib_sha256("42"),
        expected_url_fingerprint=hashlib_sha256("https://vikunja.invalid"),
        claim_dir=tmp_path,
        trusted_project_ids=frozenset({7}),
    )
    calls = 0

    def network(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        raise AssertionError("network must not be reached")

    monkeypatch.setattr(MODULE, "_urlopen_no_redirect", network)
    with pytest.raises(MODULE.ContractError, match="vikunja_operation_forbidden"):
        client._request(
            "PUT",
            "projects/7/tasks",
            client._update_token,
            body={"title": "x", "description": "y"},
            write=True,
        )
    assert calls == 0
