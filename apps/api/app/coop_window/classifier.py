"""30-day Gmail import window classifier.

Decides whether a message is a real cooperation candidate. It never writes to
Vikunja and never logs message text, subjects, or addresses.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from enum import StrEnum

MAX_WINDOW_DAYS = 30


def require_window_days(days: int) -> int:
    """Reject an import window wider than 30 days before any provider call."""
    if not isinstance(days, int) or isinstance(days, bool) or days < 1 or days > MAX_WINDOW_DAYS:
        raise ValueError("window_too_wide")
    return days


def redact_report(
    decisions: tuple[WindowDecision, ...] | list[WindowDecision], discovered: int
) -> dict[str, object]:
    """Counts and a checkpoint hash only. Never subjects, addresses, or bodies."""
    counts = {action.value: 0 for action in ImportAction}
    for decision in decisions:
        counts[decision.action.value] += 1
    payload = {"counts": counts, "denominator": discovered}
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return {**payload, "checkpoint_sha256": digest}


class ImportAction(StrEnum):
    CREATE = "CREATE"
    UPDATE = "UPDATE"
    REVIEW = "REVIEW"
    SKIP = "SKIP"


@dataclass(frozen=True)
class WindowMessage:
    message_id: str
    thread_id: str
    sender: str
    recipient: str
    subject: str
    text: str
    labels: tuple[str, ...]
    has_attachments: bool
    internal_date_ms: int
    list_unsubscribe: bool = False


@dataclass(frozen=True)
class WindowDecision:
    action: ImportAction
    reason: str
    video_kind: str


_AUTOMATION_DOMAINS = frozenset({"github.com"})
_AUTOMATION_LOCAL = re.compile(r"^(?:no-?reply|notifications?|mailer-daemon|newsletter)\b", re.I)
_FINANCE = re.compile(
    r"\b(?:rechnung|invoice|überweisen|ueberweisen|payment|zahlung|gutschrift)\b",
    re.I,
)
_OPERATIONAL = re.compile(
    r"\b(?:kontoauszug|umsatz|dhl|sendung|paketverfolgung|pinnwand|schulboard|"
    r"plugin[- ]?update|wordpress)\b",
    re.I,
)
_OPERATIONAL_DOMAINS = frozenset({"dhl.de", "dhl.com", "wordpress.org"})
_OFFER = re.compile(
    r"\b(?:kooperation|zusammenarbeit|cooperation|collaboration|sponsorship)\b"
    r"[^.!?\n]{0,80}\b(?:anbieten|angebot|offer|propose)\w*\b|"
    r"\b(?:anbieten|angebot|offer|propose)\w*\b[^.!?\n]{0,80}"
    r"\b(?:kooperation|zusammenarbeit|cooperation|collaboration|sponsorship)\b",
    re.I,
)
_PARTNERISH = re.compile(
    r"\b(?:video|produkt|product|kampagne|campaign|kooperation|collaboration|sponsorship)\b",
    re.I,
)
_DEDICATED = re.compile(r"\b(?:dedicated video|eigenes video|separates video)\b", re.I)
_INTEGRATION = re.compile(r"\b(?:integration|einbindung)\b", re.I)
_NEWSLETTER = re.compile(
    r"\b(?:unsubscribe|abmelden|newsletter|view in browser|im browser anzeigen)\b",
    re.I,
)


@dataclass(frozen=True)
class PackagePlan:
    master_video_relation: None
    deliverable_relations: tuple[tuple[str, str], ...]
    missing_parent_keys: tuple[str, ...]


def package_plan(
    *,
    master_key: str,
    deliverables: tuple[dict[str, str | None], ...],
) -> PackagePlan:
    """Master is the package, never a video. Relations sit only on deliverables."""
    del master_key
    relations: list[tuple[str, str]] = []
    missing: list[str] = []
    for item in deliverables:
        key = str(item["key"])
        parent = item.get("video_parent_key")
        if item["video_kind"] == "integration" and not parent:
            missing.append(key)
        elif parent:
            relations.append((key, str(parent)))
    return PackagePlan(None, tuple(relations), tuple(missing))


def _video_kind(text: str) -> str:
    dedicated = _DEDICATED.search(text) is not None
    integration = _INTEGRATION.search(text) is not None
    if dedicated and not integration:
        return "dedicated"
    if integration and not dedicated:
        return "integration"
    return "unknown"


def _domain(address: str) -> str:
    _, _, host = address.rpartition("@")
    return host.casefold().strip()


def _local(address: str) -> str:
    local, _, _ = address.partition("@")
    return local.casefold().strip()


def classify_message(message: WindowMessage) -> WindowDecision:
    """Classify one window message. Automation is never a coop."""
    host = _domain(message.sender)
    blob = f"{message.subject}\n{message.text}"
    if (
        message.list_unsubscribe
        or host in _AUTOMATION_DOMAINS
        or host.endswith(".github.com")
        or _AUTOMATION_LOCAL.search(_local(message.sender))
        or _NEWSLETTER.search(blob)
    ):
        return WindowDecision(ImportAction.SKIP, "automation_or_newsletter", "unknown")
    if host in _OPERATIONAL_DOMAINS or _OPERATIONAL.search(blob) or _FINANCE.search(blob):
        return WindowDecision(ImportAction.SKIP, "non_coop_operational", "unknown")
    if _OFFER.search(f"{message.subject}\n{message.text}"):
        kind = _video_kind(message.text)
        return WindowDecision(ImportAction.CREATE, "explicit_new_cooperation", kind)
    blob = f"{message.subject}\n{message.text}"
    if _PARTNERISH.search(blob):
        return WindowDecision(ImportAction.REVIEW, "uncertain_partnership", "unknown")
    return WindowDecision(ImportAction.REVIEW, "unclassified", "unknown")


def classify_window(
    messages: tuple[WindowMessage, ...] | list[WindowMessage],
    *,
    known_thread_ids: frozenset[str],
) -> tuple[WindowDecision, ...]:
    """Classify a window. A later message on a created thread is UPDATE."""
    ordered = sorted(messages, key=lambda item: (item.internal_date_ms, item.message_id))
    seen_threads = set(known_thread_ids)
    seen_messages: set[str] = set()
    decisions: list[WindowDecision] = []
    for message in ordered:
        if message.message_id in seen_messages:
            continue
        seen_messages.add(message.message_id)
        decision = classify_message(message)
        if message.thread_id in seen_threads and decision.action is not ImportAction.SKIP:
            decision = WindowDecision(
                ImportAction.UPDATE, "known_cooperation_thread", decision.video_kind
            )
        elif decision.action is ImportAction.CREATE:
            seen_threads.add(message.thread_id)
        decisions.append(decision)
    return tuple(decisions)
