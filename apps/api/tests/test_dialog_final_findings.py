from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.vikunja_agent_bridge.operations import VideoCreateAction, VideoCreateLedger
from app.vikunja_agent_bridge.safety import (
    credential_fingerprint,
    shadow_receipt_bytes,
    validate_shadow_pair,
    validate_shadow_receipt,
)
from app.vikunja_agent_bridge.vikunja_v2 import VikunjaError, VikunjaV2Client

pytestmark = pytest.mark.no_db


def _credential(path: Path, **overrides: str) -> Path:
    value = {
        "client_id": "client-id",
        "client_secret": "client-secret",
        "refresh_token": "refresh-token",
        **overrides,
    }
    path.write_text(json.dumps(value), encoding="utf-8")
    path.chmod(0o600)
    return path


def _environment(tmp_path: Path) -> dict[str, str]:
    credential = _credential(tmp_path / "gmail-authorized-user.json")
    return {
        "VIKUNJA_URL": "http://127.0.0.1:3456",
        "HERMES_RUNS_URL": "http://127.0.0.1:8642/p/coop-dialog",
        "VIKUNJA_PROJECT_ID": "3",
        "VIKUNJA_VIEW_ID": "16",
        "VIKUNJA_VIDEO_PROJECT_ID": "2",
        "VIKUNJA_VIDEO_VIEW_ID": "9",
        "VIKUNJA_VIDEO_BUCKET_ID": "7",
        "VIKUNJA_MUTE_LABEL_ID": "4",
        "DIALOG_HUMAN_USER_ID": "1",
        "DIALOG_BOT_USER_ID": "2",
        "GMAIL_SOURCE_ID": "gmail-primary",
        "GMAIL_ACCOUNT_SHA256": "a" * 64,
        "VIKUNJA_TOKEN": "vikunja-token",
        "HERMES_API_KEY": "hermes-key",
        "GOOGLE_CALENDAR_ID": "calendar@example.test",
        "GMAIL_AUTHORIZED_USER_PATH": str(credential),
        "DIALOG_CREDENTIAL_MODE": "600",
    }


@pytest.mark.parametrize(
    "field,replacement",
    [
        ("VIKUNJA_URL", "http://127.0.0.1:3457"),
        ("HERMES_RUNS_URL", "http://127.0.0.1:8642/p/other"),
        ("VIKUNJA_PROJECT_ID", "30"),
        ("VIKUNJA_VIEW_ID", "17"),
        ("VIKUNJA_VIDEO_PROJECT_ID", "20"),
        ("VIKUNJA_VIDEO_VIEW_ID", "10"),
        ("VIKUNJA_VIDEO_BUCKET_ID", "8"),
        ("VIKUNJA_MUTE_LABEL_ID", "5"),
        ("DIALOG_HUMAN_USER_ID", "3"),
        ("DIALOG_BOT_USER_ID", "4"),
        ("GMAIL_SOURCE_ID", "gmail-secondary"),
        ("GMAIL_ACCOUNT_SHA256", "b" * 64),
        ("VIKUNJA_TOKEN", "other-vikunja-token"),
        ("HERMES_API_KEY", "other-hermes-key"),
        ("GOOGLE_CALENDAR_ID", "other-calendar@example.test"),
    ],
)
def test_activation_fingerprint_binds_each_runtime_route_and_identity(
    tmp_path: Path, field: str, replacement: str
) -> None:
    environment = _environment(tmp_path)
    baseline = credential_fingerprint(environment)
    changed = {**environment, field: replacement}
    assert credential_fingerprint(changed) != baseline


@pytest.mark.parametrize(
    "field", ["client_id", "client_secret", "refresh_token", "token_uri", "account"]
)
def test_activation_fingerprint_binds_effective_gmail_credential_identity(
    tmp_path: Path, field: str
) -> None:
    environment = _environment(tmp_path)
    baseline = credential_fingerprint(environment)
    _credential(Path(environment["GMAIL_AUTHORIZED_USER_PATH"]), **{field: f"changed-{field}"})
    assert credential_fingerprint(environment) != baseline


def test_activation_fingerprint_never_contains_or_returns_secret_values(tmp_path: Path) -> None:
    environment = _environment(tmp_path)
    fingerprint = credential_fingerprint(environment)
    assert len(fingerprint) == 64
    assert all(
        secret not in fingerprint
        for secret in ("vikunja-token", "hermes-key", "client-secret", "refresh-token")
    )


def test_gmail_credential_json_order_and_whitespace_are_canonical(tmp_path: Path) -> None:
    environment = _environment(tmp_path)
    baseline = credential_fingerprint(environment)
    path = Path(environment["GMAIL_AUTHORIZED_USER_PATH"])
    path.write_text(
        '{\n "refresh_token":"refresh-token", "client_secret":"client-secret", '
        '"client_id":"client-id"\n}\n',
        encoding="utf-8",
    )
    path.chmod(0o600)
    assert credential_fingerprint(environment) == baseline


def _shadow(**overrides: object) -> dict[str, object]:
    value: dict[str, object] = {
        "schema": 1,
        "outcome": "shadow",
        "command": "shadow",
        "ceremony_id": "ceremony-final-0001",
        "source_sha": "a" * 40,
        "baseline_instance_key": "local",
        "baseline_generation": 1,
        "mapping_digest": "b" * 64,
        "watermark_digest": "c" * 64,
        "state_digest": "d" * 64,
        "credential_fingerprint": "e" * 64,
        "comments": 0,
        "inbounds": 0,
        "bindings": 0,
        "package_bindings": 0,
        "mute": 0,
        "transitions": 0,
        "send_ready": 0,
        "approvals": 0,
        "send_uncertain": 0,
        "submitted": 0,
        "writes": 0,
        "outbox": 0,
        "provider_mutations": 0,
        "calendar_writes": 0,
        "vikunja_writes": 0,
        "hermes_writes": 0,
        "gmail_business_writes": 0,
    }
    value.update(overrides)
    return value


def test_shadow_receipts_require_exact_schema_and_canonical_equal_bytes() -> None:
    payload = shadow_receipt_bytes(_shadow())
    assert validate_shadow_receipt(payload) == _shadow()
    validate_shadow_pair(payload, payload)


@pytest.mark.parametrize(
    "mutation",
    [
        lambda value: value.pop("mapping_digest"),
        lambda value: value.update(extra=0),
        lambda value: value.update(writes=False),
        lambda value: value.update(comments="0"),
        lambda value: value.update(source_sha="A" * 40),
        lambda value: value.update(state_digest="x" * 64),
        lambda value: value.update(schema=2),
    ],
)
def test_shadow_receipt_rejects_missing_extra_type_and_digest_drift(mutation) -> None:
    value = _shadow()
    mutation(value)
    with pytest.raises(ValueError, match="shadow_receipt_invalid"):
        validate_shadow_receipt(shadow_receipt_bytes(value))


@pytest.mark.parametrize(
    "field",
    [
        "comments",
        "inbounds",
        "bindings",
        "package_bindings",
        "mute",
        "transitions",
        "send_ready",
        "approvals",
        "send_uncertain",
        "submitted",
        "writes",
        "outbox",
        "provider_mutations",
        "calendar_writes",
        "vikunja_writes",
        "hermes_writes",
        "gmail_business_writes",
    ],
)
def test_shadow_receipt_requires_every_zero_invariant(field: str) -> None:
    with pytest.raises(ValueError, match="shadow_receipt_not_quiescent"):
        validate_shadow_receipt(shadow_receipt_bytes(_shadow(**{field: 1})))


def test_shadow_pair_rejects_semantic_equality_with_different_bytes_and_each_binding_drift() -> (
    None
):
    canonical = shadow_receipt_bytes(_shadow())
    noncanonical = json.dumps(_shadow(), sort_keys=False, indent=2).encode()
    with pytest.raises(ValueError, match="shadow_receipts_differ"):
        validate_shadow_pair(canonical, noncanonical)
    for field in (
        "ceremony_id",
        "source_sha",
        "baseline_generation",
        "mapping_digest",
        "watermark_digest",
        "state_digest",
        "credential_fingerprint",
    ):
        changed = _shadow(**{field: 2 if field == "baseline_generation" else "f" * 64})
        if field == "ceremony_id":
            changed[field] = "ceremony-final-0002"
        elif field == "source_sha":
            changed[field] = "f" * 40
        with pytest.raises(ValueError, match="shadow_receipts_differ"):
            validate_shadow_pair(canonical, shadow_receipt_bytes(changed))


def _video_action() -> VideoCreateAction:
    return VideoCreateAction(
        source_event="comment:41",
        coop_task_id=29,
        project_id=2,
        title="Exact Video Title",
        due_date="2027-01-10",
        actor_id=2,
    )


def test_video_create_claim_is_sticky_before_provider_io(tmp_path: Path) -> None:
    ledger = VideoCreateLedger(tmp_path / "state.db")
    action = _video_action()
    key = ledger.claim(action)
    assert ledger.status(key) == "RECORDED"
    assert ledger.begin_create(key) is True
    assert ledger.status(key) == "WRITE_UNCERTAIN"
    assert ledger.begin_create(key) is False
    assert ledger.marker(key) == f"Dialog-Action-Key: video-create:{key}"


class VideoHttp:
    def __init__(self, pages: list[list[dict[str, object]]], details: dict[int, dict[str, object]]):
        self.pages = pages
        self.details = details
        self.requests: list[tuple[str, str, bytes | None]] = []

    def request(self, method, url, *, headers=None, body=None):
        self.requests.append((method, url, body))
        if method == "GET" and "/projects/2/tasks" in url:
            page = int(url.split("page=", 1)[1].split("&", 1)[0])
            items = self.pages[page - 1]
            return 200, {
                "items": items,
                "page": page,
                "total_pages": len(self.pages),
                "total": sum(len(value) for value in self.pages),
            }
        if method == "GET" and "/tasks/" in url:
            task_id = int(url.rsplit("/", 1)[1])
            return 200, self.details[task_id]
        raise AssertionError((method, url, body))


def _candidate(task_id: int, marker: str, **overrides: object) -> dict[str, object]:
    value: dict[str, object] = {
        "id": task_id,
        "project_id": 2,
        "title": "Exact Video Title",
        "due_date": "2027-01-10T00:00:00Z",
        "description": marker,
        "created_by": {"id": 2},
    }
    value.update(overrides)
    return value


def _video_client(http: VideoHttp) -> VikunjaV2Client:
    return VikunjaV2Client(
        "http://127.0.0.1:3456",
        "token",
        project_id=3,
        view_id=16,
        video_project_id=2,
        video_view_id=9,
        video_bucket_id=7,
        http=http,
        write_gate=lambda _operation: None,
    )


def test_video_create_reconciliation_requires_one_exact_candidate_across_all_pages() -> None:
    action = _video_action()
    marker = action.marker
    exact = _candidate(51, marker)
    similar = _candidate(52, "unrelated", title="Exact Video Title Extended")
    http = VideoHttp([[similar], [exact]], {51: exact, 52: similar})
    assert _video_client(http).reconcile_video_create(action) == exact
    assert sum("/projects/2/tasks" in url for _method, url, _body in http.requests) == 2


@pytest.mark.parametrize(
    "pages,details,reason",
    [
        ([[]], {}, "video_create_not_visible"),
        (
            [[_candidate(51, _video_action().marker), _candidate(52, _video_action().marker)]],
            {
                51: _candidate(51, _video_action().marker),
                52: _candidate(52, _video_action().marker),
            },
            "video_create_ambiguous",
        ),
        (
            [
                [
                    _candidate(51, _video_action().marker),
                    _candidate(52, _video_action().marker, due_date="2027-01-11"),
                ]
            ],
            {
                51: _candidate(51, _video_action().marker),
                52: _candidate(52, _video_action().marker, due_date="2027-01-11"),
            },
            "video_create_contradiction",
        ),
        (
            [[_candidate(51, "unrelated", title="Exact Video Title similar")]],
            {51: _candidate(51, "unrelated", title="Exact Video Title similar")},
            "video_create_not_visible",
        ),
    ],
)
def test_video_create_reconciliation_never_fuzzy_adopts_zero_multiple_stale_or_similar(
    pages, details, reason
) -> None:
    with pytest.raises(VikunjaError, match=reason):
        _video_client(VideoHttp(pages, details)).reconcile_video_create(_video_action())


def test_video_create_reconciliation_rejects_list_get_identity_drift() -> None:
    action = _video_action()
    listed = _candidate(51, action.marker)
    changed = _candidate(51, action.marker, title="Changed after list")
    with pytest.raises(VikunjaError, match="video_create_contradiction"):
        _video_client(VideoHttp([[listed]], {51: changed})).reconcile_video_create(action)
