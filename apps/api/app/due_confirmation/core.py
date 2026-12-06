"""Deterministic due-date confirmation state machine."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime
from email.utils import getaddresses
from pathlib import Path


@dataclass(frozen=True)
class CaseMapping:
    case_id: str
    mapping_version: str
    coop_task_id: int
    ha_video_task_id: int
    kind: str
    source_task_id: int
    gmail_thread_id: str
    account: str
    recipient: str
    language: str
    template_version: str
    signature: str
    due_date_semantics: str
    provenance: str
    authorized_vikunja_user_id: int
    coop_project_id: int
    coop_view_id: int
    topology: str = "single"
    master_task_id: int | None = None
    master_project_id: int | None = None
    master_view_id: int | None = None
    evidence_attestation_version: str | None = None
    evidence_kind: str | None = None
    evidence_message_id: str | None = None
    evidence_date: str | None = None
    evidence_latest_inbound_message_id: str | None = None
    evidence_latest_inbound_timestamp: int | None = None
    evidence_thread_digest: str | None = None


def mapping_fingerprint(mapping: CaseMapping) -> str:
    return hashlib.sha256(
        json.dumps(asdict(mapping), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


@dataclass(frozen=True)
class DueObservation:
    task_id: int
    due_at: str | None
    revision: str
    actor: str
    actor_kind: str
    related_coop_task_id: int | None
    due_decision_proof: bool = False
    approval_comment_id: int | None = None
    approval_author_user_id: int | None = None
    approval_fingerprint: str = ""


@dataclass(frozen=True)
class CaseEvidence:
    observation: DueObservation
    muted: bool
    topology_valid: bool
    review_reason: str = ""
    activity_active: bool = True
    activity_fingerprint: str = "fixture-active"


@dataclass(frozen=True)
class ObservationResult:
    state: str
    reason: str
    transition_key: str | None = None


@dataclass(frozen=True)
class ThreadMessage:
    message_id: str
    thread_id: str
    sender: str
    recipient: str
    text: str
    labels: tuple[str, ...]
    internal_date: int
    has_attachments: bool
    language: str
    rfc_message_id: str
    subject: str = ""
    source_digest: str = ""


def thread_evidence_digest(messages: list[ThreadMessage]) -> str:
    """Digest the ordered, complete semantic message snapshot used by the decision."""
    canonical = [
        asdict(message)
        for message in sorted(messages, key=lambda item: (item.internal_date, item.message_id))
    ]
    return hashlib.sha256(
        json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


@dataclass(frozen=True)
class ThreadDecision:
    state: str
    reason: str
    action_kind: str | None = None
    reply_to_message_id: str | None = None
    body: str = ""
    reply_subject: str = ""


@dataclass(frozen=True)
class OutboxIntent:
    action_key: str
    state: str
    thread_id: str
    recipient: str
    language: str
    template_version: str
    rfc_message_id: str
    body_digest: str


@dataclass(frozen=True)
class ReconcileResult:
    state: str
    gmail_message_id: str | None = None


@dataclass(frozen=True)
class PendingWork:
    transition_key: str
    source_task_id: int
    revision: str
    mapping_fingerprint: str
    old_due: str | None
    new_due: str
    action_key: str | None
    action_kind: str | None
    outbox_state: str | None
    epoch: int
    coop_task_id: int
    thread_id: str | None
    gmail_message_id: str | None
    approval_comment_id: int
    approval_author_user_id: int
    approval_fingerprint: str
    activity_fingerprint: str


@dataclass(frozen=True)
class DispatchPayload:
    action_key: str
    account: str
    thread_id: str
    recipient: str
    reply_to_message_id: str
    language: str
    body: str
    rfc_message_id: str
    reply_subject: str


def normalize_due(value: str) -> str:
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return datetime.fromisoformat(value).date().isoformat()
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timezone_required")
    return parsed.date().isoformat()


_DATE = re.compile(r"\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.\d{4})\b")
_UNPARSED_DATE = re.compile(
    r"\b\d{1,2}\.\d{1,2}\.\d{2}\b|\b\d{4}\.\d{1,2}\.\d{1,2}\b|"
    r"\b\d{1,4}/\d{1,2}/\d{1,4}\b|"
    r"\b(?!\d{4}-\d{2}-\d{2}\b)\d{1,4}-\d{1,2}-\d{1,4}\b|"
    r"\b\d{1,2}\.?\s+(?:jan(?:uar|uary)?|feb(?:ruar|ruary)?|märz|mar(?:ch)?|apr(?:il)?|"
    r"mai|may|juni?|june|juli?|july|aug(?:ust)?|sep(?:tember)?|okt(?:ober)?|oct(?:ober)?|"
    r"nov(?:ember)?|dez(?:ember)?|dec(?:ember)?)\.?,?\s+\d{4}\b|"
    r"\b(?:jan(?:uar|uary)?|feb(?:ruar|ruary)?|märz|mar(?:ch)?|apr(?:il)?|mai|may|juni?|"
    r"june|juli?|july|aug(?:ust)?|sep(?:tember)?|okt(?:ober)?|oct(?:ober)?|nov(?:ember)?|"
    r"dez(?:ember)?|dec(?:ember)?)\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4}\b",
    re.I,
)
_RELATIVE_DATE = re.compile(
    r"\b(?:today|tomorrow|yesterday|tonight|soon|later|"
    r"monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
    r"(?:this|next|last|coming)\s+(?:day|week|weekend|month|quarter|year)|"
    r"days?|weeks?|weekends?|fortnights?|months?|quarters?|years?|ago|from\s+now|"
    r"beginning|start|end|spring|summer|autumn|fall|winter|christmas|easter|"
    r"january|february|march|april|june|july|august|september|october|november|december|"
    r"jan|feb|mar|apr|jun|jul|aug|sep|oct|nov|dec|(?:in|on|by|until|before|after)\s+may|"
    r"\d{1,2}(?:st|nd|rd|th)|"
    r"(?:on|by|until|before|after)\s+(?:the\s+)?(?:first|second|third|fourth|fifth|sixth|"
    r"seventh|eighth|ninth|tenth|eleventh|twelfth|thirteenth|fourteenth|fifteenth|"
    r"sixteenth|seventeenth|eighteenth|nineteenth|twentieth|thirtieth|"
    r"(?:twenty|thirty)-(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth))|"
    r"heute|morgen|übermorgen|gestern|bald|später|"
    r"montag|dienstag|mittwoch|donnerstag|freitag|samstag|sonntag|"
    r"januar|februar|märz|april|mai|juni|juli|august|september|oktober|november|dezember|"
    r"tage?|wochen?|wochenende|monate?|quartale?|jahre?|anfang|beginn|ende|"
    r"frühling|sommer|herbst|winter|weihnachten|ostern|"
    r"(?:am|zum|bis\s+zum|vor|nach)\s+(?:erst|zweit|dritt|viert|fünft|sechst|siebt|acht|"
    r"neunt|zehnt|elft|zwölft|dreizehnt|vierzehnt|fünfzehnt|sechzehnt|siebzehnt|"
    r"achtzehnt|neunzehnt|zwanzigst|dreißigst)\w*|"
    r"(?:am|zum|bis\s+zum|vor|nach)\s+\d{1,2}\.?|"
    r"(?:diese[nrms]?|nächste[nrms]?|letzte[nrms]?|kommende[nrms]?)\s+"
    r"(?:tag|woche|wochenende|monat|quartal|jahr))\b",
    re.I,
)
_TIME = re.compile(
    r"\b(?:[01]?\d|2[0-3]):[0-5]\d\b|\b\d{1,2}\s*(?:uhr|a\.?m\.?|p\.?m\.?)\b|"
    r"\b(?:noon|midnight|morning|afternoon|evening|mittag|mitternacht|morgens|nachmittag|abends)\b",
    re.I,
)
_RISK = re.compile(
    r"\b(?:falls|wenn|sofern|vorbehalt|if|unless|rights?|rechte|nutzungsrechte|"
    r"preis|fee|budget|deliverable|format|umfang|scope)\b",
    re.IGNORECASE,
)
_WITHDRAWAL = re.compile(
    r"\b(?:absag\w*|sag\w*(?:\s+\w+){0,3}\s+ab|stornier\w*|cancel\w*|withdraw\w*|"
    r"zurückzieh\w*|rücknahme|verschieb\w*|postpon\w*|delay\w*)\b",
    re.I,
)


def _mailbox(value: str) -> str | None:
    try:
        addresses = getaddresses([value], strict=True)
    except ValueError:
        return None
    if len(addresses) != 1:
        return None
    address = addresses[0][1].casefold()
    if re.fullmatch(r"[^@\s]+@[^@\s]+", address) is None:
        return None
    return address


def evaluate_thread(
    mapping: CaseMapping,
    *,
    old_due: str | None,
    new_due: str,
    messages: list[ThreadMessage],
) -> ThreadDecision:
    """Classify only deterministic, complete thread evidence; ambiguity fails closed."""
    if not messages or mapping.language not in {"de", "en"}:
        return ThreadDecision("REVIEW_REQUIRED", "thread_or_language_unknown")
    if any(message.thread_id != mapping.gmail_thread_id for message in messages):
        return ThreadDecision("REVIEW_REQUIRED", "thread_mismatch")
    if any(message.has_attachments for message in messages):
        return ThreadDecision("REVIEW_REQUIRED", "attachment_present")
    if any(message.language != mapping.language for message in messages):
        return ThreadDecision("REVIEW_REQUIRED", "thread_or_language_unknown")
    for message in messages:
        outbound = "SENT" in message.labels
        if outbound:
            valid = (
                _mailbox(message.sender) == mapping.account.casefold()
                and _mailbox(message.recipient) == mapping.recipient.casefold()
            )
        else:
            valid = (
                _mailbox(message.sender) == mapping.recipient.casefold()
                and _mailbox(message.recipient) == mapping.account.casefold()
            )
        if not valid:
            return ThreadDecision("REVIEW_REQUIRED", "participant_mismatch")
    inbound = [message for message in messages if "SENT" not in message.labels]
    if not inbound:
        return ThreadDecision("REVIEW_REQUIRED", "no_inbound_reply_target")
    latest_inbound = max(inbound, key=lambda message: (message.internal_date, message.message_id))
    evidence_message = next(
        (message for message in messages if message.message_id == mapping.evidence_message_id), None
    )
    attestation_valid = (
        mapping.evidence_attestation_version == "gmail-thread-evidence-v1"
        and mapping.evidence_kind in {"none", "proposal", "confirmed"}
        and isinstance(mapping.evidence_message_id, str)
        and evidence_message is not None
        and mapping.evidence_latest_inbound_message_id == latest_inbound.message_id
        and mapping.evidence_latest_inbound_timestamp == latest_inbound.internal_date
        and mapping.evidence_thread_digest == thread_evidence_digest(messages)
        and isinstance(mapping.evidence_thread_digest, str)
        and re.fullmatch(r"[0-9a-f]{64}", mapping.evidence_thread_digest) is not None
    )
    if mapping.evidence_kind == "none":
        attestation_valid = (
            attestation_valid
            and mapping.evidence_date is None
            and mapping.evidence_message_id == latest_inbound.message_id
        )
    else:
        try:
            normalized_evidence_date = (
                normalize_due(mapping.evidence_date) if mapping.evidence_date is not None else None
            )
        except ValueError:
            normalized_evidence_date = None
        attestation_valid = (
            attestation_valid
            and normalized_evidence_date == mapping.evidence_date
            and mapping.evidence_date is not None
            and (mapping.evidence_kind != "proposal" or evidence_message in inbound)
        )
    if not attestation_valid:
        return ThreadDecision("REVIEW_REQUIRED", "evidence_attestation_missing_or_invalid")
    if any(
        _UNPARSED_DATE.search(message.text) or _RELATIVE_DATE.search(message.text)
        for message in messages
    ):
        return ThreadDecision("REVIEW_REQUIRED", "date_format_unparsed")
    if any(_TIME.search(message.text) for message in messages):
        return ThreadDecision("REVIEW_REQUIRED", "time_present")
    dates_by_message: dict[str, set[str]] = {}
    for message in messages:
        normalized: set[str] = set()
        for raw in _DATE.findall(message.text):
            try:
                normalized.add(
                    datetime.fromisoformat(raw).date().isoformat()
                    if "-" in raw
                    else datetime.strptime(raw, "%d.%m.%Y").date().isoformat()
                )
            except ValueError:
                return ThreadDecision("REVIEW_REQUIRED", "date_format_unparsed")
        dates_by_message[message.message_id] = normalized
    date_mentions = [date for dates in dates_by_message.values() for date in dates]
    if len(set(date_mentions)) > 1:
        return ThreadDecision("REVIEW_REQUIRED", "multiple_or_conflicting_dates")
    allowed_dates = {new_due} | ({old_due} if old_due is not None else set())
    if any(date not in allowed_dates for date in date_mentions):
        return ThreadDecision("REVIEW_REQUIRED", "unexpected_thread_date")
    if any(_WITHDRAWAL.search(message.text) for message in messages):
        return ThreadDecision("REVIEW_REQUIRED", "withdrawal_or_postponement")
    if any(_RISK.search(message.text) for message in messages):
        return ThreadDecision("REVIEW_REQUIRED", "conditional_or_material_scope")
    if mapping.evidence_kind == "confirmed" and mapping.evidence_date == new_due:
        return ThreadDecision("ALREADY_CONFIRMED", "attested_date_already_confirmed")
    reply = latest_inbound
    if not reply.subject or "\r" in reply.subject or "\n" in reply.subject:
        return ThreadDecision("REVIEW_REQUIRED", "reply_subject_unknown")
    reply_subject = (
        reply.subject if reply.subject.casefold().startswith("re:") else f"Re: {reply.subject}"
    )
    if (
        mapping.evidence_kind == "confirmed"
        and old_due is not None
        and mapping.evidence_date == old_due
    ):
        action = "change"
        state = "SEND_READY_CHANGE"
        if mapping.language == "de":
            body = (
                f"Hallo,\n\nder Termin für das Video ändert sich von {old_due} "
                f"auf {new_due}.\n\n{mapping.signature}"
            )
        else:
            body = (
                f"Hello,\n\nthe date for the video changes from {old_due} "
                f"to {new_due}.\n\n{mapping.signature}"
            )
    elif mapping.evidence_kind == "proposal" and mapping.evidence_date == new_due:
        action = "acceptance"
        state = "SEND_READY_ACCEPTANCE"
        if mapping.language == "de":
            body = (
                f"Hallo,\n\nden Termin {new_due} für das Video bestätige ich gern.\n\n"
                f"{mapping.signature}"
            )
        else:
            body = (
                f"Hello,\n\nI am happy to confirm {new_due} for the video.\n\n{mapping.signature}"
            )
    elif mapping.evidence_kind == "none":
        action = "initial"
        state = "SEND_READY_INITIAL"
        if mapping.language == "de":
            body = f"Hallo,\n\nder Termin für das Video ist {new_due}.\n\n{mapping.signature}"
        else:
            body = f"Hello,\n\nthe date for the video is {new_due}.\n\n{mapping.signature}"
    else:
        return ThreadDecision("REVIEW_REQUIRED", "attestation_does_not_authorize_transition")
    return ThreadDecision(
        state,
        "evidence_complete",
        action,
        reply.rfc_message_id,
        body,
        reply_subject,
    )


class StateStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        existed = path.exists()
        self.path = path
        with self._connect() as connection:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if existed and version == 5:
                expected_v5_observations = (
                    ("case_id", "TEXT", 0, 1),
                    ("source_task_id", "INTEGER", 1, 0),
                    ("due_at", "TEXT", 0, 0),
                    ("revision", "TEXT", 1, 0),
                    ("mapping_fingerprint", "TEXT", 1, 0),
                    ("muted", "INTEGER", 1, 0),
                    ("epoch", "INTEGER", 1, 0),
                )
                actual_v5_observations = tuple(
                    (str(row[1]), str(row[2]), int(row[3]), int(row[5]))
                    for row in connection.execute("PRAGMA table_info('observations')")
                )
                if actual_v5_observations != expected_v5_observations:
                    raise ValueError("state_schema_drift")
                try:
                    populated = any(
                        int(connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
                        for table in ("observations", "transitions", "outbox")
                    )
                except sqlite3.Error as error:
                    raise ValueError("state_schema_drift") from error
                if populated:
                    raise ValueError("state_schema_migration_requires_empty")
                connection.execute(
                    "ALTER TABLE observations ADD COLUMN "
                    "activity_fingerprint TEXT NOT NULL DEFAULT ''"
                )
                connection.execute("PRAGMA user_version=6")
                version = 6
            if existed and version != 6:
                raise ValueError("state_schema_version_invalid")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS observations (
                    case_id TEXT PRIMARY KEY,
                    source_task_id INTEGER NOT NULL,
                    due_at TEXT,
                    revision TEXT NOT NULL,
                    mapping_fingerprint TEXT NOT NULL,
                    muted INTEGER NOT NULL DEFAULT 0,
                    epoch INTEGER NOT NULL DEFAULT 0,
                    activity_fingerprint TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS transitions (
                    transition_key TEXT PRIMARY KEY,
                    case_id TEXT NOT NULL,
                    source_task_id INTEGER NOT NULL,
                    mapping_fingerprint TEXT NOT NULL,
                    old_due TEXT,
                    new_due TEXT NOT NULL,
                    revision TEXT NOT NULL,
                    state TEXT NOT NULL,
                    epoch INTEGER NOT NULL,
                    coop_task_id INTEGER NOT NULL,
                    evidence_attestation_version TEXT NOT NULL,
                    evidence_kind TEXT NOT NULL,
                    evidence_message_id TEXT NOT NULL,
                    evidence_date TEXT,
                    evidence_latest_inbound_message_id TEXT NOT NULL,
                    evidence_latest_inbound_timestamp INTEGER NOT NULL,
                    evidence_thread_digest TEXT NOT NULL,
                    approval_comment_id INTEGER NOT NULL,
                    approval_author_user_id INTEGER NOT NULL,
                    approval_fingerprint TEXT NOT NULL,
                    activity_fingerprint TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS outbox (
                    action_key TEXT PRIMARY KEY,
                    transition_key TEXT NOT NULL UNIQUE,
                    state TEXT NOT NULL,
                    account TEXT NOT NULL,
                    thread_id TEXT NOT NULL,
                    recipient TEXT NOT NULL,
                    reply_to_message_id TEXT NOT NULL,
                    reply_subject TEXT NOT NULL,
                    language TEXT NOT NULL,
                    body TEXT NOT NULL,
                    body_digest TEXT NOT NULL,
                    template_version TEXT NOT NULL,
                    due_at TEXT NOT NULL,
                    action_kind TEXT NOT NULL,
                    rfc_message_id TEXT NOT NULL UNIQUE,
                    gmail_message_id TEXT,
                    comment_state TEXT NOT NULL DEFAULT 'PENDING'
                );
                PRAGMA user_version=6;
                """
            )
            self._attest_schema(connection)
        os.chmod(self.path, 0o600)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, isolation_level=None, timeout=30)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA busy_timeout=30000")
        return connection

    @staticmethod
    def _attest_schema(connection: sqlite3.Connection) -> None:
        expected = {
            "observations": (
                ("case_id", "TEXT", 0, 1),
                ("source_task_id", "INTEGER", 1, 0),
                ("due_at", "TEXT", 0, 0),
                ("revision", "TEXT", 1, 0),
                ("mapping_fingerprint", "TEXT", 1, 0),
                ("muted", "INTEGER", 1, 0),
                ("epoch", "INTEGER", 1, 0),
                ("activity_fingerprint", "TEXT", 1, 0),
            ),
            "transitions": (
                ("transition_key", "TEXT", 0, 1),
                ("case_id", "TEXT", 1, 0),
                ("source_task_id", "INTEGER", 1, 0),
                ("mapping_fingerprint", "TEXT", 1, 0),
                ("old_due", "TEXT", 0, 0),
                ("new_due", "TEXT", 1, 0),
                ("revision", "TEXT", 1, 0),
                ("state", "TEXT", 1, 0),
                ("epoch", "INTEGER", 1, 0),
                ("coop_task_id", "INTEGER", 1, 0),
                ("evidence_attestation_version", "TEXT", 1, 0),
                ("evidence_kind", "TEXT", 1, 0),
                ("evidence_message_id", "TEXT", 1, 0),
                ("evidence_date", "TEXT", 0, 0),
                ("evidence_latest_inbound_message_id", "TEXT", 1, 0),
                ("evidence_latest_inbound_timestamp", "INTEGER", 1, 0),
                ("evidence_thread_digest", "TEXT", 1, 0),
                ("approval_comment_id", "INTEGER", 1, 0),
                ("approval_author_user_id", "INTEGER", 1, 0),
                ("approval_fingerprint", "TEXT", 1, 0),
                ("activity_fingerprint", "TEXT", 1, 0),
            ),
            "outbox": (
                ("action_key", "TEXT", 0, 1),
                ("transition_key", "TEXT", 1, 0),
                ("state", "TEXT", 1, 0),
                ("account", "TEXT", 1, 0),
                ("thread_id", "TEXT", 1, 0),
                ("recipient", "TEXT", 1, 0),
                ("reply_to_message_id", "TEXT", 1, 0),
                ("reply_subject", "TEXT", 1, 0),
                ("language", "TEXT", 1, 0),
                ("body", "TEXT", 1, 0),
                ("body_digest", "TEXT", 1, 0),
                ("template_version", "TEXT", 1, 0),
                ("due_at", "TEXT", 1, 0),
                ("action_kind", "TEXT", 1, 0),
                ("rfc_message_id", "TEXT", 1, 0),
                ("gmail_message_id", "TEXT", 0, 0),
                ("comment_state", "TEXT", 1, 0),
            ),
        }
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        if tables != set(expected):
            raise ValueError("state_schema_drift")
        for table, wanted in expected.items():
            actual = tuple(
                (str(row[1]), str(row[2]).upper(), int(row[3]), int(row[5]))
                for row in connection.execute(f"PRAGMA table_info('{table}')")
            )
            if actual != wanted:
                raise ValueError("state_schema_drift")
        unique_sets = {
            table: {
                tuple(
                    str(column[2])
                    for column in connection.execute(f"PRAGMA index_info('{index[1]}')")
                )
                for index in connection.execute(f"PRAGMA index_list('{table}')")
                if int(index[2]) == 1
            }
            for table in expected
        }
        if unique_sets != {
            "observations": {("case_id",)},
            "transitions": {("transition_key",)},
            "outbox": {("action_key",), ("transition_key",), ("rfc_message_id",)},
        }:
            raise ValueError("state_schema_drift")

    def observe(
        self,
        mapping: CaseMapping,
        observation: DueObservation,
        *,
        muted: bool = False,
        activity_fingerprint: str = "fixture-active",
    ) -> ObservationResult:
        if observation.task_id != mapping.source_task_id:
            return ObservationResult("INELIGIBLE", "not_authoritative_source")
        if mapping.due_date_semantics != "partner_publication_date":
            return ObservationResult("INELIGIBLE", "wrong_due_date_semantics")
        if (
            mapping.kind not in {"dedicated", "integration"}
            or observation.related_coop_task_id != mapping.coop_task_id
        ):
            return ObservationResult("REVIEW_REQUIRED", "mapping_or_relation_drift")
        if observation.actor_kind != "human":
            return ObservationResult("REVIEW_REQUIRED", "actor_not_human")
        if observation.due_at is not None and not observation.due_decision_proof:
            return ObservationResult("REVIEW_REQUIRED", "due_decision_not_proven")
        if observation.due_at is not None and (
            observation.approval_comment_id is None
            or observation.approval_author_user_id != mapping.authorized_vikunja_user_id
            or not observation.approval_fingerprint
        ):
            return ObservationResult("REVIEW_REQUIRED", "approval_actor_invalid")
        fingerprint = mapping_fingerprint(mapping)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            previous = connection.execute(
                "SELECT due_at, source_task_id, mapping_fingerprint, muted, epoch "
                "FROM observations WHERE case_id = ?",
                (mapping.case_id,),
            ).fetchone()
            if previous is None:
                connection.execute(
                    "INSERT INTO observations"
                    "(case_id, source_task_id, due_at, revision, mapping_fingerprint, "
                    "muted, epoch, activity_fingerprint) "
                    "VALUES(?,?,?,?,?,?,0,?)",
                    (
                        mapping.case_id,
                        mapping.source_task_id,
                        observation.due_at,
                        observation.revision,
                        fingerprint,
                        int(muted),
                        activity_fingerprint,
                    ),
                )
                connection.commit()
                return ObservationResult(
                    "MUTED_BASELINE" if muted else "DATE_OBSERVED",
                    "muted_baseline" if muted else "baseline_created",
                )
            if int(previous[1]) != mapping.source_task_id or previous[2] != fingerprint:
                connection.execute(
                    """UPDATE outbox SET state='INVALIDATED_APPROVAL'
                       WHERE transition_key IN (
                         SELECT transition_key FROM transitions WHERE case_id=?
                       ) AND state NOT IN ('SEND_UNCERTAIN','SENT_VERIFIED')""",
                    (mapping.case_id,),
                )
                connection.execute(
                    """UPDATE transitions SET state='INVALIDATED_APPROVAL'
                       WHERE case_id=?
                         AND state NOT IN ('SENT_VERIFIED','ALREADY_CONFIRMED','NOOP')
                         AND NOT EXISTS (
                           SELECT 1 FROM outbox
                           WHERE outbox.transition_key=transitions.transition_key
                             AND outbox.state IN ('SEND_UNCERTAIN','SENT_VERIFIED')
                         )""",
                    (mapping.case_id,),
                )
                connection.commit()
                return ObservationResult("REVIEW_REQUIRED", "mapping_drift")
            old_due = previous[0]
            was_muted = bool(previous[3])
            epoch = int(previous[4])
            if muted or was_muted:
                new_epoch = epoch + int(muted != was_muted)
                connection.execute(
                    "UPDATE observations SET due_at = ?, revision = ?, muted = ?, epoch = ?, "
                    "activity_fingerprint = ? WHERE case_id = ?",
                    (
                        observation.due_at,
                        observation.revision,
                        int(muted),
                        new_epoch,
                        activity_fingerprint,
                        mapping.case_id,
                    ),
                )
                connection.execute(
                    "UPDATE transitions SET state = 'INVALIDATED_MUTED' "
                    "WHERE case_id = ? AND state NOT IN "
                    "('SENT_VERIFIED','ALREADY_CONFIRMED','NOOP','INVALIDATED_MUTED',"
                    "'INVALIDATED_EVIDENCE') "
                    "AND transition_key NOT IN "
                    "(SELECT transition_key FROM outbox WHERE state = 'SEND_UNCERTAIN')",
                    (mapping.case_id,),
                )
                connection.execute(
                    "UPDATE outbox SET state = 'INVALIDATED_MUTED' WHERE transition_key IN "
                    "(SELECT transition_key FROM transitions WHERE case_id = ?) "
                    "AND state = 'SEND_INTENT_RECORDED'",
                    (mapping.case_id,),
                )
                connection.commit()
                return ObservationResult(
                    "MUTED_BASELINE" if muted else "UNMUTED_REBASELINE",
                    "muted_baseline" if muted else "unmute_rebaseline",
                )
            if old_due == observation.due_at:
                connection.commit()
                return ObservationResult("NOOP", "unchanged")
            connection.execute(
                "UPDATE observations SET due_at = ?, revision = ?, activity_fingerprint = ? "
                "WHERE case_id = ?",
                (
                    observation.due_at,
                    observation.revision,
                    activity_fingerprint,
                    mapping.case_id,
                ),
            )
            if observation.due_at is None:
                connection.commit()
                return ObservationResult("NOOP", "due_cleared")
            if (
                old_due is not None
                and connection.execute(
                    "SELECT 1 FROM transitions WHERE case_id = ? AND new_due = ? "
                    "AND state NOT IN ('INVALIDATED_MUTED','INVALIDATED_EVIDENCE') LIMIT 1",
                    (mapping.case_id, observation.due_at),
                ).fetchone()
            ):
                connection.commit()
                return ObservationResult("REVIEW_REQUIRED", "return_to_previous_date")
            material = "\x1f".join(
                (
                    mapping.mapping_version,
                    mapping.case_id,
                    str(mapping.source_task_id),
                    old_due or "",
                    observation.due_at,
                    observation.revision,
                    str(epoch),
                )
            )
            key = hashlib.sha256(material.encode()).hexdigest()
            connection.execute(
                """INSERT OR IGNORE INTO transitions
                   (transition_key, case_id, source_task_id, mapping_fingerprint,
                    old_due, new_due, revision, state, epoch, coop_task_id,
                    evidence_attestation_version, evidence_kind, evidence_message_id,
                    evidence_date, evidence_latest_inbound_message_id,
                    evidence_latest_inbound_timestamp, evidence_thread_digest,
                    approval_comment_id, approval_author_user_id, approval_fingerprint,
                    activity_fingerprint)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    key,
                    mapping.case_id,
                    mapping.source_task_id,
                    fingerprint,
                    old_due,
                    observation.due_at,
                    observation.revision,
                    "UNINFORMED_INTERNAL_DATE",
                    epoch,
                    mapping.coop_task_id,
                    mapping.evidence_attestation_version,
                    mapping.evidence_kind,
                    mapping.evidence_message_id,
                    mapping.evidence_date,
                    mapping.evidence_latest_inbound_message_id,
                    mapping.evidence_latest_inbound_timestamp,
                    mapping.evidence_thread_digest,
                    observation.approval_comment_id,
                    observation.approval_author_user_id,
                    observation.approval_fingerprint,
                    activity_fingerprint,
                ),
            )
            connection.commit()
            return ObservationResult("UNINFORMED_INTERNAL_DATE", "date_changed", key)

    def seed_baseline(
        self,
        mapping: CaseMapping,
        observation: DueObservation,
        *,
        muted: bool,
        activity_fingerprint: str,
    ) -> ObservationResult:
        """Persist send-free watermarks without adopting any approval artifact."""
        if observation.task_id != mapping.source_task_id:
            return ObservationResult("INELIGIBLE", "not_authoritative_source")
        if mapping.due_date_semantics != "partner_publication_date":
            return ObservationResult("INELIGIBLE", "wrong_due_date_semantics")
        if (
            mapping.kind not in {"dedicated", "integration"}
            or observation.related_coop_task_id != mapping.coop_task_id
        ):
            return ObservationResult("REVIEW_REQUIRED", "mapping_or_relation_drift")
        if not observation.revision or not activity_fingerprint:
            return ObservationResult("REVIEW_REQUIRED", "baseline_evidence_invalid")
        fingerprint = mapping_fingerprint(mapping)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT source_task_id, mapping_fingerprint FROM observations WHERE case_id=?",
                (mapping.case_id,),
            ).fetchone()
            if connection.execute(
                "SELECT 1 FROM transitions WHERE case_id=? LIMIT 1", (mapping.case_id,)
            ).fetchone():
                connection.rollback()
                raise ValueError("baseline_existing_work")
            if existing is not None:
                if int(existing[0]) != mapping.source_task_id or str(existing[1]) != fingerprint:
                    connection.rollback()
                    return ObservationResult("REVIEW_REQUIRED", "mapping_drift")
                connection.execute(
                    "UPDATE observations SET due_at=?, revision=?, muted=?, "
                    "activity_fingerprint=? WHERE case_id=?",
                    (
                        observation.due_at,
                        observation.revision,
                        int(muted),
                        activity_fingerprint,
                        mapping.case_id,
                    ),
                )
                connection.commit()
                return ObservationResult(
                    "MUTED_BASELINE" if muted else "DATE_OBSERVED",
                    "muted_baseline" if muted else "baseline_refreshed",
                )
            connection.execute(
                "INSERT INTO observations(case_id, source_task_id, due_at, revision, "
                "mapping_fingerprint, muted, epoch, activity_fingerprint) "
                "VALUES(?,?,?,?,?,?,0,?)",
                (
                    mapping.case_id,
                    mapping.source_task_id,
                    observation.due_at,
                    observation.revision,
                    fingerprint,
                    int(muted),
                    activity_fingerprint,
                ),
            )
            connection.commit()
        return ObservationResult(
            "MUTED_BASELINE" if muted else "DATE_OBSERVED",
            "muted_baseline" if muted else "baseline_created",
        )

    def block_activity(
        self,
        mapping: CaseMapping,
        observation: DueObservation,
        activity_fingerprint: str,
    ) -> ObservationResult:
        """Rebaseline inactive task state and invalidate only never-attempted work."""
        fingerprint = mapping_fingerprint(mapping)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            previous = connection.execute(
                "SELECT source_task_id, mapping_fingerprint, epoch FROM observations "
                "WHERE case_id = ?",
                (mapping.case_id,),
            ).fetchone()
            if previous is None:
                connection.execute(
                    "INSERT INTO observations(case_id, source_task_id, due_at, revision, "
                    "mapping_fingerprint, muted, epoch, activity_fingerprint) "
                    "VALUES(?,?,?,?,?,0,1,?)",
                    (
                        mapping.case_id,
                        mapping.source_task_id,
                        observation.due_at,
                        observation.revision,
                        fingerprint,
                        activity_fingerprint,
                    ),
                )
            elif int(previous[0]) != mapping.source_task_id or str(previous[1]) != fingerprint:
                connection.rollback()
                return ObservationResult("REVIEW_REQUIRED", "mapping_drift")
            else:
                connection.execute(
                    "UPDATE observations SET due_at=?, revision=?, epoch=?, "
                    "activity_fingerprint=? WHERE case_id=?",
                    (
                        observation.due_at,
                        observation.revision,
                        int(previous[2]) + 1,
                        activity_fingerprint,
                        mapping.case_id,
                    ),
                )
            connection.execute(
                "UPDATE transitions SET state='INVALIDATED_ACTIVITY' WHERE case_id=? "
                "AND state NOT IN ('SENT_VERIFIED','ALREADY_CONFIRMED','NOOP',"
                "'INVALIDATED_MUTED','INVALIDATED_EVIDENCE','INVALIDATED_ACTIVITY') "
                "AND transition_key NOT IN "
                "(SELECT transition_key FROM outbox WHERE state='SEND_UNCERTAIN')",
                (mapping.case_id,),
            )
            connection.execute(
                "UPDATE outbox SET state='INVALIDATED_ACTIVITY' WHERE transition_key IN "
                "(SELECT transition_key FROM transitions WHERE case_id=?) "
                "AND state='SEND_INTENT_RECORDED'",
                (mapping.case_id,),
            )
            connection.commit()
        return ObservationResult("ACTIVITY_BLOCKED", activity_fingerprint)

    @staticmethod
    def _intent(row: sqlite3.Row | tuple[object, ...]) -> OutboxIntent:
        return OutboxIntent(
            action_key=str(row[0]),
            state=str(row[1]),
            thread_id=str(row[2]),
            recipient=str(row[3]),
            language=str(row[4]),
            template_version=str(row[5]),
            rfc_message_id=str(row[6]),
            body_digest=str(row[7]),
        )

    def record_intent(
        self,
        mapping: CaseMapping,
        transition_key: str,
        due_at: str,
        decision: ThreadDecision,
    ) -> OutboxIntent:
        if (
            decision.action_kind not in {"initial", "acceptance", "change"}
            or not decision.reply_to_message_id
            or not decision.reply_subject
            or not decision.body
            or not decision.state.startswith("SEND_READY_")
        ):
            raise ValueError("decision_not_send_ready")
        with self._connect() as connection:
            epoch_row = connection.execute(
                "SELECT epoch FROM transitions WHERE transition_key = ?", (transition_key,)
            ).fetchone()
        if epoch_row is None:
            raise ValueError("transition_unknown")
        material = "\x1f".join(
            (
                mapping.account.casefold(),
                mapping.gmail_thread_id,
                mapping.case_id,
                due_at,
                decision.action_kind,
                mapping.template_version,
                str(epoch_row[0]),
            )
        )
        action_key = hashlib.sha256(material.encode()).hexdigest()
        body_digest = hashlib.sha256(decision.body.encode()).hexdigest()
        rfc_message_id = f"<coop-{action_key}@due-confirmation.invalid>"
        values = (
            action_key,
            transition_key,
            "SEND_INTENT_RECORDED",
            mapping.account,
            mapping.gmail_thread_id,
            mapping.recipient,
            decision.reply_to_message_id,
            decision.reply_subject,
            mapping.language,
            decision.body,
            body_digest,
            mapping.template_version,
            due_at,
            decision.action_kind,
            rfc_message_id,
        )
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """INSERT OR IGNORE INTO outbox(
                   action_key, transition_key, state, account, thread_id, recipient,
                   reply_to_message_id, reply_subject, language, body, body_digest,
                   template_version, due_at, action_kind, rfc_message_id
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                values,
            )
            row = connection.execute(
                """SELECT action_key, state, thread_id, recipient, language,
                          template_version, rfc_message_id, body_digest
                   FROM outbox WHERE transition_key = ?""",
                (transition_key,),
            ).fetchone()
            connection.commit()
        if row is None or row[0] != action_key:
            raise ValueError("commitment_conflict")
        return self._intent(row)

    def begin_dispatch(self, action_key: str) -> bool:
        """Persist SEND_UNCERTAIN before external I/O; only one concurrent caller wins."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            updated = connection.execute(
                "UPDATE outbox SET state = 'SEND_UNCERTAIN' "
                "WHERE action_key = ? AND state = 'SEND_INTENT_RECORDED'",
                (action_key,),
            ).rowcount
            connection.commit()
            return updated == 1

    def reconcile(self, action_key: str, messages: list[ThreadMessage]) -> ReconcileResult:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT account, thread_id, recipient, rfc_message_id, body_digest, state "
                "FROM outbox WHERE action_key = ?",
                (action_key,),
            ).fetchone()
            if row is None:
                connection.rollback()
                raise ValueError("intent_unknown")
            account, thread_id, recipient, rfc_message_id, body_digest, state = map(str, row)
            if state == "SENT_VERIFIED":
                receipt = connection.execute(
                    "SELECT gmail_message_id FROM outbox WHERE action_key = ?", (action_key,)
                ).fetchone()
                connection.commit()
                return ReconcileResult("SENT_VERIFIED", str(receipt[0]))
            if state != "SEND_UNCERTAIN":
                connection.commit()
                return ReconcileResult(state)
            matches = [
                message
                for message in messages
                if message.rfc_message_id == rfc_message_id
                and "SENT" in message.labels
                and message.thread_id == thread_id
                and _mailbox(message.sender) == account.casefold()
                and _mailbox(message.recipient) == recipient.casefold()
                and hashlib.sha256(message.text.encode()).hexdigest() == body_digest
            ]
            if len(matches) != 1:
                connection.commit()
                return ReconcileResult("SEND_UNCERTAIN")
            gmail_message_id = matches[0].message_id
            connection.execute(
                "UPDATE outbox SET state = 'SENT_VERIFIED', gmail_message_id = ? "
                "WHERE action_key = ?",
                (gmail_message_id, action_key),
            )
            connection.execute(
                "UPDATE transitions SET state = 'SENT_VERIFIED' WHERE transition_key = "
                "(SELECT transition_key FROM outbox WHERE action_key = ?)",
                (action_key,),
            )
            connection.commit()
            return ReconcileResult("SENT_VERIFIED", gmail_message_id)

    def dispatch_payload(self, action_key: str) -> DispatchPayload:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT action_key, account, thread_id, recipient, reply_to_message_id,
                          language, body, rfc_message_id, reply_subject
                   FROM outbox WHERE action_key = ?""",
                (action_key,),
            ).fetchone()
        if row is None:
            raise ValueError("intent_unknown")
        return DispatchPayload(*(str(value) for value in row))

    def intent_matches(
        self,
        action_key: str,
        mapping: CaseMapping,
        due_at: str,
        decision: ThreadDecision,
    ) -> bool:
        if not decision.body:
            return False
        with self._connect() as connection:
            row = connection.execute(
                """SELECT account, thread_id, recipient, reply_to_message_id,
                          reply_subject, language, body_digest, template_version,
                          due_at, action_kind
                   FROM outbox WHERE action_key = ?""",
                (action_key,),
            ).fetchone()
        expected = (
            mapping.account,
            mapping.gmail_thread_id,
            mapping.recipient,
            decision.reply_to_message_id,
            decision.reply_subject,
            mapping.language,
            hashlib.sha256(decision.body.encode()).hexdigest(),
            mapping.template_version,
            due_at,
            decision.action_kind,
        )
        return row is not None and tuple(str(value) for value in row) == expected

    def transition_dates(self, transition_key: str) -> tuple[str | None, str]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT old_due, new_due FROM transitions WHERE transition_key = ?",
                (transition_key,),
            ).fetchone()
        if row is None:
            raise ValueError("transition_unknown")
        return (None if row[0] is None else str(row[0]), str(row[1]))

    def pending_work(self, case_id: str) -> PendingWork | None:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT transition.transition_key, transition.source_task_id,
                          transition.revision, transition.mapping_fingerprint,
                          transition.old_due, transition.new_due,
                          outbox.action_key, outbox.action_kind, outbox.state,
                          transition.epoch, transition.coop_task_id, outbox.thread_id,
                          outbox.gmail_message_id, transition.approval_comment_id,
                          transition.approval_author_user_id, transition.approval_fingerprint,
                          transition.activity_fingerprint
                   FROM transitions AS transition
                   LEFT JOIN outbox ON outbox.transition_key = transition.transition_key
                   WHERE transition.case_id = ?
                     AND (transition.state NOT IN ('SENT_VERIFIED', 'ALREADY_CONFIRMED', 'NOOP',
                                                   'INVALIDATED_MUTED', 'INVALIDATED_EVIDENCE',
                                                   'INVALIDATED_ACTIVITY', 'INVALIDATED_APPROVAL')
                          OR (outbox.comment_state != 'DONE'
                              AND outbox.state NOT IN
                                  ('INVALIDATED_MUTED','INVALIDATED_EVIDENCE',
                                   'INVALIDATED_ACTIVITY','INVALIDATED_APPROVAL')))""",
                (case_id,),
            ).fetchall()
        if not rows:
            return None
        if len(rows) != 1:
            raise ValueError("multiple_pending_transitions")
        row = rows[0]
        return PendingWork(
            str(row[0]),
            int(row[1]),
            str(row[2]),
            str(row[3]),
            None if row[4] is None else str(row[4]),
            str(row[5]),
            None if row[6] is None else str(row[6]),
            None if row[7] is None else str(row[7]),
            None if row[8] is None else str(row[8]),
            int(row[9]),
            int(row[10]),
            None if row[11] is None else str(row[11]),
            None if row[12] is None else str(row[12]),
            int(row[13]),
            int(row[14]),
            str(row[15]),
            str(row[16]),
        )

    def count_pending(self, case_id: str) -> int:
        return int(self.pending_work(case_id) is not None)

    def mark_commented(self, action_key: str) -> None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            updated = connection.execute(
                "UPDATE outbox SET comment_state = 'DONE' "
                "WHERE action_key = ? AND state = 'SENT_VERIFIED'",
                (action_key,),
            ).rowcount
            if updated != 1:
                connection.rollback()
                raise ValueError("comment_state_conflict")
            connection.commit()

    def resolve_transition(self, transition_key: str, state: str) -> None:
        if state not in {"ALREADY_CONFIRMED", "NOOP"}:
            raise ValueError("transition_resolution_invalid")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            updated = connection.execute(
                "UPDATE transitions SET state = ? WHERE transition_key = ?",
                (state, transition_key),
            ).rowcount
            if updated != 1:
                connection.rollback()
                raise ValueError("transition_unknown")
            connection.commit()

    def invalidate_evidence(self, transition_key: str) -> None:
        """Invalidate only never-attempted work; possible sends remain reconciliation-only."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            uncertain = connection.execute(
                "SELECT 1 FROM outbox WHERE transition_key = ? AND state = 'SEND_UNCERTAIN'",
                (transition_key,),
            ).fetchone()
            if uncertain is not None:
                connection.rollback()
                raise ValueError("attempted_send_cannot_be_invalidated")
            connection.execute(
                "UPDATE outbox SET state = 'INVALIDATED_EVIDENCE' "
                "WHERE transition_key = ? AND state = 'SEND_INTENT_RECORDED'",
                (transition_key,),
            )
            updated = connection.execute(
                "UPDATE transitions SET state = 'INVALIDATED_EVIDENCE' "
                "WHERE transition_key = ? AND state NOT IN ('SENT_VERIFIED','ALREADY_CONFIRMED')",
                (transition_key,),
            ).rowcount
            if updated != 1:
                connection.rollback()
                raise ValueError("transition_unknown_or_terminal")
            connection.commit()

    def invalidate_case_approval(self, case_id: str) -> None:
        """Invalidate only never-attempted work after approval actor/provenance drift."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """UPDATE outbox SET state='INVALIDATED_APPROVAL'
                   WHERE transition_key IN (
                     SELECT transition_key FROM transitions WHERE case_id=?
                   ) AND state NOT IN ('SEND_UNCERTAIN','SENT_VERIFIED')""",
                (case_id,),
            )
            connection.execute(
                """UPDATE transitions SET state='INVALIDATED_APPROVAL'
                   WHERE case_id=?
                     AND state NOT IN ('SENT_VERIFIED','ALREADY_CONFIRMED','NOOP')
                     AND NOT EXISTS (
                         SELECT 1 FROM outbox
                         WHERE outbox.transition_key=transitions.transition_key
                           AND outbox.state IN ('SEND_UNCERTAIN','SENT_VERIFIED')
                     )""",
                (case_id,),
            )
            connection.commit()

    def count(self, table: str) -> int:
        if table not in {"observations", "transitions", "outbox"}:
            raise ValueError("unsupported_table")
        with self._connect() as connection:
            return int(connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
