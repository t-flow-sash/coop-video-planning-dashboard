"""Window classifier: newsletters and automation never become a coop."""

from __future__ import annotations

import pytest

from app.coop_window.classifier import (
    ImportAction,
    WindowMessage,
    classify_message,
    classify_window,
    package_plan,
    redact_report,
    require_window_days,
)

pytestmark = pytest.mark.no_db


def test_report_has_counts_only() -> None:
    decisions = classify_window(
        (
            WindowMessage(
                message_id="m-secret",
                thread_id="t-secret",
                sender="nancy@kolect.ai",
                recipient="creator@tsh-social.com",
                subject="Kooperation geheim",
                text="Wir möchten eine Kooperation anbieten.",
                labels=("INBOX",),
                has_attachments=False,
                internal_date_ms=1_700_000_700_000,
            ),
        ),
        known_thread_ids=frozenset(),
    )
    report = redact_report(decisions, discovered=1)

    text = str(report)
    assert "kolect" not in text
    assert "geheim" not in text
    assert "tsh-social" not in text
    assert report["counts"]["CREATE"] == 1
    assert report["denominator"] == 1
    assert len(report["checkpoint_sha256"]) == 64


def test_finance_and_shipment_wording_cannot_create_a_coop() -> None:
    invoice = WindowMessage(
        message_id="m-inv",
        thread_id="t-inv",
        sender="billing@brand.example",
        recipient="creator@tsh-social.com",
        subject="Rechnung Kooperation",
        text="Anbei die Rechnung zur Kooperation. Bitte überweisen.",
        labels=("INBOX",),
        has_attachments=True,
        internal_date_ms=1_700_000_800_000,
    )
    shipment = WindowMessage(
        message_id="m-ship",
        thread_id="t-ship",
        sender="logistics@brand.example",
        recipient="creator@tsh-social.com",
        subject="Sendung",
        text="Wir möchten eine Kooperation anbieten und schicken das Produkt.",
        labels=("INBOX",),
        has_attachments=False,
        internal_date_ms=1_700_000_900_000,
    )

    assert classify_message(invoice).action is ImportAction.SKIP
    assert classify_message(shipment).action is ImportAction.SKIP


def test_list_unsubscribe_header_is_skip_even_without_body_marker() -> None:
    message = WindowMessage(
        message_id="m-list",
        thread_id="t-list",
        sender="hello@brand.example",
        recipient="creator@tsh-social.com",
        subject="Neues aus der Produktwelt",
        text="Schau dir unser neues Produkt an.",
        labels=("CATEGORY_PROMOTIONS",),
        has_attachments=False,
        internal_date_ms=1_700_001_000_000,
        list_unsubscribe=True,
    )

    decision = classify_message(message)

    assert decision.action is ImportAction.SKIP
    assert decision.reason == "automation_or_newsletter"


def test_automation_sender_prefixes_are_skip() -> None:
    for sender in ("noreply@brand.example", "no-reply@brand.example", "notifications@ci.example"):
        decision = classify_message(
            WindowMessage(
                message_id=f"m-{sender}",
                thread_id=f"t-{sender}",
                sender=sender,
                recipient="creator@tsh-social.com",
                subject="Status",
                text="Der Lauf ist fertig.",
                labels=("CATEGORY_UPDATES",),
                has_attachments=False,
                internal_date_ms=1_700_001_100_000,
            )
        )
        assert decision.action is ImportAction.SKIP


def test_natural_collaboration_ask_is_review_not_skip() -> None:
    message = WindowMessage(
        message_id="m-ask",
        thread_id="t-ask",
        sender="booker@agency.example",
        recipient="creator@tsh-social.com",
        subject="Zusammenarbeit",
        text="Hättest du Interesse an einer Zusammenarbeit für unser neues Produkt?",
        labels=("INBOX", "CATEGORY_PERSONAL"),
        has_attachments=False,
        internal_date_ms=1_700_001_200_000,
    )

    decision = classify_message(message)

    assert decision.action is ImportAction.REVIEW
    assert decision.reason == "uncertain_partnership"


def test_window_over_30_days_is_rejected() -> None:
    with pytest.raises(ValueError, match="window_too_wide"):
        require_window_days(31)


def test_package_master_has_no_direct_video_relation() -> None:
    plan = package_plan(
        master_key="pkg-aosu",
        deliverables=(
            {"key": "del-1", "video_kind": "dedicated", "video_parent_key": "ha-aosu"},
            {"key": "del-2", "video_kind": "integration", "video_parent_key": None},
        ),
    )

    assert plan.master_video_relation is None
    assert plan.deliverable_relations == (("del-1", "ha-aosu"),)
    assert plan.missing_parent_keys == ("del-2",)


def test_integration_offer_is_not_dedicated_video() -> None:
    message = WindowMessage(
        message_id="m-int",
        thread_id="t-int",
        sender="booker@agency.example",
        recipient="creator@tsh-social.com",
        subject="Kooperation",
        text="Wir möchten eine Kooperation anbieten: Integration in ein bestehendes Video.",
        labels=("INBOX",),
        has_attachments=False,
        internal_date_ms=1_700_000_600_000,
    )

    decision = classify_message(message)

    assert decision.action is ImportAction.CREATE
    assert decision.video_kind == "integration"


def test_duplicate_message_id_is_counted_once() -> None:
    message = WindowMessage(
        message_id="m-dup",
        thread_id="t-dup",
        sender="nancy@kolect.ai",
        recipient="creator@tsh-social.com",
        subject="Kooperation",
        text="Wir möchten eine Kooperation anbieten.",
        labels=("INBOX",),
        has_attachments=False,
        internal_date_ms=1_700_000_500_000,
    )
    again = WindowMessage(
        message_id="m-dup",
        thread_id="t-other",
        sender="nancy@kolect.ai",
        recipient="creator@tsh-social.com",
        subject="Kooperation",
        text="Wir möchten eine Kooperation anbieten.",
        labels=("INBOX",),
        has_attachments=False,
        internal_date_ms=1_700_000_500_000,
    )

    decisions = classify_window((message, again), known_thread_ids=frozenset())

    assert len(decisions) == 1
    assert decisions[0].action is ImportAction.CREATE


def test_bank_dhl_school_and_plugin_mail_are_skip() -> None:
    samples = (
        (
            "bank@sparkasse.example",
            "Kontoauszug",
            "Ihr Umsatz ist verfügbar.",
            ("CATEGORY_UPDATES",),
        ),
        ("noreply@dhl.de", "Sendung", "Ihre Sendung ist unterwegs.", ("CATEGORY_UPDATES",)),
        ("board@schule.example", "Pinnwand", "Neue Info auf der Pinnwand.", ("INBOX",)),
        ("updates@wordpress.org", "Plugin", "Plugin update available.", ("CATEGORY_UPDATES",)),
    )
    for index, (sender, subject, text, labels) in enumerate(samples):
        decision = classify_message(
            WindowMessage(
                message_id=f"m-noise-{index}",
                thread_id=f"t-noise-{index}",
                sender=sender,
                recipient="creator@tsh-social.com",
                subject=subject,
                text=text,
                labels=labels,
                has_attachments=False,
                internal_date_ms=1_700_000_400_000 + index,
            )
        )
        assert decision.action is ImportAction.SKIP


def test_natural_partner_mail_without_offer_grammar_is_review() -> None:
    message = WindowMessage(
        message_id="m-natural",
        thread_id="t-natural",
        sender="partner@brand.example",
        recipient="creator@tsh-social.com",
        subject="Kurze Frage zum nächsten Video",
        text="Hättest du nächste Woche Zeit, unser Produkt einmal zu zeigen?",
        labels=("INBOX", "CATEGORY_PERSONAL"),
        has_attachments=False,
        internal_date_ms=1_700_000_300_000,
    )

    decision = classify_message(message)

    assert decision.action is ImportAction.REVIEW
    assert decision.reason == "uncertain_partnership"
    assert decision.video_kind == "unknown"


def test_followup_on_known_thread_is_update() -> None:
    first = WindowMessage(
        message_id="m-1",
        thread_id="t-known",
        sender="nancy@kolect.ai",
        recipient="creator@tsh-social.com",
        subject="Kooperation aosu",
        text="Wir möchten eine Kooperation anbieten.",
        labels=("INBOX",),
        has_attachments=False,
        internal_date_ms=1_700_000_000_000,
    )
    followup = WindowMessage(
        message_id="m-2",
        thread_id="t-known",
        sender="creator@tsh-social.com",
        recipient="nancy@kolect.ai",
        subject="Re: Kooperation aosu",
        text="Die Fristen schicke ich morgen.",
        labels=("SENT",),
        has_attachments=False,
        internal_date_ms=1_700_000_200_000,
    )

    decisions = classify_window((first, followup), known_thread_ids=frozenset())

    assert [item.action for item in decisions] == [ImportAction.CREATE, ImportAction.UPDATE]
    assert decisions[1].reason == "known_cooperation_thread"


def test_explicit_partner_offer_is_create() -> None:
    message = WindowMessage(
        message_id="m-offer",
        thread_id="t-offer",
        sender="nancy@kolect.ai",
        recipient="creator@tsh-social.com",
        subject="Kooperation aosu",
        text="Wir möchten eine Kooperation für das Produkt aosu anbieten: ein Dedicated Video.",
        labels=("INBOX", "CATEGORY_PERSONAL"),
        has_attachments=False,
        internal_date_ms=1_700_000_100_000,
    )

    decision = classify_message(message)

    assert decision.action is ImportAction.CREATE
    assert decision.reason == "explicit_new_cooperation"
    assert decision.video_kind == "dedicated"


def test_newsletter_list_is_skip() -> None:
    message = WindowMessage(
        message_id="m-news",
        thread_id="t-news",
        sender="digest@example-news.com",
        recipient="creator@tsh-social.com",
        subject="Weekly digest",
        text="Unsubscribe from this list. View in browser.",
        labels=("CATEGORY_PROMOTIONS",),
        has_attachments=False,
        internal_date_ms=1_700_000_000_000,
    )

    decision = classify_message(message)

    assert decision.action is ImportAction.SKIP
    assert decision.reason == "automation_or_newsletter"


def test_github_notification_is_skip_not_coop() -> None:
    message = WindowMessage(
        message_id="m-github",
        thread_id="t-github",
        sender="notifications@github.com",
        recipient="creator@tsh-social.com",
        subject="[org/repo] Run failed",
        text="A workflow run failed on main.",
        labels=("CATEGORY_UPDATES",),
        has_attachments=False,
        internal_date_ms=1_700_000_000_000,
    )

    decision = classify_message(message)

    assert decision.action is ImportAction.SKIP
    assert decision.reason == "automation_or_newsletter"
    assert decision.video_kind == "unknown"
