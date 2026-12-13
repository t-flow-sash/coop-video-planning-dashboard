"""Productive Gmail reply transport.

OAuth refresh stays in-process. Tokens and recipient addresses are never logged.
A timeout after a possible commit is reconciled, never blindly retried.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import getaddresses, parseaddr
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from app.vikunja_agent_bridge.safety import GmailCredentialSnapshot

logger = logging.getLogger(__name__)

GMAIL_API = "https://gmail.googleapis.com/gmail/v1/users/me"
TOKEN_URL = "https://oauth2.googleapis.com/token"


def gmail_operation_class(method: str, url: str) -> str:
    if method == "POST" and url == TOKEN_URL:
        return "authentication_exchange"
    if method == "GET" and url.startswith(f"{GMAIL_API}/"):
        return "provider_read"
    if method == "POST" and url == f"{GMAIL_API}/messages/send":
        return "external_business_mutation"
    return "unclassified"


class GmailSendError(RuntimeError):
    """Fail-closed send outcome. Message is a stable code, never a secret."""


class HttpTransport(Protocol):
    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
    ) -> tuple[int, dict[str, object]]: ...


class UrllibTransport:
    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
    ) -> tuple[int, dict[str, object]]:
        import urllib.error
        import urllib.request

        request = urllib.request.Request(url, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                raw = response.read()
                status = response.status
        except urllib.error.HTTPError as error:
            raw = error.read()
            status = error.code
        except (urllib.error.URLError, TimeoutError) as error:
            raise GmailSendError("SEND_UNCERTAIN") from error
        try:
            payload = json.loads(raw.decode()) if raw else {}
        except (UnicodeError, json.JSONDecodeError) as error:
            raise GmailSendError("SEND_UNCERTAIN") from error
        if not isinstance(payload, dict):
            raise GmailSendError("gmail_response_invalid")
        return status, payload


@dataclass(frozen=True)
class SentProof:
    message_id: str
    thread_id: str
    verified: bool


@dataclass(frozen=True)
class ReplyContext:
    message_id: str
    thread_id: str
    recipient: str
    subject: str
    in_reply_to: str
    references: str


def payload_digest(body: str) -> str:
    return hashlib.sha256(body.encode()).hexdigest()


def _header(payload: dict[str, object], name: str) -> str:
    headers = payload.get("headers")
    if not isinstance(headers, list):
        return ""
    for item in headers:
        if isinstance(item, dict) and str(item.get("name", "")).lower() == name.lower():
            value = item.get("value")
            return value if isinstance(value, str) else ""
    return ""


def _body_text(payload: dict[str, object]) -> str:
    body = payload.get("body")
    if isinstance(body, dict) and isinstance(body.get("data"), str):
        padded = body["data"] + "=" * (-len(body["data"]) % 4)
        return base64.urlsafe_b64decode(padded.encode()).decode(errors="replace")
    parts = payload.get("parts")
    if isinstance(parts, list):
        for part in parts:
            if isinstance(part, dict):
                text = _body_text(part)
                if text:
                    return text
    return ""


class HttpGmailTransport:
    def __init__(
        self,
        http: HttpTransport | None = None,
        token_path: str | None = None,
        *,
        credential_snapshot: GmailCredentialSnapshot | None = None,
        expected_credential_digest: str | None = None,
    ) -> None:
        self._http = http or UrllibTransport()
        self._token_path = token_path or os.environ.get("GMAIL_AUTHORIZED_USER_PATH", "")
        if credential_snapshot is None:
            from app.vikunja_agent_bridge.safety import gmail_credential_snapshot

            values = dict(os.environ)
            if token_path is not None:
                values["GMAIL_AUTHORIZED_USER_PATH"] = token_path
            credential_snapshot = gmail_credential_snapshot(values)
        self._credential_snapshot: GmailCredentialSnapshot | None = credential_snapshot
        self._expected_credential_digest = expected_credential_digest or credential_snapshot.digest
        self._access_token: str | None = None

    def _request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
    ) -> tuple[int, dict[str, object]]:
        if gmail_operation_class(method, url) == "unclassified":
            raise GmailSendError("gmail_operation_unclassified")
        return self._http.request(method, url, headers=headers, body=body)

    def _credentials(self) -> dict[str, str]:
        snapshot = self._credential_snapshot
        if snapshot is None:
            raise GmailSendError("gmail_credentials_missing")
        observed = hashlib.sha256(snapshot.canonical).hexdigest()
        if observed != snapshot.digest or observed != self._expected_credential_digest:
            raise GmailSendError("gmail_credential_binding_drift")
        return {
            "client_id": snapshot.client_id,
            "client_secret": snapshot.client_secret,
            "refresh_token": snapshot.refresh_token,
        }

    def _refresh(self) -> str:
        if self._access_token:
            return self._access_token
        creds = self._credentials()
        body = urllib_encode(
            {
                "client_id": creds["client_id"],
                "client_secret": creds["client_secret"],
                "refresh_token": creds["refresh_token"],
                "grant_type": "refresh_token",
            }
        )
        self._credential_snapshot = None
        del creds
        try:
            status, payload = self._request(
                "POST",
                TOKEN_URL,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                body=body,
            )
        except TimeoutError as error:
            raise GmailSendError("oauth_refresh_failed") from error
        token = payload.get("access_token")
        if status != 200 or not isinstance(token, str) or not token:
            logger.warning("gmail_oauth_refresh_failed status=%s", status)
            raise GmailSendError("oauth_refresh_failed")
        self._access_token = token
        return token

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._refresh()}", "Accept": "application/json"}

    def access_token(self) -> str:
        """Return a token only after the configured Google account is attested."""
        self._attest_account()
        return self._refresh()

    def _attest_account(self) -> None:
        expected = os.environ.get("GMAIL_ACCOUNT_SHA256", "")
        if len(expected) != 64 or any(
            character not in "0123456789abcdef" for character in expected
        ):
            raise GmailSendError("gmail_account_fingerprint_invalid")
        status, payload = self._request("GET", f"{GMAIL_API}/profile", headers=self._auth_headers())
        address = payload.get("emailAddress")
        if status != 200 or not isinstance(address, str):
            raise GmailSendError("gmail_profile_failed")
        observed = hashlib.sha256(address.strip().casefold().encode()).hexdigest()
        if observed != expected:
            raise GmailSendError("gmail_account_mismatch")

    @staticmethod
    def _single_mailbox(value: str) -> str:
        if "\r" in value or "\n" in value or ":;" in value:
            raise GmailSendError("gmail_sender_invalid")
        parsed = getaddresses([value])
        if len(parsed) != 1 or not parsed[0][1] or "@" not in parsed[0][1]:
            raise GmailSendError("gmail_sender_invalid")
        return parsed[0][1].casefold()

    def reply_context(self, message_id: str) -> ReplyContext:
        self._attest_account()
        message = self._get_message(message_id, full=True)
        if message is None or message.get("id") != message_id:
            raise GmailSendError("gmail_inbound_missing")
        thread_id = message.get("threadId")
        mime = message.get("payload")
        if not isinstance(thread_id, str) or not thread_id or not isinstance(mime, dict):
            raise GmailSendError("gmail_inbound_invalid")
        recipient = self._single_mailbox(_header(mime, "From"))
        reply_to = _header(mime, "Reply-To")
        if reply_to and self._single_mailbox(reply_to) != recipient:
            raise GmailSendError("gmail_reply_to_mismatch")
        source_subject = _header(mime, "Subject").strip()
        subject = (
            source_subject
            if source_subject.casefold().startswith("re:")
            else f"Re: {source_subject}"
        )
        in_reply_to = _header(mime, "Message-ID").strip()
        if not in_reply_to:
            raise GmailSendError("gmail_message_id_missing")
        prior = _header(mime, "References").strip()
        references = f"{prior} {in_reply_to}".strip()
        return ReplyContext(message_id, thread_id, recipient, subject, in_reply_to, references)

    def _get_message(
        self, message_id: str, *, full: bool, required: bool = False
    ) -> dict[str, object] | None:
        fmt = "full" if full else "metadata"
        status, payload = self._request(
            "GET",
            f"{GMAIL_API}/messages/{message_id}?format={fmt}",
            headers=self._auth_headers(),
        )
        if status != 200:
            if required:
                raise GmailSendError("gmail_sent_candidate_unavailable")
            return None
        if payload.get("id") != message_id:
            if required:
                raise GmailSendError("gmail_sent_candidate_invalid")
            return None
        return payload

    def readback(self, message_id: str) -> SentProof:
        payload = self._get_message(message_id, full=True)
        if payload is None:
            return SentProof(message_id, "", False)
        labels = payload.get("labelIds")
        verified = (
            isinstance(labels, list)
            and "SENT" in labels
            and isinstance(payload.get("threadId"), str)
            and bool(payload.get("threadId"))
        )
        thread = payload.get("threadId")
        return SentProof(message_id, thread if isinstance(thread, str) else "", verified)

    def reconcile(
        self,
        *,
        thread_id: str,
        recipient: str,
        subject: str,
        body: str,
        draft_id: str,
        approval_id: str,
        in_reply_to: str = "",
        references: str = "",
        inbound_id: str = "",
        message_id: str | None = None,
    ) -> SentProof | None:
        candidates: list[str] = [message_id] if message_id else []
        if not candidates:
            query = f"in:sent {draft_id} {approval_id}"
            page_token: str | None = None
            seen_tokens: set[str] = set()
            result_size_estimate = 0
            for _page in range(100):
                url = f"{GMAIL_API}/messages?q={urllib_quote(query)}"
                if page_token is not None:
                    url += f"&pageToken={urllib_quote(page_token)}"
                status, listing = self._request(
                    "GET",
                    url,
                    headers=self._auth_headers(),
                )
                if status != 200:
                    raise GmailSendError("gmail_sent_search_failed")
                rows = listing.get("messages", [])
                if not isinstance(rows, list):
                    raise GmailSendError("gmail_sent_search_invalid")
                estimate = listing.get("resultSizeEstimate", 0)
                if not isinstance(estimate, int) or isinstance(estimate, bool) or estimate < 0:
                    raise GmailSendError("gmail_sent_search_invalid")
                result_size_estimate = max(result_size_estimate, estimate)
                page_ids: list[str] = []
                for row in rows:
                    if (
                        not isinstance(row, dict)
                        or set(row) - {"id", "threadId"}
                        or not isinstance(row.get("id"), str)
                        or not row["id"]
                    ):
                        raise GmailSendError("gmail_sent_search_invalid")
                    page_ids.append(row["id"])
                if len(page_ids) != len(set(page_ids)) or any(
                    candidate in candidates for candidate in page_ids
                ):
                    raise GmailSendError("gmail_sent_search_invalid")
                candidates.extend(page_ids)
                next_token = listing.get("nextPageToken")
                if next_token is None:
                    if len(candidates) < result_size_estimate:
                        raise GmailSendError("gmail_sent_search_incomplete")
                    break
                if not isinstance(next_token, str) or not next_token or next_token in seen_tokens:
                    raise GmailSendError("gmail_sent_search_invalid")
                seen_tokens.add(next_token)
                page_token = next_token
            else:
                raise GmailSendError("gmail_sent_search_incomplete")
        matches = [
            candidate
            for candidate in candidates
            if self._matches(
                candidate,
                thread_id,
                recipient,
                subject,
                body,
                draft_id,
                approval_id,
                in_reply_to,
                references,
                inbound_id,
            )
        ]
        if len(matches) > 1:
            raise GmailSendError("REVIEW")
        if not matches:
            return None
        return SentProof(matches[0], thread_id, True)

    def _matches(
        self,
        message_id: str,
        thread_id: str,
        recipient: str,
        subject: str,
        body: str,
        draft_id: str,
        approval_id: str,
        in_reply_to: str,
        references: str,
        inbound_id: str,
    ) -> bool:
        payload = self._get_message(message_id, full=True, required=True)
        if payload is None:
            raise GmailSendError("gmail_sent_candidate_unavailable")
        if payload.get("threadId") != thread_id:
            return False
        labels = payload.get("labelIds")
        if not isinstance(labels, list) or any(not isinstance(item, str) for item in labels):
            raise GmailSendError("gmail_sent_candidate_invalid")
        if "SENT" not in labels:
            return False
        mime = payload.get("payload")
        if not isinstance(mime, dict):
            raise GmailSendError("gmail_sent_candidate_invalid")
        observed_recipient = parseaddr(_header(mime, "To"))[1].casefold()
        if observed_recipient != recipient.casefold():
            return False
        if _header(mime, "Subject") != subject:
            return False
        if _header(mime, "X-TFlow-Draft-ID") != draft_id:
            return False
        if _header(mime, "X-TFlow-Approval-ID") != approval_id:
            return False
        if in_reply_to and _header(mime, "In-Reply-To") != in_reply_to:
            return False
        if references and _header(mime, "References") != references:
            return False
        if inbound_id and _header(mime, "X-TFlow-Inbound-ID") != inbound_id:
            return False
        return payload_digest(_body_text(mime).replace("\r\n", "\n").strip()) == payload_digest(
            body.strip()
        )

    def send_reply(
        self,
        *,
        thread_id: str,
        recipient: str,
        subject: str,
        body: str,
        in_reply_to: str,
        references: str,
        draft_id: str,
        approval_id: str,
        inbound_id: str = "",
        pre_reconciled: bool = False,
    ) -> str:
        if not pre_reconciled:
            existing = self.reconcile(
                thread_id=thread_id,
                recipient=recipient,
                subject=subject,
                body=body,
                draft_id=draft_id,
                approval_id=approval_id,
                in_reply_to=in_reply_to,
                references=references,
                inbound_id=inbound_id,
            )
            if existing is not None:
                return existing.message_id
        message = EmailMessage()
        message["To"] = recipient
        message["Subject"] = subject
        message["In-Reply-To"] = in_reply_to
        message["References"] = references
        message["X-TFlow-Draft-ID"] = draft_id
        message["X-TFlow-Approval-ID"] = approval_id
        if inbound_id:
            message["X-TFlow-Inbound-ID"] = inbound_id
        message.set_content(body)
        raw = base64.urlsafe_b64encode(message.as_bytes()).rstrip(b"=").decode("ascii")
        encoded = json.dumps({"raw": raw, "threadId": thread_id}, separators=(",", ":")).encode()
        try:
            status, response = self._request(
                "POST",
                f"{GMAIL_API}/messages/send",
                headers={**self._auth_headers(), "Content-Type": "application/json"},
                body=encoded,
            )
        except (TimeoutError, GmailSendError) as error:
            recovered = self.reconcile(
                thread_id=thread_id,
                recipient=recipient,
                subject=subject,
                body=body,
                draft_id=draft_id,
                approval_id=approval_id,
                in_reply_to=in_reply_to,
                references=references,
                inbound_id=inbound_id,
            )
            if recovered is None:
                raise GmailSendError("SEND_UNCERTAIN") from error
            return recovered.message_id
        message_id = response.get("id")
        if status != 200 or not isinstance(message_id, str):
            recovered = self.reconcile(
                thread_id=thread_id,
                recipient=recipient,
                subject=subject,
                body=body,
                draft_id=draft_id,
                approval_id=approval_id,
                in_reply_to=in_reply_to,
                references=references,
                inbound_id=inbound_id,
            )
            if recovered is None:
                raise GmailSendError("SEND_UNCERTAIN")
            return recovered.message_id
        proof = self.readback(message_id)
        if not proof.verified or proof.thread_id != thread_id:
            raise GmailSendError("SEND_UNCERTAIN")
        if not self._matches(
            message_id,
            thread_id,
            recipient,
            subject,
            body,
            draft_id,
            approval_id,
            in_reply_to,
            references,
            inbound_id,
        ):
            raise GmailSendError("SEND_UNCERTAIN")
        return message_id


def urllib_encode(values: dict[str, str]) -> bytes:
    import urllib.parse

    return urllib.parse.urlencode(values).encode()


def urllib_quote(value: str) -> str:
    import urllib.parse

    return urllib.parse.quote(value)
