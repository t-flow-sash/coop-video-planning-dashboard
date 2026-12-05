"""Exact-SHA-gated Gmail delivery; never imported by the shadow CLI path."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import urllib.parse
from email.message import EmailMessage
from pathlib import Path
from typing import Protocol

from app.due_confirmation.core import DispatchPayload
from app.ingestion.gmail import GMAIL_API, GmailClient, GmailConfig, GmailHttpError

_SHA = re.compile(r"[0-9a-f]{40}\Z")
_NULL_SHA = "0" * 40
_BUILD_SHA_PATH = Path("/app/image-source-revision")


class Delivery(Protocol):
    def send(self, payload: DispatchPayload) -> None: ...


class GmailDelivery:
    """Production-only transport with immutable reviewed-revision gate."""

    def __init__(self) -> None:
        approved = os.environ.get("DUE_CONFIRMATION_APPROVED_SHA", "")
        if (
            os.environ.get("DUE_CONFIRMATION_ARMED") != "true"
            or os.environ.get("DUE_CONFIRMATION_KILL_SWITCH", "true") != "false"
            or _SHA.fullmatch(approved) is None
            or approved == _NULL_SHA
        ):
            raise ValueError("delivery_not_exact_sha_armed")
        try:
            running = _BUILD_SHA_PATH.read_text(encoding="ascii").strip()
        except (OSError, UnicodeError) as error:
            raise ValueError("delivery_build_sha_unavailable") from error
        if _SHA.fullmatch(running) is None or running == _NULL_SHA or approved != running:
            raise ValueError("delivery_not_exact_sha_armed")
        config = GmailConfig.from_env()
        self._account = config.account
        self._client = GmailClient(config)

    def send(self, payload: DispatchPayload) -> None:
        if payload.account.casefold() != self._account.casefold():
            raise RuntimeError("gmail_account_mismatch")
        authorized = self._client.authorize()
        message = EmailMessage()
        message["From"] = payload.account
        message["To"] = payload.recipient
        message["Subject"] = payload.reply_subject
        message["Message-ID"] = payload.rfc_message_id
        message["In-Reply-To"] = payload.reply_to_message_id
        message["References"] = payload.reply_to_message_id
        message["Content-Language"] = payload.language
        message["X-Coop-Event-Key"] = payload.action_key
        message["X-Coop-Body-Digest"] = hashlib.sha256(payload.body.encode()).hexdigest()
        message.set_content(payload.body)
        raw = base64.urlsafe_b64encode(message.as_bytes()).rstrip(b"=").decode("ascii")
        body = json.dumps(
            {"raw": raw, "threadId": payload.thread_id}, separators=(",", ":")
        ).encode()
        status, response = self._client._json(
            "POST",
            f"{GMAIL_API}/messages/send",
            token=authorized.access_token,
            body=body,
            content_type="application/json",
        )
        if status != 200 or not isinstance(response.get("id"), str):
            # Caller has already persisted SEND_UNCERTAIN and must reconcile by
            # deterministic Message-ID. This error never authorizes a retry.
            raise GmailHttpError("send_ack_uncertain")


def encoded_comment_event_key(action_key: str) -> str:
    return urllib.parse.quote(f"coop-due-confirmation:{action_key}", safe="")
