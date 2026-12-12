from __future__ import annotations

import pytest

from app.vikunja_agent_bridge.runtime import DialogRuntime, RuntimeComment

pytestmark = pytest.mark.no_db


class FakeVikunja:
    def __init__(self) -> None:
        self.comments: list[RuntimeComment] = []
        self.written: list[tuple[int, str]] = []
        self.muted_tasks: set[int] = set()

    def list_project_comments(self, project_id: int) -> list[RuntimeComment]:
        assert project_id == 3
        return list(self.comments)

    def write_comment(self, task_id: int, body: str) -> int:
        self.written.append((task_id, body))
        return 500 + len(self.written)

    def is_muted(self, task_id: int) -> bool:
        return task_id in self.muted_tasks


class FakeHermes:
    def __init__(self) -> None:
        self.submitted: list[dict[str, str]] = []
        self.status = "completed"
        self.output = "Kurzer Entwurf."

    def capabilities(self) -> dict[str, object]:
        return {
            "features": {
                "run_submission": True,
                "run_status": True,
                "run_unknown_resolution": True,
                "runs_idempotency": {"durable": True, "retention_seconds": 86400},
            }
        }

    def submit(self, *, session_id: str, admission_key: str, text: str) -> str:
        self.submitted.append(
            {"session_id": session_id, "admission_key": admission_key, "text": text}
        )
        return "run-9"

    def status_of(self, run_id: str) -> dict[str, object]:
        return {"status": self.status, "output": self.output, "run_id": run_id}


def test_baseline_does_not_submit_existing_human_comments(tmp_path) -> None:
    vikunja = FakeVikunja()
    vikunja.comments.append(RuntimeComment(3, 28, 10, 1, "passt so", False))
    hermes = FakeHermes()
    runtime = DialogRuntime(tmp_path / "bridge.db", vikunja, hermes, project_id=3)

    runtime.baseline()
    runtime.poll()

    assert hermes.submitted == []
    assert vikunja.written == []


def test_new_human_comment_delivers_exactly_one_marked_reply(tmp_path) -> None:
    vikunja = FakeVikunja()
    vikunja.comments.append(RuntimeComment(3, 28, 10, 1, "alter stand", False))
    hermes = FakeHermes()
    runtime = DialogRuntime(tmp_path / "bridge.db", vikunja, hermes, project_id=3)
    runtime.baseline()
    vikunja.comments.append(RuntimeComment(3, 28, 11, 1, "Wie ist der Stand bei Aqara?", False))

    runtime.poll()
    runtime.deliver()
    runtime.deliver()

    assert len(hermes.submitted) == 1
    assert hermes.submitted[0]["session_id"]
    assert len(vikunja.written) == 1
    task_id, body = vikunja.written[0]
    assert task_id == 28
    assert "dialog-response:" in body or "dialog-delivery:" in body
    assert "Kurzer Entwurf." in body


def test_bot_and_import_comments_never_start_runs(tmp_path) -> None:
    vikunja = FakeVikunja()
    hermes = FakeHermes()
    runtime = DialogRuntime(tmp_path / "bridge.db", vikunja, hermes, project_id=3)
    runtime.baseline()
    vikunja.comments.extend(
        [
            RuntimeComment(3, 28, 12, 2, "bot sagt hallo", False),
            RuntimeComment(3, 28, 13, 1, "[IN] Quelle: Gmail", True),
        ]
    )

    runtime.poll()

    assert hermes.submitted == []


def test_muted_completed_run_is_invalidated_and_never_catches_up(tmp_path) -> None:
    vikunja = FakeVikunja()
    hermes = FakeHermes()
    runtime = DialogRuntime(tmp_path / "bridge.db", vikunja, hermes, project_id=3)
    runtime.baseline()
    vikunja.comments.append(RuntimeComment(3, 28, 14, 1, "Wie ist der Stand?", False))
    runtime.poll()

    vikunja.muted_tasks.add(28)
    runtime.deliver()
    vikunja.muted_tasks.clear()
    runtime.deliver()

    assert vikunja.written == []
