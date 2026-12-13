from __future__ import annotations

import base64
import hashlib
import json
import logging
from email import message_from_bytes

import pytest

from app.vikunja_agent_bridge.gmail_transport import (
    GMAIL_API,
    TOKEN_URL,
    GmailSendError,
    HttpGmailTransport,
    SentProof,
    gmail_operation_class,
)
from app.vikunja_agent_bridge.safety import gmail_credential_snapshot

pytestmark = pytest.mark.no_db


class FakeHttp:
    def __init__(self, routes: dict[tuple[str, str], tuple[int, dict[str, object]]]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, str, bytes | None]] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
    ) -> tuple[int, dict[str, object]]:
        self.calls.append((method, url, body))
        key = next(
            (item for item in self.routes if item[0] == method and (item[1] in url)),
            None,
        )
        if key is None:
            return 404, {}
        return self.routes[key]


def _token(tmp_path) -> str:
    path = tmp_path / "token.json"
    path.write_text(
        json.dumps(
            {
                "client_id": "client",
                "client_secret": "secret-value",
                "refresh_token": "refresh-value",
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        ),
        encoding="utf-8",
    )
    path.chmod(0o600)
    return str(path)


def test_refresh_uses_only_activation_attested_credential_snapshot(
    tmp_path, monkeypatch, caplog
) -> None:
    path = _token(tmp_path)
    environment = {
        "GMAIL_AUTHORIZED_USER_PATH": path,
        "DIALOG_CREDENTIAL_MODE": "600",
    }
    snapshot = gmail_credential_snapshot(environment)
    replacement = {
        "client_id": "replacement-client",
        "client_secret": "replacement-secret",
        "refresh_token": "replacement-refresh",
    }
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(replacement, handle)
    http = FakeHttp({("POST", "/token"): (200, {"access_token": "access-1"})})
    transport = HttpGmailTransport(
        http=http,
        credential_snapshot=snapshot,
        expected_credential_digest=snapshot.digest,
    )

    with caplog.at_level(logging.DEBUG):
        assert transport._refresh() == "access-1"

    request = next(body for method, url, body in http.calls if method == "POST" and "/token" in url)
    assert request is not None
    assert b"client_id=client" in request
    assert b"secret-value" in request
    assert b"refresh-value" in request
    assert b"replacement" not in request
    assert "secret-value" not in caplog.text
    assert "refresh-value" not in caplog.text


def _sent(
    message_id: str = "msg-1", *, recipient: str = "partner@example.test"
) -> dict[str, object]:
    raw = (
        b"To: partner@example.test\r\n"
        b"Subject: Re: Kooperation\r\n"
        b"In-Reply-To: <in-1@mail>\r\n"
        b"References: <in-1@mail>\r\n"
        b"X-TFlow-Draft-ID: draft-1\r\n"
        b"X-TFlow-Approval-ID: approval-1\r\n"
        b"\r\n"
        b"Hallo\r\n"
    )
    if recipient != "partner@example.test":
        raw = raw.replace(b"partner@example.test", recipient.encode())
    return {
        "id": message_id,
        "threadId": "thread-1",
        "labelIds": ["SENT"],
        "payload": {
            "headers": [
                {"name": "To", "value": recipient},
                {"name": "Subject", "value": "Re: Kooperation"},
                {"name": "In-Reply-To", "value": "<in-1@mail>"},
                {"name": "References", "value": "<in-1@mail>"},
                {"name": "X-TFlow-Draft-ID", "value": "draft-1"},
                {"name": "X-TFlow-Approval-ID", "value": "approval-1"},
            ],
            "body": {"data": base64.urlsafe_b64encode(b"Hallo").decode()},
        },
        "raw": base64.urlsafe_b64encode(raw).decode(),
    }


def test_oauth_refresh_is_authentication_not_business_mutation() -> None:
    assert gmail_operation_class("POST", TOKEN_URL) == "authentication_exchange"
    assert (
        gmail_operation_class("POST", f"{GMAIL_API}/messages/send") == "external_business_mutation"
    )
    assert gmail_operation_class("POST", f"{GMAIL_API}/drafts") == "unclassified"


def test_send_uses_thread_reply_headers_and_verifies_sent(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GMAIL_AUTHORIZED_USER_PATH", _token(tmp_path))
    http = FakeHttp(
        {
            ("POST", "/token"): (200, {"access_token": "access-1"}),
            ("GET", "/messages?q="): (200, {"messages": []}),
            ("POST", "/messages/send"): (200, {"id": "msg-1", "threadId": "thread-1"}),
            ("GET", "/messages/msg-1"): (200, _sent()),
        }
    )
    transport = HttpGmailTransport(http=http)

    message_id = transport.send_reply(
        thread_id="thread-1",
        recipient="partner@example.test",
        subject="Re: Kooperation",
        body="Hallo",
        in_reply_to="<in-1@mail>",
        references="<in-1@mail>",
        draft_id="draft-1",
        approval_id="approval-1",
    )

    assert message_id == "msg-1"
    send = next(
        call for call in http.calls if call[0] == "POST" and call[1].endswith("/messages/send")
    )
    raw = json.loads(send[2] or b"{}")
    decoded = message_from_bytes(base64.urlsafe_b64decode(raw["raw"] + "=="))
    assert raw["threadId"] == "thread-1"
    assert decoded["To"] == "partner@example.test"
    assert decoded["X-TFlow-Draft-ID"] == "draft-1"
    assert transport.readback("msg-1").verified is True


def test_timeout_without_evidence_is_uncertain_and_not_retried(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GMAIL_AUTHORIZED_USER_PATH", _token(tmp_path))

    class TimingOut(FakeHttp):
        def request(self, method, url, *, headers=None, body=None):
            if method == "POST" and "/messages/send" in url:
                self.calls.append((method, url, body))
                raise TimeoutError("lost")
            return super().request(method, url, headers=headers, body=body)

    http = TimingOut(
        {
            ("POST", "/token"): (200, {"access_token": "access-1"}),
            ("GET", "/messages?q="): (200, {"messages": []}),
        }
    )
    transport = HttpGmailTransport(http=http)

    with pytest.raises(GmailSendError, match="SEND_UNCERTAIN"):
        transport.send_reply(
            thread_id="thread-1",
            recipient="partner@example.test",
            subject="Re: Kooperation",
            body="Hallo",
            in_reply_to="<in-1@mail>",
            references="<in-1@mail>",
            draft_id="draft-1",
            approval_id="approval-1",
        )

    assert sum(1 for call in http.calls if "/messages/send" in call[1]) == 1


def test_lost_ack_reconciles_exact_sent_message(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GMAIL_AUTHORIZED_USER_PATH", _token(tmp_path))
    http = FakeHttp(
        {
            ("POST", "/token"): (200, {"access_token": "access-1"}),
            ("GET", "/messages?q="): (200, {"messages": [{"id": "msg-9"}]}),
            ("GET", "/messages/msg-9"): (200, _sent("msg-9")),
        }
    )
    transport = HttpGmailTransport(http=http)

    found = transport.reconcile(
        thread_id="thread-1",
        recipient="partner@example.test",
        subject="Re: Kooperation",
        body="Hallo",
        draft_id="draft-1",
        approval_id="approval-1",
    )

    assert found is not None and found.message_id == "msg-9"
    assert found.verified is True


def test_reconcile_paginates_sent_search(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GMAIL_AUTHORIZED_USER_PATH", _token(tmp_path))

    class PagedHttp(FakeHttp):
        def request(self, method, url, *, headers=None, body=None):
            self.calls.append((method, url, body))
            if method == "POST" and "/token" in url:
                return 200, {"access_token": "access-1"}
            if method == "GET" and "/messages?q=" in url and "pageToken=next" not in url:
                return 200, {"messages": [], "nextPageToken": "next"}
            if method == "GET" and "pageToken=next" in url:
                return 200, {"messages": [{"id": "msg-9"}]}
            if method == "GET" and "/messages/msg-9" in url:
                return 200, _sent("msg-9")
            return super().request(method, url, headers=headers, body=body)

    transport = HttpGmailTransport(http=PagedHttp({}))

    found = transport.reconcile(
        thread_id="thread-1",
        recipient="partner@example.test",
        subject="Re: Kooperation",
        body="Hallo",
        draft_id="draft-1",
        approval_id="approval-1",
    )

    assert found is not None and found.message_id == "msg-9"


@pytest.mark.parametrize(
    ("second_page", "error"),
    [
        ((500, {}), "gmail_sent_search_failed"),
        ((200, {"messages": [{}]}), "gmail_sent_search_invalid"),
        ((200, {"messages": [{"id": ""}]}), "gmail_sent_search_invalid"),
    ],
)
def test_reconcile_never_treats_incomplete_or_malformed_pagination_as_absence(
    tmp_path, monkeypatch, second_page, error
) -> None:
    monkeypatch.setenv("GMAIL_AUTHORIZED_USER_PATH", _token(tmp_path))

    class BrokenPage(FakeHttp):
        def request(self, method, url, *, headers=None, body=None):
            self.calls.append((method, url, body))
            if method == "POST" and "/token" in url:
                return 200, {"access_token": "access-1"}
            if "pageToken=next" in url:
                return second_page
            if method == "GET" and "/messages?q=" in url:
                return 200, {"messages": [], "nextPageToken": "next"}
            return 404, {}

    http = BrokenPage({})
    with pytest.raises(GmailSendError, match=error):
        HttpGmailTransport(http=http).send_reply(
            thread_id="thread-1",
            recipient="partner@example.test",
            subject="Re: Kooperation",
            body="Hallo",
            in_reply_to="<in-1@mail>",
            references="<in-1@mail>",
            draft_id="draft-1",
            approval_id="approval-1",
        )
    assert not any(url.endswith("/messages/send") for method, url, _body in http.calls)


def test_reconcile_rejects_truncated_final_page(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GMAIL_AUTHORIZED_USER_PATH", _token(tmp_path))
    http = FakeHttp(
        {
            ("POST", "/token"): (200, {"access_token": "access-1"}),
            ("GET", "/messages?q="): (
                200,
                {"messages": [{"id": "msg-9"}], "resultSizeEstimate": 2},
            ),
        }
    )
    with pytest.raises(GmailSendError, match="gmail_sent_search_incomplete"):
        HttpGmailTransport(http=http).reconcile(
            thread_id="thread-1",
            recipient="partner@example.test",
            subject="Re: Kooperation",
            body="Hallo",
            draft_id="draft-1",
            approval_id="approval-1",
        )


def test_reconcile_rejects_duplicate_candidate_ids(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GMAIL_AUTHORIZED_USER_PATH", _token(tmp_path))
    http = FakeHttp(
        {
            ("POST", "/token"): (200, {"access_token": "access-1"}),
            ("GET", "/messages?q="): (
                200,
                {"messages": [{"id": "msg-9"}, {"id": "msg-9"}]},
            ),
        }
    )
    with pytest.raises(GmailSendError, match="gmail_sent_search_invalid"):
        HttpGmailTransport(http=http).reconcile(
            thread_id="thread-1",
            recipient="partner@example.test",
            subject="Re: Kooperation",
            body="Hallo",
            draft_id="draft-1",
            approval_id="approval-1",
        )


def test_reconcile_rejects_candidate_detail_failure(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GMAIL_AUTHORIZED_USER_PATH", _token(tmp_path))
    http = FakeHttp(
        {
            ("POST", "/token"): (200, {"access_token": "access-1"}),
            ("GET", "/messages?q="): (200, {"messages": [{"id": "msg-9"}]}),
            ("GET", "/messages/msg-9"): (503, {}),
        }
    )
    with pytest.raises(GmailSendError, match="gmail_sent_candidate_unavailable"):
        HttpGmailTransport(http=http).reconcile(
            thread_id="thread-1",
            recipient="partner@example.test",
            subject="Re: Kooperation",
            body="Hallo",
            draft_id="draft-1",
            approval_id="approval-1",
        )


def test_reconcile_does_not_refetch_verified_candidate(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GMAIL_AUTHORIZED_USER_PATH", _token(tmp_path))

    class SingleReadHttp(FakeHttp):
        candidate_reads = 0

        def request(self, method, url, *, headers=None, body=None):
            if method == "GET" and "/messages/msg-9" in url:
                self.candidate_reads += 1
                if self.candidate_reads > 1:
                    return 503, {}
            return super().request(method, url, headers=headers, body=body)

    http = SingleReadHttp(
        {
            ("POST", "/token"): (200, {"access_token": "access-1"}),
            ("GET", "/messages?q="): (200, {"messages": [{"id": "msg-9"}]}),
            ("GET", "/messages/msg-9"): (200, _sent("msg-9")),
        }
    )
    found = HttpGmailTransport(http=http).reconcile(
        thread_id="thread-1",
        recipient="partner@example.test",
        subject="Re: Kooperation",
        body="Hallo",
        draft_id="draft-1",
        approval_id="approval-1",
    )
    assert found == SentProof("msg-9", "thread-1", True)
    assert http.candidate_reads == 1


def test_multiple_exact_sent_matches_require_review(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GMAIL_AUTHORIZED_USER_PATH", _token(tmp_path))
    http = FakeHttp(
        {
            ("POST", "/token"): (200, {"access_token": "access-1"}),
            ("GET", "/messages?q="): (
                200,
                {"messages": [{"id": "msg-8"}, {"id": "msg-9"}]},
            ),
            ("GET", "/messages/msg-8"): (200, _sent("msg-8")),
            ("GET", "/messages/msg-9"): (200, _sent("msg-9")),
        }
    )

    with pytest.raises(GmailSendError, match="REVIEW"):
        HttpGmailTransport(http=http).reconcile(
            thread_id="thread-1",
            recipient="partner@example.test",
            subject="Re: Kooperation",
            body="Hallo",
            draft_id="draft-1",
            approval_id="approval-1",
        )


def test_wrong_recipient_is_not_a_delivery(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GMAIL_AUTHORIZED_USER_PATH", _token(tmp_path))
    http = FakeHttp(
        {
            ("POST", "/token"): (200, {"access_token": "access-1"}),
            ("GET", "/messages/msg-2"): (200, _sent("msg-2", recipient="other@example.test")),
        }
    )
    transport = HttpGmailTransport(http=http)

    found = transport.reconcile(
        thread_id="thread-1",
        recipient="partner@example.test",
        subject="Re: Kooperation",
        body="Hallo",
        draft_id="draft-1",
        approval_id="approval-1",
        message_id="msg-2",
    )

    assert found is None or found.verified is False


def test_token_and_address_never_appear_in_logs(tmp_path, monkeypatch, caplog) -> None:
    monkeypatch.setenv("GMAIL_AUTHORIZED_USER_PATH", _token(tmp_path))
    http = FakeHttp({("POST", "/token"): (401, {})})
    transport = HttpGmailTransport(http=http)
    with caplog.at_level(logging.DEBUG), pytest.raises(GmailSendError):
        transport.send_reply(
            thread_id="thread-1",
            recipient="partner@example.test",
            subject="Re: Kooperation",
            body="Hallo",
            in_reply_to="<in-1@mail>",
            references="<in-1@mail>",
            draft_id="draft-1",
            approval_id="approval-1",
        )
    rendered = caplog.text
    assert "secret-value" not in rendered
    assert "refresh-value" not in rendered
    assert "partner@example.test" not in rendered
    assert hashlib.sha256(b"probe").hexdigest()


def test_reply_context_attests_account_and_reads_latest_inbound(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GMAIL_AUTHORIZED_USER_PATH", _token(tmp_path))
    account = "owner@example.test"
    monkeypatch.setenv("GMAIL_ACCOUNT_SHA256", hashlib.sha256(account.encode()).hexdigest())
    inbound = {
        "id": "in-1",
        "threadId": "thread-1",
        "payload": {
            "headers": [
                {"name": "From", "value": "Partner <partner@example.test>"},
                {"name": "Subject", "value": "Kooperation"},
                {"name": "Message-ID", "value": "<in-1@mail>"},
                {"name": "References", "value": "<older@mail>"},
            ],
            "body": {"data": ""},
        },
    }
    http = FakeHttp(
        {
            ("POST", "/token"): (200, {"access_token": "access-1"}),
            ("GET", "/profile"): (200, {"emailAddress": account}),
            ("GET", "/messages/in-1"): (200, inbound),
        }
    )

    context = HttpGmailTransport(http=http).reply_context("in-1")

    assert context.recipient == "partner@example.test"
    assert context.thread_id == "thread-1"
    assert context.subject == "Re: Kooperation"
    assert context.in_reply_to == "<in-1@mail>"
    assert context.references == "<older@mail> <in-1@mail>"


def test_reply_context_blocks_wrong_account_fingerprint(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GMAIL_AUTHORIZED_USER_PATH", _token(tmp_path))
    monkeypatch.setenv("GMAIL_ACCOUNT_SHA256", "a" * 64)
    http = FakeHttp(
        {
            ("POST", "/token"): (200, {"access_token": "access-1"}),
            ("GET", "/profile"): (200, {"emailAddress": "owner@example.test"}),
        }
    )

    with pytest.raises(GmailSendError, match="gmail_account_mismatch"):
        HttpGmailTransport(http=http).reply_context("in-1")
