"""Vikunja to Hermes dialog worker.

Poller is authoritative. Webhooks are never required. Baseline stores existing
comments as seen and never submits them. Only a new human comment becomes a run.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

from app.vikunja_agent_bridge.contract import BridgeMode, decide_baseline, effective_mute


@dataclass(frozen=True)
class Comment:
    task_id: int
    comment_id: int
    actor_id: int
    text: str
    imported: bool = False


@dataclass(frozen=True)
class DialogConfig:
    mode: str
    armed: bool
    instance_key: str
    project_id: int
    human_user_id: int
    bot_user_id: int
    bot_username_sha256: str
    profile: str
    approved_sha: str
    source_sha: str


class VikunjaClient:
    def attest(self) -> dict[str, object]:
        raise NotImplementedError

    def list_comments(self, task_id: int) -> list[Comment]:
        raise NotImplementedError

    def write_comment(self, task_id: int, body: str, *, actor_id: int) -> int:
        raise NotImplementedError


class HermesClient:
    def capabilities(self) -> dict[str, object]:
        raise NotImplementedError

    def submit(self, *, session_id: str, admission_key: str, text: str) -> str:
        raise NotImplementedError

    def status_of(self, run_id: str) -> dict[str, object]:
        raise NotImplementedError

    def resolve_unknown(self, run_id: str, *, admission_id: str, generation: int) -> str:
        raise NotImplementedError


@dataclass
class MemoryStore:
    seen: dict[tuple[str, int], int] = field(default_factory=dict)
    sessions: dict[tuple[str, int], str] = field(default_factory=dict)
    runs: dict[str, str] = field(default_factory=dict)
    deliveries: set[str] = field(default_factory=set)
    muted: dict[int, bool] = field(default_factory=dict)

    def delivered(self, admission: str) -> bool:
        return admission in self.deliveries

    def mark_delivered(self, admission: str) -> None:
        self.deliveries.add(admission)

    def watermark(self, instance: str, task_id: int) -> int | None:
        return self.seen.get((instance, task_id))

    def mark_seen(self, instance: str, task_id: int, comment_id: int) -> None:
        current = self.seen.get((instance, task_id), 0)
        self.seen[(instance, task_id)] = max(current, comment_id)

    def session_for(self, instance: str, task_id: int) -> str:
        key = (instance, task_id)
        if key not in self.sessions:
            self.sessions[key] = hashlib.sha256(f"{instance}:{task_id}".encode()).hexdigest()[:32]
        return self.sessions[key]


class DialogWorker:
    def __init__(
        self,
        *,
        config: DialogConfig,
        store: MemoryStore,
        vikunja: VikunjaClient,
        hermes: HermesClient,
    ) -> None:
        self.config = config
        self.store = store
        self.vikunja = vikunja
        self.hermes = hermes

    def set_mute(self, *, task_id: int, muted: bool, inherited: bool) -> None:
        self.store.muted[task_id] = effective_mute(
            task_muted=muted, inherited_master_muted=inherited, topology_known=True
        )

    def _muted(self, task_id: int) -> bool:
        return self.store.muted.get(task_id, False)

    def baseline(self, *, task_id: int) -> None:
        for comment in self.vikunja.list_comments(task_id):
            decision = decide_baseline(
                mode=BridgeMode.BASELINE,
                comment_id=comment.comment_id,
                watermark=None,
                muted=False,
            )
            if decision.store_as_seen:
                self.store.mark_seen(self.config.instance_key, task_id, comment.comment_id)

    def _require_capabilities(self) -> None:
        features = self.hermes.capabilities().get("features")
        idempotency = features.get("runs_idempotency") if isinstance(features, dict) else None
        retention = idempotency.get("retention_seconds") if isinstance(idempotency, dict) else None
        if (
            not isinstance(features, dict)
            or features.get("run_submission") is not True
            or features.get("run_status") is not True
            or features.get("run_unknown_resolution") is not True
            or not isinstance(idempotency, dict)
            or idempotency.get("durable") is not True
            or not isinstance(retention, int)
            or retention < 86400
        ):
            raise ValueError("capabilities_incomplete")

    def poll(self, *, task_id: int) -> None:
        if not self.config.armed or self.config.mode in {
            BridgeMode.BASELINE.value,
            BridgeMode.SHADOW.value,
        }:
            return
        self._require_capabilities()
        watermark = self.store.watermark(self.config.instance_key, task_id)
        comments = sorted(self.vikunja.list_comments(task_id), key=lambda item: item.comment_id)
        for comment in comments:
            if comment.actor_id == self.config.bot_user_id or comment.imported:
                self.store.mark_seen(self.config.instance_key, task_id, comment.comment_id)
                continue
            if comment.actor_id != self.config.human_user_id:
                self.store.mark_seen(self.config.instance_key, task_id, comment.comment_id)
                continue
            decision = decide_baseline(
                mode=BridgeMode(self.config.mode),
                comment_id=comment.comment_id,
                watermark=watermark,
                muted=self._muted(task_id),
            )
            if not decision.enqueue:
                self.store.mark_seen(self.config.instance_key, task_id, comment.comment_id)
                continue
            admission = hashlib.sha256(
                f"{self.config.instance_key}:{comment.comment_id}:{comment.text}".encode()
            ).hexdigest()
            if admission in self.store.runs:
                continue
            run_id = self.hermes.submit(
                session_id=self.store.session_for(self.config.instance_key, task_id),
                admission_key=admission,
                text=comment.text,
            )
            self.store.runs[admission] = run_id
            self.store.mark_seen(self.config.instance_key, task_id, comment.comment_id)

    def deliver(self, *, task_id: int) -> None:
        if not self.config.armed or self._muted(task_id):
            return
        for admission, run_id in list(self.store.runs.items()):
            if self.store.delivered(admission):
                continue
            status = self.hermes.status_of(run_id)
            if status.get("status") != "completed" or not isinstance(status.get("output"), str):
                continue
            marker = f"dialog-delivery:{admission[:16]}"
            if any(marker in comment.text for comment in self.vikunja.list_comments(task_id)):
                self.store.mark_delivered(admission)
                continue
            body = f"{status['output']}\n\n{marker}"
            self.vikunja.write_comment(task_id, body, actor_id=self.config.bot_user_id)
            self.store.mark_delivered(admission)

    def recover(self, *, task_id: int) -> None:
        for run_id in self.store.runs.values():
            status = self.hermes.status_of(run_id)
            if status.get("status") != "unknown":
                continue
            admission_id = status.get("admission_id")
            generation = status.get("execution_generation")
            if not isinstance(admission_id, str) or not isinstance(generation, int):
                continue
            self.hermes.resolve_unknown(run_id, admission_id=admission_id, generation=generation)
