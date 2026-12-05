"""Fail-closed live read adapters. This module has no Gmail send method."""

from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.parse
from typing import Any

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
    if any(headers.get(key, "").strip() for key in {"cc", "bcc", "reply-to"}):
        raise ValueError("gmail_additional_participant")
    return headers


_MAX_PAGES = 100


class LiveReadSource:
    """Read exact mapped Vikunja tasks, topology, labels and complete Gmail threads."""

    def __init__(self) -> None:
        self._vikunja_url = os.environ.get("VIKUNJA_URL", "").rstrip("/")
        self._vikunja_token = os.environ.get("VIKUNJA_TOKEN", "")
        if not self._vikunja_url.startswith("https://") or not self._vikunja_token:
            raise ValueError("vikunja_configuration_invalid")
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
            if not isinstance(total_pages, int) or not 1 <= total_pages < _MAX_PAGES + 1:
                raise ValueError("vikunja_pagination_invalid")
            if page == total_pages:
                return result
            if page > total_pages:
                raise ValueError("vikunja_pagination_invalid")
        raise ValueError("vikunja_pagination_invalid")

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
        labels = task.get("labels")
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

    def _approval_proven(self, task_id: int, due: str, revision: str) -> bool:
        marker = (
            f"[COOP-DUE-APPROVAL v1] task={task_id} due={normalize_due(due)} revision={revision}"
        )
        matches = [
            comment
            for comment in self._items(f"/tasks/{task_id}/comments")
            if comment.get("comment") == marker
        ]
        return (
            len(matches) == 1
            and isinstance(matches[0].get("author"), dict)
            and str(matches[0]["author"].get("username", "")).casefold() == "sascha"
        )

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
        proof = due is None or self._approval_proven(mapping.ha_video_task_id, due, revision)
        observation = DueObservation(
            mapping.ha_video_task_id,
            due,
            revision,
            "sascha" if proof else "",
            "human" if proof else "unknown",
            mapping.coop_task_id,
            proof,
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
            return CaseEvidence(
                observation, muted, topology_valid, "" if topology_valid else reason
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
