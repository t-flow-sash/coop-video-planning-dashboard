from __future__ import annotations

import base64
import hashlib
import json
from email import message_from_bytes
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import app.due_confirmation.delivery as delivery_module
from app.due_confirmation.core import DispatchPayload
from app.due_confirmation.delivery import GmailDelivery

pytestmark = pytest.mark.no_db


class FakeClient:
    def __init__(self) -> None:
        self.request: tuple[str, str, str, bytes, str] | None = None

    def authorize(self) -> SimpleNamespace:
        return SimpleNamespace(access_token="test-token")

    def _json(
        self, method: str, url: str, *, token: str, body: bytes, content_type: str
    ) -> tuple[int, dict[str, str]]:
        self.request = (method, url, token, body, content_type)
        return 200, {"id": "gmail-message-id"}


def payload() -> DispatchPayload:
    return DispatchPayload(
        action_key="a" * 64,
        account="creator@example.test",
        thread_id="thread-1",
        recipient="partner@example.test",
        reply_to_message_id="<inbound@example.test>",
        language="de",
        body="Hallo,\n\nder Termin ist 2026-03-10.\n\nViele Grüße\nSascha",
        rfc_message_id="<coop-action@due-confirmation.invalid>",
        reply_subject="Re: Video cooperation",
    )


def test_delivery_requires_exact_sha_arm_and_open_kill_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DUE_CONFIRMATION_ARMED", raising=False)
    monkeypatch.delenv("DUE_CONFIRMATION_APPROVED_SHA", raising=False)
    monkeypatch.delenv("IMAGE_SOURCE_REVISION", raising=False)
    with pytest.raises(ValueError, match="delivery_not_exact_sha_armed"):
        GmailDelivery()


def test_delivery_compares_approval_to_immutable_build_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    build_sha = tmp_path / "image-source-revision"
    build_sha.write_text("1" * 40)
    monkeypatch.setattr(delivery_module, "_BUILD_SHA_PATH", build_sha)
    monkeypatch.setenv("DUE_CONFIRMATION_ARMED", "true")
    monkeypatch.setenv("DUE_CONFIRMATION_KILL_SWITCH", "false")
    monkeypatch.setenv("DUE_CONFIRMATION_APPROVED_SHA", "2" * 40)

    with pytest.raises(ValueError, match="delivery_not_exact_sha_armed"):
        GmailDelivery()


def test_delivery_rejects_null_source_revision(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    build_sha = tmp_path / "image-source-revision"
    build_sha.write_text("0" * 40)
    monkeypatch.setattr(delivery_module, "_BUILD_SHA_PATH", build_sha)
    monkeypatch.setenv("DUE_CONFIRMATION_ARMED", "true")
    monkeypatch.setenv("DUE_CONFIRMATION_KILL_SWITCH", "false")
    monkeypatch.setenv("DUE_CONFIRMATION_APPROVED_SHA", "0" * 40)

    with pytest.raises(ValueError, match="delivery_not_exact_sha_armed"):
        GmailDelivery()


def test_delivery_binds_reply_headers_thread_recipient_and_event_key() -> None:
    delivery = GmailDelivery.__new__(GmailDelivery)
    client = FakeClient()
    cast(Any, delivery)._account = "creator@example.test"
    cast(Any, delivery)._client = client

    delivery.send(payload())

    assert client.request is not None
    method, url, token, body, content_type = client.request
    assert (method, token, content_type) == ("POST", "test-token", "application/json")
    assert url.endswith("/messages/send")
    request = json.loads(body)
    assert request["threadId"] == "thread-1"
    encoded = request["raw"] + "=" * (-len(request["raw"]) % 4)
    message = message_from_bytes(base64.urlsafe_b64decode(encoded))
    assert message["To"] == "partner@example.test"
    assert message["Subject"] == "Re: Video cooperation"
    assert message["In-Reply-To"] == "<inbound@example.test>"
    assert message["Message-ID"] == "<coop-action@due-confirmation.invalid>"
    assert message["X-Coop-Event-Key"] == "a" * 64
    assert message["X-Coop-Body-Digest"] == hashlib.sha256(payload().body.encode()).hexdigest()
    content = message.get_payload(decode=True)
    assert isinstance(content, bytes)
    assert content.decode().strip() == payload().body


def test_delivery_rejects_mapping_account_drift_before_authorization() -> None:
    delivery = GmailDelivery.__new__(GmailDelivery)
    client = FakeClient()
    cast(Any, delivery)._account = "different@example.test"
    cast(Any, delivery)._client = client

    with pytest.raises(RuntimeError, match="gmail_account_mismatch"):
        delivery.send(payload())

    assert client.request is None
