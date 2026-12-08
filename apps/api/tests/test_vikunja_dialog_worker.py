from __future__ import annotations

import pytest

from app.vikunja_agent_bridge.worker import (
    Comment,
    DialogConfig,
    DialogWorker,
    HermesClient,
    MemoryStore,
    VikunjaClient,
)

pytestmark = pytest.mark.no_db


class FakeVikunja(VikunjaClient):
    def __init__(self) -> None:
        self.comments: list[Comment] = []
        self.written: list[tuple[int, str, int]] = []
        self.profile = {"id": 2, "is_admin": False, "username": "coop-bot"}

    def attest(self) -> dict[str, object]:
        return self.profile

    def list_comments(self, task_id: int) -> list[Comment]:
        return [item for item in self.comments if item.task_id == task_id]

    def write_comment(self, task_id: int, body: str, *, actor_id: int) -> int:
        self.written.append((task_id, body, actor_id))
        return 9000 + len(self.written)


class FakeHermes(HermesClient):
    def __init__(self) -> None:
        self.calls: list[dict[str, str]] = []
        self.status = "completed"
        self.output = "Fertig."
        self.resolved: list[tuple[str, str, int]] = []
        self.features: dict[str, object] = {
            "run_submission": True,
            "run_status": True,
            "runs_idempotency": {"durable": True, "retention_seconds": 86400},
            "run_unknown_resolution": True,
        }

    def capabilities(self) -> dict[str, object]:
        return {"features": self.features}

    def submit(self, *, session_id: str, admission_key: str, text: str) -> str:
        self.calls.append({"session_id": session_id, "admission_key": admission_key, "text": text})
        return "run-1"

    def status_of(self, run_id: str) -> dict[str, object]:
        return {
            "run_id": run_id,
            "status": self.status,
            "output": self.output,
            "session_id": self.calls[-1]["session_id"],
            "admission_id": "adm-1",
            "execution_generation": 1,
        }

    def resolve_unknown(self, run_id: str, *, admission_id: str, generation: int) -> str:
        self.resolved.append((run_id, admission_id, generation))
        return "interrupted"


def _config() -> DialogConfig:
    return DialogConfig(
        mode="reply-only",
        armed=True,
        instance_key="local",
        project_id=3,
        human_user_id=1,
        bot_user_id=2,
        bot_username_sha256="a" * 64,
        profile="coop-dialog",
        approved_sha="b" * 40,
        source_sha="b" * 40,
    )


def test_human_comment_submits_exactly_one_hermes_run() -> None:
    vikunja = FakeVikunja()
    vikunja.comments = [
        Comment(task_id=10, comment_id=1, actor_id=1, text="Bitte prüfen", imported=False)
    ]
    hermes = FakeHermes()
    worker = DialogWorker(config=_config(), store=MemoryStore(), vikunja=vikunja, hermes=hermes)
    worker.baseline(task_id=10)
    vikunja.comments.append(
        Comment(task_id=10, comment_id=2, actor_id=1, text="Neue Frage", imported=False)
    )

    worker.poll(task_id=10)

    assert len(hermes.calls) == 1
    assert hermes.calls[0]["text"] == "Neue Frage"
    assert vikunja.written == []


def test_bot_and_imported_comments_never_submit_runs() -> None:
    vikunja = FakeVikunja()
    hermes = FakeHermes()
    worker = DialogWorker(config=_config(), store=MemoryStore(), vikunja=vikunja, hermes=hermes)
    worker.baseline(task_id=10)
    vikunja.comments.extend(
        [
            Comment(task_id=10, comment_id=3, actor_id=2, text="Bot-Text", imported=False),
            Comment(task_id=10, comment_id=4, actor_id=1, text="Import", imported=True),
        ]
    )

    worker.poll(task_id=10)

    assert hermes.calls == []


def test_only_terminal_completed_run_is_delivered_once() -> None:
    vikunja = FakeVikunja()
    vikunja.comments = [Comment(task_id=10, comment_id=1, actor_id=1, text="alt", imported=False)]
    hermes = FakeHermes()
    hermes.status = "running"
    worker = DialogWorker(config=_config(), store=MemoryStore(), vikunja=vikunja, hermes=hermes)
    worker.baseline(task_id=10)
    vikunja.comments.append(
        Comment(task_id=10, comment_id=5, actor_id=1, text="Bitte antworten", imported=False)
    )
    worker.poll(task_id=10)
    worker.deliver(task_id=10)
    assert vikunja.written == []

    hermes.status = "completed"
    hermes.output = "Die finale Antwort."
    worker.deliver(task_id=10)
    worker.deliver(task_id=10)

    assert len(vikunja.written) == 1
    task_id, body, actor = vikunja.written[0]
    assert task_id == 10
    assert actor == 2
    assert body.startswith("Die finale Antwort.")
    assert "dialog-delivery:" in body


def test_lost_ack_reconciles_existing_marker_without_second_write() -> None:
    vikunja = FakeVikunja()
    hermes = FakeHermes()
    store = MemoryStore()
    worker = DialogWorker(config=_config(), store=store, vikunja=vikunja, hermes=hermes)
    worker.baseline(task_id=10)
    vikunja.comments.append(
        Comment(task_id=10, comment_id=6, actor_id=1, text="Noch einmal", imported=False)
    )
    worker.poll(task_id=10)
    admission = next(iter(store.runs))
    marker = f"dialog-delivery:{admission[:16]}"
    vikunja.comments.append(
        Comment(task_id=10, comment_id=7, actor_id=2, text=f"Schon da\n\n{marker}", imported=False)
    )

    worker.deliver(task_id=10)

    assert vikunja.written == []
    assert store.delivered(admission)


def test_inherited_mute_blocks_runs_and_delivery() -> None:
    vikunja = FakeVikunja()
    hermes = FakeHermes()
    worker = DialogWorker(config=_config(), store=MemoryStore(), vikunja=vikunja, hermes=hermes)
    worker.baseline(task_id=10)
    vikunja.comments.append(
        Comment(task_id=10, comment_id=8, actor_id=1, text="Trotz Mute", imported=False)
    )
    worker.set_mute(task_id=10, muted=True, inherited=True)

    worker.poll(task_id=10)
    worker.deliver(task_id=10)

    assert hermes.calls == []
    assert vikunja.written == []


def test_unknown_run_is_resolved_without_a_new_submission() -> None:
    vikunja = FakeVikunja()
    hermes = FakeHermes()
    hermes.status = "unknown"
    worker = DialogWorker(config=_config(), store=MemoryStore(), vikunja=vikunja, hermes=hermes)
    worker.baseline(task_id=10)
    vikunja.comments.append(
        Comment(task_id=10, comment_id=9, actor_id=1, text="Unklar", imported=False)
    )
    worker.poll(task_id=10)
    before = len(hermes.calls)

    worker.recover(task_id=10)

    assert len(hermes.calls) == before
    assert hermes.resolved == [("run-1", "adm-1", 1)]
    assert vikunja.written == []


def test_missing_capability_fails_closed_before_any_run() -> None:
    vikunja = FakeVikunja()
    hermes = FakeHermes()
    hermes.features["run_unknown_resolution"] = False
    worker = DialogWorker(config=_config(), store=MemoryStore(), vikunja=vikunja, hermes=hermes)
    worker.baseline(task_id=10)
    vikunja.comments.append(
        Comment(task_id=10, comment_id=10, actor_id=1, text="Trotz Lücke", imported=False)
    )

    with pytest.raises(ValueError, match="capabilities_incomplete"):
        worker.poll(task_id=10)

    assert hermes.calls == []


def test_disarmed_worker_never_submits_or_writes() -> None:
    vikunja = FakeVikunja()
    hermes = FakeHermes()
    config = _config()
    disarmed = DialogConfig(
        mode=config.mode,
        armed=False,
        instance_key=config.instance_key,
        project_id=config.project_id,
        human_user_id=config.human_user_id,
        bot_user_id=config.bot_user_id,
        bot_username_sha256=config.bot_username_sha256,
        profile=config.profile,
        approved_sha=config.approved_sha,
        source_sha=config.source_sha,
    )
    worker = DialogWorker(config=disarmed, store=MemoryStore(), vikunja=vikunja, hermes=hermes)
    worker.baseline(task_id=10)
    vikunja.comments.append(
        Comment(task_id=10, comment_id=11, actor_id=1, text="Nicht scharf", imported=False)
    )

    worker.poll(task_id=10)
    worker.deliver(task_id=10)

    assert hermes.calls == []
    assert vikunja.written == []
