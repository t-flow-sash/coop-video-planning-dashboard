from __future__ import annotations

import pytest

from app.vikunja_agent_bridge.runtime import DialogRuntime, RuntimeComment

pytestmark = pytest.mark.no_db


class FakeVikunja:
    def __init__(self) -> None:
        self.comments: list[RuntimeComment] = []
        self.written: list[tuple[int, str]] = []
        self.muted_tasks: set[int] = set()
        self.task_ids: set[int] = set()

    def list_project_comments(self, project_id: int) -> list[RuntimeComment]:
        assert project_id == 3
        return list(self.comments)

    def task_inventory(self, project_id: int) -> tuple[int, ...]:
        assert project_id == 3
        return tuple(sorted(self.task_ids | {item.task_id for item in self.comments}))

    def write_comment(self, task_id: int, body: str) -> int:
        self.written.append((task_id, body))
        comment_id = 500 + len(self.written)
        self.comments.append(RuntimeComment(3, task_id, comment_id, 2, body, False))
        return comment_id

    def comments_containing(self, task_id: int, event_key: str) -> list[str]:
        marker = f"Event-Key: {event_key}"
        return [
            body for found_task, body in self.written if found_task == task_id and marker in body
        ]

    def post_comment(self, task_id: int, body: str, *, event_key: str) -> int:
        return self.write_comment(task_id, body)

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


class FakeGate:
    def assert_writable(self, action: str) -> None:
        assert action

    def assert_armed(self) -> None:
        return None


def runtime_for(tmp_path, vikunja, hermes) -> DialogRuntime:
    return DialogRuntime(tmp_path / "bridge.db", vikunja, hermes, project_id=3, gate=FakeGate())


def test_baseline_does_not_submit_existing_human_comments(tmp_path) -> None:
    vikunja = FakeVikunja()
    vikunja.task_ids.update({28, 29})
    vikunja.comments.extend(
        [
            RuntimeComment(3, 28, 9, 2, "[IN]\nEvent-Key: gmail:source:m1", True, True),
            RuntimeComment(3, 28, 10, 1, "passt so", False),
        ]
    )
    hermes = FakeHermes()
    runtime = runtime_for(tmp_path, vikunja, hermes)

    receipt = runtime.baseline()
    runtime.poll()

    assert receipt["state"] == "SEALED"
    assert receipt["cutoff"] == 10
    assert receipt["denominator"] == 2
    assert receipt["task_denominator"] == 2
    assert receipt["raw_input_denominator"] == 1
    assert receipt["runs"] == receipt["drafts"] == receipt["approvals"] == receipt["outbox"] == 0
    with pytest.raises(ValueError, match="baseline_already_sealed"):
        runtime.baseline()

    assert hermes.submitted == []
    assert vikunja.written == []


def test_baseline_resumes_durable_preparing_snapshot_after_crash(tmp_path) -> None:
    vikunja = FakeVikunja()
    vikunja.task_ids.update({28, 29})
    vikunja.comments.append(RuntimeComment(3, 28, 10, 1, "Altbestand", False))
    runtime = runtime_for(tmp_path, vikunja, FakeHermes())
    with runtime._connect() as connection:
        connection.execute(
            "CREATE TRIGGER baseline_crash BEFORE INSERT ON seen_comment "
            "BEGIN SELECT RAISE(ABORT, 'crash'); END"
        )
    with pytest.raises(Exception, match="crash"):
        runtime.baseline()
    with runtime._connect() as connection:
        row = connection.execute(
            "SELECT state,cutoff,task_denominator FROM baseline_generation"
        ).fetchone()
        assert tuple(row) == ("PREPARING", 10, 2)
        connection.execute("DROP TRIGGER baseline_crash")
    vikunja.task_ids.add(30)
    vikunja.comments.append(RuntimeComment(3, 30, 11, 1, "Neu nach Cutoff", False))

    receipt = runtime.baseline()

    assert receipt["state"] == "SEALED"
    assert receipt["cutoff"] == 10
    assert receipt["task_denominator"] == 2
    with runtime._connect() as connection:
        seen = connection.execute(
            "SELECT comment_id FROM seen_comment ORDER BY comment_id"
        ).fetchall()
    assert [int(row[0]) for row in seen] == [10]


def test_baseline_resumes_after_mute_inventory_failure_without_catch_up(tmp_path) -> None:
    class MuteFailureVikunja(FakeVikunja):
        fail_mute = True

        def is_muted(self, task_id: int) -> bool:
            if self.fail_mute:
                raise ValueError("labels_unavailable")
            return super().is_muted(task_id)

    vikunja = MuteFailureVikunja()
    vikunja.task_ids.add(28)
    vikunja.comments.append(RuntimeComment(3, 28, 10, 1, "Altbestand", False))
    runtime = runtime_for(tmp_path, vikunja, FakeHermes())

    with pytest.raises(ValueError, match="labels_unavailable"):
        runtime.baseline()
    with runtime._connect() as connection:
        row = connection.execute(
            "SELECT state,cutoff,task_denominator FROM baseline_generation"
        ).fetchone()
        assert tuple(row) == ("PREPARING", 10, 1)

    vikunja.task_ids.add(30)
    vikunja.comments.append(RuntimeComment(3, 30, 11, 1, "Neu nach Cutoff", False))
    vikunja.fail_mute = False
    receipt = runtime.baseline()

    assert receipt["state"] == "SEALED"
    assert receipt["cutoff"] == 10
    assert receipt["task_denominator"] == 1
    with runtime._connect() as connection:
        seen = connection.execute(
            "SELECT comment_id FROM seen_comment ORDER BY comment_id"
        ).fetchall()
    assert [int(row[0]) for row in seen] == [10]


def test_new_human_comment_delivers_exactly_one_marked_reply(tmp_path) -> None:
    vikunja = FakeVikunja()
    vikunja.comments.append(RuntimeComment(3, 28, 10, 1, "alter stand", False))
    hermes = FakeHermes()
    runtime = runtime_for(tmp_path, vikunja, hermes)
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
    runtime = runtime_for(tmp_path, vikunja, hermes)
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
    runtime = runtime_for(tmp_path, vikunja, hermes)
    runtime.baseline()
    vikunja.comments.append(RuntimeComment(3, 28, 14, 1, "Wie ist der Stand?", False))
    runtime.poll()

    vikunja.muted_tasks.add(28)
    runtime.deliver()
    vikunja.muted_tasks.clear()
    runtime.deliver()

    assert vikunja.written == []
