"""Read-only 30-day Gmail classification report.

Fetches metadata and a bounded plain-text excerpt, classifies, and prints only
counts plus a checkpoint hash. It never writes to Vikunja or logs mail text.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps/api"))

from app.coop_window.classifier import (
    WindowMessage,
    classify_window,
    redact_report,
    require_window_days,
)
from app.ingestion.gmail import GMAIL_API, GmailClient, GmailConfig

_LIST_FIELDS = "messages(id),nextPageToken"
_META_FIELDS = "id,threadId,labelIds,internalDate,snippet,payload(headers)"
_HEADER_NAMES = frozenset({"from", "to", "subject", "list-unsubscribe"})
_TAG = re.compile(r"<[^>]+>")
_GMAIL_API = GMAIL_API  # documented read-only endpoint; GET only via GmailClient


def _header(headers: list[dict[str, Any]], name: str) -> str:
    for header in headers:
        if str(header.get("name", "")).casefold() == name:
            value = header.get("value", "")
            return value if isinstance(value, str) else ""
    return ""


def _plain_excerpt(payload: dict[str, Any], limit: int = 4000) -> str:
    """First inline text/plain part, tags stripped, bounded. Never logged."""
    stack = [payload]
    while stack:
        part = stack.pop(0)
        mime = str(part.get("mimeType", ""))
        body = part.get("body")
        data = body.get("data") if isinstance(body, dict) else None
        if mime == "text/plain" and isinstance(data, str) and data:
            import base64

            raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
            text = raw.decode("utf-8", "replace")
            return _TAG.sub(" ", text)[:limit]
        nested = part.get("parts")
        if isinstance(nested, list):
            stack.extend(item for item in nested if isinstance(item, dict))
    return ""


def _session(config: GmailConfig) -> tuple[GmailClient, str]:
    """Refresh and keep GET-only. Profile 403 is not a write and must not abort."""
    client = GmailClient(config)
    form = urllib.parse.urlencode(
        {
            "client_id": config.client_id,
            "client_secret": config.client_secret,
            "refresh_token": config.refresh_token,
            "grant_type": "refresh_token",
        }
    ).encode()
    status, token_payload = client._json(
        "POST",
        "https://oauth2.googleapis.com/token",
        body=form,
        content_type="application/x-www-form-urlencoded",
    )
    token = (
        token_payload.get("access_token") if isinstance(token_payload, dict) else None
    )
    if status != 200 or not isinstance(token, str) or not token:
        raise RuntimeError("gmail_auth_unavailable")
    return client, token


def _get(
    client: GmailClient, path: str, params: dict[str, str], token: str
) -> dict[str, Any]:
    for attempt in range(6):
        status, payload = client._get(path, params, token)
        if status == 204:
            return {}
        if status in {403, 429} and attempt < 5:
            time.sleep(2 + attempt)
            continue
        if status != 200:
            raise RuntimeError("gmail_metadata_unavailable")
        return payload
    raise RuntimeError("gmail_metadata_unavailable")


def collect_window(days: int = 30) -> dict[str, object]:
    """Classify every message in the last `days` days. Read-only."""
    require_window_days(days)
    config = GmailConfig.from_env()
    client, token = _session(config)
    query = f"newer_than:{days}d -in:chats -in:spam -in:trash"
    message_ids: list[str] = []
    page_token: str | None = None
    seen_pages: set[str] = set()
    while True:
        params = {"q": query, "maxResults": "500", "fields": _LIST_FIELDS}
        if page_token is not None:
            params["pageToken"] = page_token
        payload = _get(client, "messages", params, token)
        messages = payload.get("messages", [])
        if isinstance(messages, list):
            for item in messages:
                if isinstance(item, dict) and isinstance(item.get("id"), str):
                    message_ids.append(item["id"])
        raw_next = payload.get("nextPageToken")
        if not isinstance(raw_next, str) or not raw_next or raw_next in seen_pages:
            break
        seen_pages.add(raw_next)
        page_token = raw_next
    window: list[WindowMessage] = []
    for message_id in message_ids:
        safe_id = urllib.parse.quote(message_id, safe="")
        payload = _get(
            client,
            f"messages/{safe_id}",
            {"format": "metadata", "fields": _META_FIELDS},
            token,
        )
        headers = payload.get("payload", {}).get("headers", [])
        if not isinstance(headers, list):
            headers = []
        labels = payload.get("labelIds", [])
        if not isinstance(labels, list):
            labels = []
        window.append(
            WindowMessage(
                message_id=str(payload.get("id", "")),
                thread_id=str(payload.get("threadId", "")),
                sender=_header(headers, "from"),
                recipient=_header(headers, "to"),
                subject=_header(headers, "subject"),
                text=str(payload.get("snippet", "")),
                labels=tuple(str(label) for label in labels),
                has_attachments=False,
                internal_date_ms=int(payload.get("internalDate", "0") or 0),
                list_unsubscribe=bool(_header(headers, "list-unsubscribe")),
            )
        )
    decisions = classify_window(window, known_thread_ids=frozenset())
    report = redact_report(decisions, discovered=len(message_ids))
    reasons: dict[str, int] = {}
    for decision in decisions:
        reasons[decision.reason] = reasons.get(decision.reason, 0) + 1
    report["reasons"] = reasons
    return report


def main() -> int:
    """Print the redacted report. Never prints addresses or subjects."""
    if os.environ.get("GMAIL_WINDOW_CLASSIFY_ARMED") != "true":
        print(json.dumps({"outcome": "NOT_STARTED"}))
        return 2
    report = collect_window(30)
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
