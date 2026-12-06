"""Fail-closed live read adapters. This module has no Gmail send method."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import urllib.parse
from email import policy
from email.errors import HeaderParseError
from email.headerregistry import Address
from email.utils import getaddresses
from typing import Any, cast

import httpx

from app.due_confirmation.core import (
    CaseEvidence,
    CaseMapping,
    DueObservation,
    ThreadMessage,
    normalize_due,
)
from app.ingestion.gmail import GMAIL_API, GmailClient, GmailConfig
from app.ingestion.gmail_semantic import MAX_RESPONSE, parse_message

_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_SINGULAR_HEADERS = {
    "from",
    "to",
    "cc",
    "bcc",
    "reply-to",
    "message-id",
    "subject",
    "content-language",
}


_MAILBOX = re.compile(r"[^@\s<>,]+@[^@\s<>,]+\Z")


def _single_mailbox(value: str) -> str | None:
    if any(character in value for character in "\r\n\x00"):
        return None
    try:
        header = policy.default.header_factory("From", value)
        parsed = getaddresses([value])
    except (HeaderParseError, IndexError, ValueError):
        return None
    groups = cast(Any, header).groups
    if (
        header.defects
        or len(groups) != 1
        or groups[0].display_name is not None
        or len(groups[0].addresses) != 1
        or len(parsed) != 1
    ):
        return None
    address = parsed[0][1].strip()
    if _MAILBOX.fullmatch(address) is None:
        return None
    try:
        Address(addr_spec=address)
    except ValueError:
        return None
    return address.casefold()


def _validated_headers(entry: dict[str, Any]) -> dict[str, str]:
    payload = entry.get("payload")
    if not isinstance(payload, dict) or not isinstance(payload.get("headers"), list):
        raise ValueError("gmail_headers_invalid")
    headers: dict[str, str] = {}
    counts: dict[str, int] = {}
    for item in payload["headers"]:
        if not isinstance(item, dict):
            raise ValueError("gmail_headers_invalid")
        name = item.get("name")
        value = item.get("value")
        if not isinstance(name, str) or not isinstance(value, str):
            raise ValueError("gmail_headers_invalid")
        key = name.casefold()
        if key in _SINGULAR_HEADERS:
            counts[key] = counts.get(key, 0) + 1
            if counts[key] > 1:
                raise ValueError("gmail_header_ambiguous")
        headers[key] = value
    if any(counts.get(key) != 1 for key in {"from", "to", "message-id"}):
        raise ValueError("gmail_header_missing")
    if any(headers.get(key, "").strip() for key in {"cc", "bcc"}):
        raise ValueError("gmail_additional_participant")
    reply_to = headers.get("reply-to", "").strip()
    if reply_to and (
        _single_mailbox(reply_to) is None
        or _single_mailbox(reply_to) != _single_mailbox(headers["from"])
    ):
        raise ValueError("gmail_additional_participant")
    return headers


_MAX_PAGES = 100
_CANONICAL_BUCKETS = {
    "Eingang / Bewertung",
    "Entscheidung / Antwort erforderlich",
    "Entwurf / Freigabe erforderlich",
    "Freigegeben / Versand ausstehend",
    "Gesendet / wartet auf Partner",
    "Geplant / in Umsetzung",
    "Abgeschlossen / abgesagt / archiviert",
}
_TERMINAL_BUCKET = "Abgeschlossen / abgesagt / archiviert"


def _validated_vikunja_base_url(raw_url: str, expected_sha256: str) -> str:
    """Accept only an exact pinned HTTPS URL or an exact pinned loopback HTTP URL."""
    url = raw_url.rstrip("/")
    try:
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname
        port = parsed.port
    except ValueError as error:
        raise ValueError("vikunja_configuration_invalid") from error
    if (
        not url
        or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256)
        or not hmac.compare_digest(hashlib.sha256(url.encode()).hexdigest(), expected_sha256)
        or parsed.username is not None
        or parsed.password is not None
        or not host
        or port is None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("vikunja_configuration_invalid")
    loopback = host.casefold() == "localhost"
    if not loopback:
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
    if parsed.scheme != "https" and not (parsed.scheme == "http" and loopback):
        raise ValueError("vikunja_configuration_invalid")
    return url


def _validated_vikunja_bot_user_id(raw_user_id: object) -> int:
    """Require the dedicated, non-human Vikunja principal provisioned as user 2."""
    if not isinstance(raw_user_id, str) or not re.fullmatch(r"[1-9][0-9]*", raw_user_id):
        raise ValueError("vikunja_bot_identity_configuration_invalid")
    user_id = int(raw_user_id)
    if user_id != 2:
        raise ValueError("vikunja_bot_identity_configuration_invalid")
    return user_id


def _validated_sha256(raw_digest: object, error_code: str) -> str:
    if not isinstance(raw_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", raw_digest):
        raise ValueError(error_code)
    return raw_digest


class LiveReadSource:
    """Read exact mapped Vikunja tasks, topology, labels and complete Gmail threads."""

    def __init__(self) -> None:
        self._vikunja_url = _validated_vikunja_base_url(
            os.environ.get("VIKUNJA_URL", ""),
            os.environ.get("VIKUNJA_URL_SHA256", ""),
        )
        self._vikunja_token = os.environ.get("VIKUNJA_TOKEN", "")
        if not self._vikunja_token:
            raise ValueError("vikunja_configuration_invalid")
        self._vikunja_bot_user_id = _validated_vikunja_bot_user_id(
            os.environ.get("VIKUNJA_BOT_USER_ID")
        )
        self._vikunja_bot_username_sha256 = _validated_sha256(
            os.environ.get("VIKUNJA_BOT_USERNAME_SHA256"),
            "vikunja_bot_identity_configuration_invalid",
        )
        self._gmail = GmailClient(GmailConfig.from_env())

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._vikunja_token}"}

    def _get_json(self, path: str, *, params: dict[str, int] | None = None) -> Any:
        try:
            response = httpx.get(
                f"{self._vikunja_url}/api/v2{path}",
                params=params,
                headers=self._headers,
                timeout=30,
                follow_redirects=False,
            )
        except httpx.HTTPError as error:
            raise ValueError("vikunja_unavailable") from error
        if response.status_code != 200 or len(response.content) > MAX_RESPONSE:
            raise ValueError("vikunja_read_failed")
        try:
            return response.json()
        except json.JSONDecodeError as error:
            raise ValueError("vikunja_response_invalid") from error

    def assert_bot_identity(self, mappings: list[CaseMapping]) -> None:
        """Attest the token owner and keep it disjoint from every human approver."""
        if any(
            mapping.authorized_vikunja_user_id == self._vikunja_bot_user_id for mapping in mappings
        ):
            raise ValueError("vikunja_bot_approval_identity_collision")
        profile = self._get_json("/user")
        if not isinstance(profile, dict):
            raise ValueError("vikunja_bot_identity_invalid")
        profile_id = profile.get("id")
        username = profile.get("username")
        is_admin = profile.get("is_admin")
        if (
            not isinstance(profile_id, int)
            or isinstance(profile_id, bool)
            or profile_id != self._vikunja_bot_user_id
            or not isinstance(username, str)
            or not username
            or not hmac.compare_digest(
                hashlib.sha256(username.encode()).hexdigest(),
                self._vikunja_bot_username_sha256,
            )
            or is_admin is not False
        ):
            raise ValueError("vikunja_bot_identity_invalid")

    def _items(self, path: str) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for page in range(1, _MAX_PAGES + 1):
            raw = self._get_json(path, params={"page": page})
            if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
                raise ValueError("vikunja_pagination_invalid")
            items = raw["items"]
            if not all(isinstance(item, dict) for item in items):
                raise ValueError("vikunja_pagination_invalid")
            result.extend(items)
            total_pages = raw.get("total_pages")
            if total_pages == 0:
                if page == 1 and not items and raw.get("total") == 0:
                    return []
                raise ValueError("vikunja_pagination_invalid")
            if not isinstance(total_pages, int) or not 1 <= total_pages < _MAX_PAGES + 1:
                raise ValueError("vikunja_pagination_invalid")
            if page == total_pages:
                return result
            if page > total_pages:
                raise ValueError("vikunja_pagination_invalid")
        raise ValueError("vikunja_pagination_invalid")

    def _unpaginated_items(self, path: str) -> list[dict[str, Any]]:
        raw = self._get_json(path)
        if (
            not isinstance(raw, dict)
            or not isinstance(raw.get("items"), list)
            or not isinstance(raw.get("total"), int)
            or isinstance(raw.get("total"), bool)
            or raw["total"] != len(raw["items"])
            or raw["total"] > _MAX_PAGES
            or not all(isinstance(item, dict) for item in raw["items"])
        ):
            raise ValueError("vikunja_collection_invalid")
        return cast(list[dict[str, Any]], raw["items"])

    def _task_raw(self, task_id: int) -> dict[str, Any]:
        raw = self._get_json(f"/tasks/{task_id}")
        if not isinstance(raw, dict) or raw.get("id") != task_id:
            raise ValueError("vikunja_task_read_failed")
        return raw

    @staticmethod
    def _relation_ids(task: dict[str, Any], kind: str) -> set[int]:
        related = task.get("related_tasks")
        values = related.get(kind, []) if isinstance(related, dict) else []
        if not isinstance(values, list):
            raise ValueError("vikunja_relation_ambiguous")
        ids: set[int] = set()
        for item in values:
            if not isinstance(item, dict) or not isinstance(item.get("id"), int):
                raise ValueError("vikunja_relation_ambiguous")
            ids.add(item["id"])
        if len(ids) != len(values):
            raise ValueError("vikunja_relation_ambiguous")
        return ids

    @classmethod
    def _all_relation_ids(cls, task: dict[str, Any]) -> set[int]:
        related = task.get("related_tasks")
        if not isinstance(related, dict):
            raise ValueError("vikunja_relation_ambiguous")
        result: set[int] = set()
        for kind in related:
            if not isinstance(kind, str):
                raise ValueError("vikunja_relation_ambiguous")
            result.update(cls._relation_ids(task, kind))
        return result

    @staticmethod
    def _task_has_label(task: dict[str, Any], label_id: int) -> bool:
        if "labels" not in task:
            raise ValueError("mute_label_state_unreadable")
        labels = task["labels"]
        if labels is None:
            labels = []
        if not isinstance(labels, list):
            raise ValueError("mute_label_state_unreadable")
        seen: set[int] = set()
        for label in labels:
            if (
                not isinstance(label, dict)
                or not isinstance(label.get("id"), int)
                or not isinstance(label.get("title"), str)
            ):
                raise ValueError("mute_label_state_unreadable")
            identifier = int(label["id"])
            if identifier in seen:
                raise ValueError("mute_label_state_ambiguous")
            seen.add(identifier)
            if label["title"].casefold() == "mute" and identifier != label_id:
                raise ValueError("mute_label_state_ambiguous")
        return label_id in seen

    def _approval_snapshot(
        self,
        mapping: CaseMapping,
        comment_task_id: int,
        source_task_id: int,
        due: str,
        revision: str,
    ) -> tuple[int, int, str] | None:
        marker = (
            f"[COOP-DUE-APPROVAL v1] task={source_task_id} "
            f"due={normalize_due(due)} revision={revision}"
        )
        matches = [
            comment
            for comment in self._items(f"/tasks/{comment_task_id}/comments")
            if comment.get("comment") == marker
        ]
        if len(matches) != 1:
            return None
        comment = matches[0]
        author = comment.get("author")
        ambiguous_fields = {
            "author_id",
            "author_user_id",
            "user_id",
            "user",
            "created_by",
            "created_by_id",
            "updated_by",
            "creator",
            "owner",
        }
        comment_id = comment.get("id")
        author_id = author.get("id") if isinstance(author, dict) else None
        if (
            ambiguous_fields.intersection(comment)
            or (
                isinstance(author, dict)
                and {"author_id", "user_id", "created_by", "creator", "owner"}.intersection(author)
            )
            or not isinstance(comment_id, int)
            or isinstance(comment_id, bool)
            or comment_id <= 0
            or not isinstance(author_id, int)
            or isinstance(author_id, bool)
            or author_id == self._vikunja_bot_user_id
            or author_id != mapping.authorized_vikunja_user_id
        ):
            return None
        fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "version": "vikunja-comment-approval-v1",
                    "comment_task_id": comment_task_id,
                    "source_task_id": source_task_id,
                    "due": normalize_due(due),
                    "revision": revision,
                    "comment_id": comment_id,
                    "author_user_id": author_id,
                    "comment": marker,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        return comment_id, author_id, fingerprint

    def _activity_snapshot(
        self, task: dict[str, Any], project_id: int, view_id: int
    ) -> tuple[bool, str, str]:
        task_id = task.get("id")
        if (
            not isinstance(task_id, int)
            or isinstance(task_id, bool)
            or task.get("project_id") != project_id
        ):
            return False, "unreadable", "task_activity_unknown"
        project = self._get_json(f"/projects/{project_id}")
        if (
            not isinstance(project, dict)
            or project.get("id") != project_id
            or not isinstance(project.get("is_archived"), bool)
        ):
            return False, "unreadable", "task_activity_unknown"
        views = [
            item
            for item in self._items(f"/projects/{project_id}/views")
            if item.get("id") == view_id
        ]
        if (
            len(views) != 1
            or views[0].get("project_id") != project_id
            or views[0].get("view_kind") != "kanban"
        ):
            return False, "unreadable", "task_activity_unknown"
        bucket_groups = self._unpaginated_items(
            f"/projects/{project_id}/views/{view_id}/buckets/tasks"
        )
        bucket_by_id: dict[int, str] = {}
        task_matches: list[tuple[int, dict[str, Any]]] = []
        for bucket in bucket_groups:
            bucket_id = bucket.get("id")
            title = bucket.get("title")
            count = bucket.get("count")
            tasks = bucket.get("tasks")
            if tasks is None and count == 0:
                tasks = []
            if (
                not isinstance(bucket_id, int)
                or isinstance(bucket_id, bool)
                or bucket_id <= 0
                or not isinstance(title, str)
                or title not in _CANONICAL_BUCKETS
                or bucket_id in bucket_by_id
                or title in bucket_by_id.values()
                or not isinstance(count, int)
                or isinstance(count, bool)
                or count < 0
                or not isinstance(tasks, list)
                or len(tasks) != count
                or not all(isinstance(item, dict) for item in tasks)
            ):
                return False, "unreadable", "task_activity_unknown"
            bucket_by_id[bucket_id] = title
            task_matches.extend((bucket_id, item) for item in tasks if item.get("id") == task_id)
        if len(task_matches) != 1:
            return False, "unreadable", "task_activity_unknown"
        bucket_id, current = task_matches[0]
        done = current.get("done")
        exact_done = task.get("done")
        if (
            current.get("project_id") != project_id
            or not isinstance(done, bool)
            or not isinstance(exact_done, bool)
            or exact_done != done
            or not isinstance(bucket_id, int)
            or isinstance(bucket_id, bool)
            or bucket_id not in bucket_by_id
        ):
            return False, "unreadable", "task_activity_unknown"
        title = bucket_by_id[bucket_id]
        exact_has_archive = "is_archived" in task
        view_has_archive = "is_archived" in current
        if exact_has_archive != view_has_archive:
            return False, "unreadable", "task_activity_unknown"
        archived_marker = False
        if exact_has_archive:
            exact_archived = task.get("is_archived")
            view_archived = current.get("is_archived")
            if (
                not isinstance(exact_archived, bool)
                or not isinstance(view_archived, bool)
                or exact_archived != view_archived
            ):
                return False, "unreadable", "task_activity_unknown"
            archived_marker = exact_archived
        snapshot = {
            "task_id": task_id,
            "project_id": project_id,
            "view_id": view_id,
            "bucket_id": bucket_id,
            "bucket": title,
            "done": done,
            "task_archived": archived_marker,
            "project_archived": project["is_archived"],
        }
        fingerprint = hashlib.sha256(
            json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        terminal = done or archived_marker or project["is_archived"] or title == _TERMINAL_BUCKET
        return (not terminal, fingerprint, "task_terminal" if terminal else "")

    def case(self, mapping: CaseMapping) -> CaseEvidence:
        ha = self._task_raw(mapping.ha_video_task_id)
        coop = self._task_raw(mapping.coop_task_id)
        master = (
            self._task_raw(mapping.master_task_id) if mapping.master_task_id is not None else None
        )
        due = ha.get("due_date")
        if due in {"", "0001-01-01T00:00:00Z"}:
            due = None
        if due is not None and not isinstance(due, str):
            raise ValueError("vikunja_due_invalid")
        revision = ha.get("updated")
        if not isinstance(revision, str) or not revision:
            raise ValueError("vikunja_revision_invalid")
        approval = (
            None
            if due is None
            else self._approval_snapshot(
                mapping,
                mapping.coop_task_id,
                mapping.ha_video_task_id,
                due,
                revision,
            )
        )
        proof = due is None or approval is not None
        observation = DueObservation(
            mapping.ha_video_task_id,
            due,
            revision,
            "",
            "human" if proof else "unknown",
            mapping.coop_task_id,
            proof,
            None if approval is None else approval[0],
            None if approval is None else approval[1],
            "" if approval is None else approval[2],
        )
        try:
            ha_children = self._relation_ids(ha, "subtask")
            coop_parents = self._relation_ids(coop, "parenttask")
            topology_valid = (
                mapping.coop_task_id in ha_children and mapping.ha_video_task_id in coop_parents
            )
            reason = "topology_ha_deliverable_drift"
            if master is None:
                topology_valid = (
                    topology_valid
                    and mapping.topology == "single"
                    and ha_children == {mapping.coop_task_id}
                    and coop_parents == {mapping.ha_video_task_id}
                )
            else:
                master_children = self._relation_ids(master, "subtask")
                topology_valid = (
                    topology_valid
                    and mapping.topology == "package_deliverable"
                    and coop_parents == {mapping.ha_video_task_id, mapping.master_task_id}
                    and mapping.coop_task_id in master_children
                    and mapping.ha_video_task_id not in self._all_relation_ids(master)
                    and mapping.master_task_id not in self._all_relation_ids(ha)
                )
                reason = "topology_master_deliverable_ha_drift"
            mute_definitions = [
                label
                for label in self._items("/labels")
                if isinstance(label.get("title"), str) and label["title"].casefold() == "mute"
            ]
            if len(mute_definitions) != 1 or not isinstance(mute_definitions[0].get("id"), int):
                return CaseEvidence(observation, False, False, "mute_label_definition_ambiguous")
            mute_id = int(mute_definitions[0]["id"])
            muted = self._task_has_label(coop, mute_id) or (
                master is not None and self._task_has_label(master, mute_id)
            )
            coop_active, coop_activity, coop_activity_reason = self._activity_snapshot(
                coop, mapping.coop_project_id, mapping.coop_view_id
            )
            activity_active = coop_active
            activity_reason = f"coop_{coop_activity_reason}" if coop_activity_reason else ""
            activity_parts = [coop_activity]
            if master is not None:
                if mapping.master_project_id is None or mapping.master_view_id is None:
                    return CaseEvidence(
                        observation,
                        False,
                        False,
                        "master_activity_mapping_missing",
                        False,
                        "unreadable",
                    )
                master_active, master_activity, master_activity_reason = self._activity_snapshot(
                    master, mapping.master_project_id, mapping.master_view_id
                )
                activity_parts.append(master_activity)
                if not master_active:
                    activity_active = False
                    activity_reason = (
                        f"master_{master_activity_reason}"
                        if master_activity_reason
                        else "master_task_inactive"
                    )
            activity_fingerprint = hashlib.sha256("\x1f".join(activity_parts).encode()).hexdigest()
            return CaseEvidence(
                observation,
                muted,
                topology_valid,
                ("" if topology_valid else reason) or activity_reason,
                activity_active,
                activity_fingerprint,
            )
        except ValueError as error:
            return CaseEvidence(observation, False, False, str(error))

    def thread(self, thread_id: str) -> list[ThreadMessage]:
        if _ID.fullmatch(thread_id) is None:
            raise ValueError("gmail_thread_id_invalid")
        authorized = self._gmail.authorize()
        url = f"{GMAIL_API}/threads/{urllib.parse.quote(thread_id, safe='')}?format=full"
        status, raw = self._gmail._json("GET", url, token=authorized.access_token)
        if status != 200 or raw.get("id") != thread_id:
            raise ValueError("gmail_thread_read_failed")
        entries = raw.get("messages")
        if not isinstance(entries, list) or not 1 <= len(entries) <= 100:
            raise ValueError("gmail_thread_incomplete")
        result: list[ThreadMessage] = []
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError("gmail_thread_invalid")
            headers = _validated_headers(entry)
            parsed = parse_message(entry)
            rfc_id = headers.get("message-id", "")
            language = headers.get("content-language", "").casefold().split(",", maxsplit=1)[0]
            language = language.split("-", maxsplit=1)[0]
            if not rfc_id.startswith("<") or not rfc_id.endswith(">"):
                raise ValueError("gmail_message_id_header_invalid")
            result.append(
                ThreadMessage(
                    parsed.message_id,
                    parsed.thread_id,
                    parsed.sender,
                    parsed.recipient,
                    parsed.text,
                    parsed.labels,
                    parsed.internal_date,
                    parsed.has_attachments,
                    language if language in {"de", "en"} else "unknown",
                    rfc_id,
                    headers.get("subject", ""),
                    hashlib.sha256(
                        json.dumps(
                            entry,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        ).encode()
                    ).hexdigest(),
                )
            )
        return result


class LiveCommentSource(LiveReadSource):
    """Live-only source with the narrow Vikunja ledger-comment capability."""

    def append_comment(self, task_id: int, comment: str, event_key: str) -> None:
        if any(
            event_key in str(item.get("comment", ""))
            for item in self._items(f"/tasks/{task_id}/comments")
        ):
            return
        try:
            response = httpx.post(
                f"{self._vikunja_url}/api/v2/tasks/{task_id}/comments",
                headers=self._headers,
                json={"comment": comment},
                timeout=30,
                follow_redirects=False,
            )
        except httpx.HTTPError as error:
            raise ValueError("vikunja_comment_write_uncertain") from error
        if response.status_code not in {200, 201}:
            raise ValueError("vikunja_comment_write_uncertain")
        created = response.json()
        if not isinstance(created, dict) or event_key not in str(created.get("comment", "")):
            raise ValueError("vikunja_comment_write_uncertain")
