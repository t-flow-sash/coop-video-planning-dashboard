from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest

from app.vikunja_agent_bridge.bindings import CaseBinding
from app.vikunja_agent_bridge.calendar_transport import CalendarWriter
from app.vikunja_agent_bridge.cli import LiveVikunja
from app.vikunja_agent_bridge.intents import DraftStore
from app.vikunja_agent_bridge.operations import VideoCreateAction, VideoCreateLedger
from app.vikunja_agent_bridge.runtime import DialogRuntime, RuntimeComment

pytestmark = pytest.mark.no_db


@pytest.fixture(autouse=True)
def account_fingerprint(monkeypatch) -> None:
    monkeypatch.setenv("GMAIL_ACCOUNT_SHA256", "f" * 64)
    monkeypatch.setenv("GMAIL_SOURCE_ID", "test-account")


class World:
    def __init__(self) -> None:
        self.comments: list[RuntimeComment] = []
        self.written: list[tuple[int, str]] = []
        self.buckets: dict[int, int] = {28: 12}
        self.tasks = {
            28: {
                "id": 28,
                "project_id": 3,
                "title": "Aqara",
                "due_date": None,
                "hex_color": "",
                "done": False,
                "related_tasks": {"parenttask": [{"id": 12}]},
            },
            12: {
                "id": 12,
                "project_id": 2,
                "title": "Aqara Video",
                "due_date": "2026-12-20",
                "hex_color": "009e73",
                "related_tasks": {"subtask": [{"id": 28}]},
            },
        }
        self.muted = False
        self.sends: list[str] = []
        self.submitted: list[str] = []
        self.runs: dict[str, dict[str, object]] = {}
        self.resolved: list[str] = []
        self.submit_failures = 0
        self.create_lost_ack = False
        self.create_calls = 0
        self.video_visibility_delay = 0
        self.relate_lost_ack = False
        self.relate_noop = False

    def list_project_comments(self, project_id: int) -> list[RuntimeComment]:
        return list(self.comments)

    def comments_containing(self, task_id: int, event_key: str) -> list[str]:
        return [
            body for item_task, body in self.written if item_task == task_id and event_key in body
        ]

    def post_comment(self, task_id: int, body: str, *, event_key: str) -> int:
        return self.write_comment(task_id, body)

    def write_comment(self, task_id: int, body: str) -> int:
        self.written.append((task_id, body))
        comment_id = 800 + len(self.written)
        self.comments.append(
            RuntimeComment(3, task_id, comment_id, 2, body, body.startswith("[OUT]"))
        )
        return comment_id

    def task_bucket(self, task_id: int) -> int:
        return self.buckets[task_id]

    def move_bucket(self, task_id: int, bucket_id: int) -> None:
        self.buckets[task_id] = bucket_id

    def latest_inbound(self, task_id: int) -> str:
        return "inbound-1"

    def reply_context(self, message_id: str) -> SimpleNamespace:
        assert message_id == "inbound-1"
        return SimpleNamespace(
            recipient="partner@example.test",
            thread_id="thread-1",
            subject="Re: Kooperation",
            in_reply_to="<in@mail>",
            references="<in@mail>",
        )

    def is_muted(self, task_id: int) -> bool:
        return self.muted

    def read(self, task_id: int) -> dict[str, object]:
        return dict(self.tasks[task_id])

    def update_due(self, task_id: int, due: str) -> None:
        self.tasks[task_id]["due_date"] = due

    def find_video(self, title: str) -> dict[str, object] | None:
        for task in self.tasks.values():
            if task["project_id"] == 2 and title.lower() in str(task["title"]).lower():
                return dict(task)
        return None

    def create_video(self, title: str, due: str) -> dict[str, object]:
        task_id = 200 + len(self.tasks)
        task = {
            "id": task_id,
            "project_id": 2,
            "title": title,
            "due_date": due,
            "hex_color": "009e73",
            "bucket_id": 1,
        }
        self.tasks[task_id] = task
        if self.create_lost_ack:
            self.create_lost_ack = False
            raise TimeoutError("create_ack_lost")
        return dict(task)

    def create_video_once(self, action: VideoCreateAction) -> dict[str, object]:
        self.create_calls += 1
        task_id = 200 + len(self.tasks)
        task = {
            "id": task_id,
            "project_id": action.project_id,
            "title": action.title,
            "due_date": action.due_date,
            "description": action.marker,
            "created_by": {"id": action.actor_id},
            "hex_color": "009e73",
            "bucket_id": 1,
            "related_tasks": {},
        }
        self.tasks[task_id] = task
        if self.create_lost_ack:
            self.create_lost_ack = False
            raise TimeoutError("create_ack_lost")
        return dict(task)

    def reconcile_video_create(self, action: VideoCreateAction) -> dict[str, object]:
        if self.video_visibility_delay:
            self.video_visibility_delay -= 1
            raise RuntimeError("video_create_not_visible")
        related = [
            task
            for task in self.tasks.values()
            if action.marker in str(task.get("description", ""))
        ]
        exact = [
            task
            for task in related
            if task.get("project_id") == action.project_id
            and task.get("title") == action.title
            and str(task.get("due_date", ""))[:10] == action.due_date
            and task.get("description") == action.marker
            and task.get("created_by") == {"id": action.actor_id}
        ]
        if len(related) != len(exact):
            raise RuntimeError("video_create_contradiction")
        if len(exact) > 1:
            raise RuntimeError("video_create_ambiguous")
        if not exact:
            raise RuntimeError("video_create_not_visible")
        return dict(exact[0])

    def ensure_video_bucket(self, task_id: int) -> None:
        self.tasks[task_id]["bucket_id"] = 7

    def relate(self, parent_id: int, child_id: int) -> None:
        if self.relate_noop:
            return
        self.tasks[parent_id].setdefault("related_tasks", {}).setdefault("subtask", []).append(
            {"id": child_id}
        )
        self.tasks[child_id].setdefault("related_tasks", {}).setdefault("parenttask", []).append(
            {"id": parent_id}
        )
        if self.relate_lost_ack:
            self.relate_lost_ack = False
            raise TimeoutError("relation_ack_lost")

    def comment(self, task_id: int, body: str) -> int:
        return self.write_comment(task_id, body)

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
        if self.submit_failures:
            self.submit_failures -= 1
            raise TimeoutError("hermes_ack_lost")
        self.submitted.append(text)
        run_id = f"run-{len(self.submitted)}"
        self.runs[run_id] = {"status": "completed", "output": "Kurze Antwort."}
        return run_id

    def status_of(self, run_id: str) -> dict[str, object]:
        return self.runs[run_id]

    def resolve_unknown(self, run_id: str, *, admission_id: str, generation: int) -> str:
        self.resolved.append(run_id)
        self.runs[run_id] = {"status": "completed", "output": "Wiederhergestellt."}
        return "completed"

    def send_reply(self, **kwargs: str) -> str:
        self.sends.append(kwargs["recipient"])
        return "msg-1"

    def reconcile(self, **kwargs: str) -> object | None:
        if self.sends:
            return SimpleNamespace(message_id="msg-1", verified=True)
        return None


class WorldCalendar:
    def __init__(self) -> None:
        self.events: dict[str, dict[str, object]] = {}

    def get_event(self, calendar_id: str, event_id: str) -> dict[str, object] | None:
        return self.events.get(event_id)

    def insert_event(self, calendar_id: str, event: dict[str, object]) -> None:
        self.events[str(event["id"])] = event

    def update_event(self, calendar_id: str, event_id: str, event: dict[str, object]) -> None:
        self.events[event_id] = event


class WorldGate:
    def assert_writable(self, action: str) -> None:
        assert action

    def assert_armed(self) -> None:
        return None

    def claim_send(self, action_key: str) -> bool:
        assert action_key
        return True


def _runtime(tmp_path, world: World) -> DialogRuntime:
    runtime = DialogRuntime(
        tmp_path / "bridge.db",
        world,
        world,
        project_id=3,
        gmail=world,
        tasks=world,
        gate=WorldGate(),
    )
    runtime.bindings.register(CaseBinding(28, "aqara-main", 12))
    return runtime


def test_draft_request_creates_one_current_draft_and_bucket_13(tmp_path) -> None:
    world = World()
    world.comments.append(RuntimeComment(3, 28, 1, 1, "Bitte Entwurf fuer Aqara", False))
    runtime = _runtime(tmp_path, world)

    runtime.poll()

    assert world.buckets[28] == 13
    assert any("draft-id:" in body for _task, body in world.written)
    assert world.submitted == []
    assert world.sends == []


def test_integration_due_without_video_does_not_create_one(tmp_path) -> None:
    world = World()
    world.comments.append(
        RuntimeComment(3, 28, 1, 1, "Integration faellig 2026-12-21 fuer Missing", False)
    )
    runtime = _runtime(tmp_path, world)

    runtime.poll()

    assert all(task["id"] != 200 + len(world.tasks) or task["project_id"] != 2 for task in [])
    assert not any(task["title"] == "Missing" for task in world.tasks.values())
    assert world.sends == []


def test_approval_sends_only_for_actor_1_current_draft(tmp_path) -> None:
    world = World()
    runtime = _runtime(tmp_path, world)
    world.comments.append(RuntimeComment(3, 28, 1, 1, "Bitte Entwurf fuer Aqara", False))
    runtime.poll()
    world.comments.append(RuntimeComment(3, 28, 802, 1, "schick raus", False))

    runtime.poll()

    assert world.sends == ["partner@example.test"]
    assert world.buckets[28] == 14
    assert any(body.startswith("[OUT]") for _task, body in world.written)


def test_fresh_partner_send_uses_project_owner_and_current_bot_without_member_list(
    tmp_path,
) -> None:
    world = World()
    runtime = _runtime(tmp_path, world)
    world.comments.append(RuntimeComment(3, 28, 1, 1, "Bitte Entwurf fuer Aqara", False))
    runtime.poll()
    approval = RuntimeComment(3, 28, 802, 1, "schick raus", False)
    world.comments.append(approval)

    class RestrictedIdentityClient:
        def __init__(self) -> None:
            self.calls: list[object] = []

        def current_user(self) -> dict[str, object]:
            self.calls.append("current_user")
            return {"id": 2, "is_admin": False}

        def project_owner_id(self, project_id: int) -> int:
            self.calls.append(("project_owner_id", project_id))
            return 1

        def list_project_members(self, project_id: int) -> list[dict[str, object]]:
            raise AssertionError(f"member-list endpoint forbidden for project {project_id}")

    class FinalSendGateway(LiveVikunja):
        def __init__(self, client: RestrictedIdentityClient) -> None:
            super().__init__("http://127.0.0.1:3456", "token", client)

        def list_project_comments(self, project_id: int) -> list[RuntimeComment]:
            assert project_id == 3
            return world.list_project_comments(project_id)

        def task_bucket(self, task_id: int) -> int:
            return world.task_bucket(task_id)

        def latest_inbound(self, task_id: int) -> str:
            return world.latest_inbound(task_id)

        def is_muted(self, task_id: int) -> bool:
            return world.is_muted(task_id)

    identity = RestrictedIdentityClient()
    runtime.vikunja = FinalSendGateway(identity)

    send = runtime._fresh_partner_send(approval)

    assert send.task_id == 28
    assert identity.calls == ["current_user", ("project_owner_id", 3)]


def test_approval_revalidates_exact_payload_immediately_before_claim(tmp_path) -> None:
    world = World()
    runtime = _runtime(tmp_path, world)
    world.comments.append(RuntimeComment(3, 28, 1, 1, "Bitte Entwurf fuer Aqara", False))
    runtime.poll()
    with sqlite3.connect(runtime.database) as connection:
        connection.execute("UPDATE draft_binding SET recipient='other@example.test'")
    world.comments.append(RuntimeComment(3, 28, 802, 1, "schick raus", False))

    runtime.poll()

    assert world.sends == []
    current = DraftStore(runtime.database).current(28)
    assert current is not None
    assert DraftStore(runtime.database).challenge(current.draft_id) is not None


def test_bot_and_imported_comments_do_not_run_or_send(tmp_path) -> None:
    world = World()
    world.comments.extend(
        [
            RuntimeComment(3, 28, 1, 2, "Bottext", False),
            RuntimeComment(3, 28, 2, 1, "[IN] alt", True),
        ]
    )
    runtime = _runtime(tmp_path, world)

    runtime.poll()
    runtime.deliver()

    assert world.submitted == []
    assert world.sends == []
    assert len(world.written) == 1
    assert "import_provenance_invalid" in world.written[0][1]


def test_approval_without_current_draft_never_enters_generic_hermes(tmp_path) -> None:
    world = World()
    world.comments.append(RuntimeComment(3, 28, 1, 1, "schick raus", False))
    runtime = _runtime(tmp_path, world)

    runtime.poll()

    assert world.submitted == []
    assert world.sends == []


def test_mute_blocks_delivery_and_send(tmp_path) -> None:
    world = World()
    world.muted = True
    world.comments.append(RuntimeComment(3, 28, 1, 1, "schick raus", False))
    runtime = _runtime(tmp_path, world)

    runtime.poll()
    runtime.deliver()

    assert world.sends == []
    assert world.submitted == []


def test_unknown_run_is_resolved_before_delivery(tmp_path) -> None:
    world = World()
    world.comments.append(RuntimeComment(3, 28, 1, 1, "Wie ist der Stand?", False))
    runtime = _runtime(tmp_path, world)
    runtime.poll()
    run_id = next(iter(world.runs))
    world.runs[run_id] = {"status": "unknown", "admission_id": "adm", "execution_generation": 1}

    runtime.deliver()

    assert world.resolved == [run_id]
    assert any("dialog-response:" in body for _task, body in world.written)
    assert not any(body.startswith("[OUT]") for _task, body in world.written)


def test_duplicate_current_drafts_are_repaired(tmp_path) -> None:
    database = tmp_path / "bridge.db"
    with sqlite3.connect(database) as connection:
        connection.execute(
            """
            CREATE TABLE draft (
                draft_id TEXT PRIMARY KEY, task_id INTEGER, source_comment_id INTEGER,
                actor_id INTEGER, revision INTEGER, language TEXT, body TEXT,
                payload_hash TEXT, status TEXT, superseded_by TEXT
            )
            """
        )
        connection.executemany(
            "INSERT INTO draft VALUES (?, 28, 1, 1, ?, 'de', ?, ?, 'current', NULL)",
            [("old", 1, "alt", "a" * 64), ("new", 2, "neu", "b" * 64)],
        )
    world = World()
    DialogRuntime(database, world, world, project_id=3, gmail=world, tasks=world)

    with sqlite3.connect(database) as connection:
        current = connection.execute(
            "SELECT draft_id FROM draft WHERE status = 'current'"
        ).fetchall()
    assert current == [("new",)]


def test_repeated_runtime_initialization_is_schema_read_only(tmp_path) -> None:
    database = tmp_path / "bridge.db"
    world = World()
    first = DialogRuntime(database, world, world, project_id=3, gmail=world, tasks=world)
    first.bindings.register(CaseBinding(28, "aqara-main", 12))
    with sqlite3.connect(database) as connection:
        before = int(connection.execute("PRAGMA schema_version").fetchone()[0])

    DialogRuntime(database, world, world, project_id=3, gmail=world, tasks=world)

    with sqlite3.connect(database) as connection:
        after = int(connection.execute("PRAGMA schema_version").fetchone()[0])
    assert after == before


def test_runtime_rejects_weakened_current_draft_index(tmp_path) -> None:
    database = tmp_path / "bridge.db"
    with sqlite3.connect(database) as connection:
        connection.execute(
            """
            CREATE TABLE draft (
                draft_id TEXT PRIMARY KEY, task_id INTEGER, source_comment_id INTEGER,
                actor_id INTEGER, revision INTEGER, language TEXT, body TEXT,
                payload_hash TEXT, status TEXT, superseded_by TEXT
            )
            """
        )
        connection.execute(
            "CREATE UNIQUE INDEX draft_one_current ON draft(task_id) WHERE status = 'current' AND 0"
        )
    world = World()

    with pytest.raises(ValueError, match="draft_index_invalid"):
        DialogRuntime(database, world, world, project_id=3, gmail=world, tasks=world)


def test_comment_checkpoint_retries_after_provider_failure_and_review_is_deduplicated(
    tmp_path,
) -> None:
    world = World()
    world.submit_failures = 1
    world.comments.append(RuntimeComment(3, 28, 1, 1, "Wie ist der Stand?", False))
    runtime = _runtime(tmp_path, world)

    runtime.poll()
    runtime.poll()

    assert world.submitted == ["Wie ist der Stand?"]
    assert sum("dialog-review:local:28:1" in body for _task, body in world.written) == 1


def test_non_executable_send_is_visible_review_not_silent(tmp_path) -> None:
    world = World()
    world.comments.append(RuntimeComment(3, 28, 1, 1, "schick raus", False))
    runtime = _runtime(tmp_path, world)

    runtime.poll()

    assert world.sends == []
    assert any("Grund: no_current_draft" in body for _task, body in world.written)


def test_shadow_attests_real_ready_binding_outbox_and_zero_writes(tmp_path) -> None:
    world = World()
    runtime = _runtime(tmp_path, world)
    world.comments.append(RuntimeComment(3, 28, 1, 1, "Bitte Entwurf fuer Aqara", False))
    runtime.poll()
    before = list(world.written)

    evidence = runtime.shadow()

    assert all(
        evidence[field] == 0
        for field in (
            "comments",
            "inbounds",
            "bindings",
            "package_bindings",
            "mute",
            "transitions",
            "send_ready",
            "approvals",
            "send_uncertain",
            "outbox",
            "writes",
            "submitted",
        )
    )
    assert world.written == before


def test_due_date_updates_bound_tasks_and_calendar_with_readback(tmp_path) -> None:
    world = World()
    runtime = _runtime(tmp_path, world)
    calendar = WorldCalendar()
    runtime.calendar = CalendarWriter(tmp_path / "bridge.db", calendar, "calendar@test")
    world.comments.append(RuntimeComment(3, 28, 1, 1, "Integration fällig 2026-12-21", False))

    runtime.poll()
    runtime.poll()

    assert world.tasks[28]["due_date"] == "2026-12-21"
    assert world.tasks[12]["due_date"] == "2026-12-21"
    assert len(calendar.events) == 1
    assert next(iter(calendar.events.values()))["start"] == {"date": "2026-12-21"}


def test_runtime_rejects_submission_without_durable_idempotency(tmp_path) -> None:
    world = World()
    world.comments.append(RuntimeComment(3, 28, 1, 1, "Wie ist der Stand?", False))
    world.capabilities = lambda: {  # type: ignore[method-assign]
        "features": {
            "run_submission": True,
            "run_status": True,
            "run_unknown_resolution": True,
        }
    }
    runtime = _runtime(tmp_path, world)

    with pytest.raises(ValueError, match="capabilities_incomplete"):
        runtime.poll()

    assert world.submitted == []


def test_natural_english_decline_and_correction_create_real_draft_revisions(tmp_path) -> None:
    world = World()
    runtime = _runtime(tmp_path, world)
    world.comments.append(
        RuntimeComment(3, 28, 1, 1, "Draft in English: decline due to capacity", False)
    )
    runtime.poll()
    first = DraftStore(tmp_path / "bridge.db").current(28)
    assert first is not None and first.language == "en" and "decline" in first.body

    world.comments.append(RuntimeComment(3, 28, 802, 1, "Please make the draft shorter", False))
    runtime.poll()
    second = DraftStore(tmp_path / "bridge.db").current(28)
    assert second is not None and second.revision == 2 and second.draft_id != first.draft_id
    assert first.body != second.body

    _language, base = runtime._draft_text("Bitte Entwurf formulieren")
    _language, corrected = runtime._draft_text("Den Satz zu Nutzungsrechten entfernen", base, "de")
    assert "Nutzungsrechte" in base and "Nutzungsrechte" not in corrected


def test_dedicated_video_creates_relates_and_persists_binding(tmp_path) -> None:
    world = World()
    world.tasks[29] = {
        "id": 29,
        "project_id": 3,
        "title": "Neue Kooperation",
        "due_date": "2027-01-10",
        "hex_color": "",
        "done": False,
        "related_tasks": {},
    }
    runtime = DialogRuntime(
        tmp_path / "bridge.db",
        world,
        world,
        project_id=3,
        gmail=world,
        tasks=world,
        gate=WorldGate(),
    )
    world.comments.append(RuntimeComment(3, 29, 1, 1, "Bitte eigenes Video anlegen", False))
    runtime.poll()
    binding = runtime.bindings.require(29)
    assert binding.delivery_kind == "dedicated" and binding.video_task_id is not None
    runtime._attest_case(29)


def test_dedicated_video_recovers_create_and_relation_lost_ack(tmp_path) -> None:
    world = World()
    world.tasks[29] = {
        "id": 29,
        "project_id": 3,
        "title": "Lost ACK Kooperation",
        "due_date": "2027-01-10",
        "hex_color": "",
        "done": False,
        "related_tasks": {},
    }
    world.create_lost_ack = True
    world.relate_lost_ack = True
    runtime = DialogRuntime(
        tmp_path / "bridge.db",
        world,
        world,
        project_id=3,
        gmail=world,
        tasks=world,
        gate=WorldGate(),
    )
    world.comments.append(RuntimeComment(3, 29, 1, 1, "Bitte eigenes Video anlegen", False))

    runtime.poll()

    binding = runtime.bindings.require(29)
    assert binding.delivery_kind == "dedicated"
    runtime._attest_case(29)
    assert len([task for task in world.tasks.values() if task["project_id"] == 2]) == 2


def _video_claim(runtime: DialogRuntime, comment_id: int = 1) -> tuple[VideoCreateAction, str]:
    action = VideoCreateAction(
        source_event=f"local:comment:{comment_id}",
        coop_task_id=29,
        project_id=2,
        title="Lost ACK Kooperation",
        due_date="2027-01-10",
        actor_id=2,
    )
    ledger = VideoCreateLedger(runtime.database)
    key = ledger.claim(action)
    assert ledger.begin_create(key)
    return action, key


def test_video_create_eventual_consistency_reconciles_without_second_post(tmp_path) -> None:
    world = World()
    world.tasks[29] = {
        "id": 29,
        "project_id": 3,
        "title": "Lost ACK Kooperation",
        "due_date": "2027-01-10",
        "hex_color": "",
        "done": False,
        "related_tasks": {},
    }
    world.video_visibility_delay = 2
    runtime = DialogRuntime(
        tmp_path / "bridge.db",
        world,
        world,
        project_id=3,
        gmail=world,
        tasks=world,
        gate=WorldGate(),
    )
    world.comments.append(RuntimeComment(3, 29, 1, 1, "Bitte eigenes Video anlegen", False))

    runtime.poll()
    runtime.poll()
    assert world.create_calls == 1
    assert (
        VideoCreateLedger(runtime.database).status(
            VideoCreateAction(
                "local:comment:1", 29, 2, "Lost ACK Kooperation", "2027-01-10", 2
            ).action_key
        )
        == "WRITE_UNCERTAIN"
    )
    runtime.poll()

    assert world.create_calls == 1
    assert runtime.bindings.require(29).video_task_id is not None


def test_video_create_crash_before_provider_io_never_dispatches_later(tmp_path) -> None:
    world = World()
    world.tasks[29] = {
        "id": 29,
        "project_id": 3,
        "title": "Lost ACK Kooperation",
        "due_date": "2027-01-10",
        "hex_color": "",
        "done": False,
        "related_tasks": {},
    }
    runtime = DialogRuntime(
        tmp_path / "bridge.db",
        world,
        world,
        project_id=3,
        gmail=world,
        tasks=world,
        gate=WorldGate(),
    )
    _action, key = _video_claim(runtime)
    world.comments.append(RuntimeComment(3, 29, 1, 1, "Bitte eigenes Video anlegen", False))

    runtime.poll()
    runtime.poll()

    assert world.create_calls == 0
    assert VideoCreateLedger(runtime.database).status(key) == "WRITE_UNCERTAIN"


def test_video_create_crash_after_ack_reconciles_exact_marker_without_retry(tmp_path) -> None:
    world = World()
    world.tasks[29] = {
        "id": 29,
        "project_id": 3,
        "title": "Lost ACK Kooperation",
        "due_date": "2027-01-10",
        "hex_color": "",
        "done": False,
        "related_tasks": {},
    }
    runtime = DialogRuntime(
        tmp_path / "bridge.db",
        world,
        world,
        project_id=3,
        gmail=world,
        tasks=world,
        gate=WorldGate(),
    )
    action, _key = _video_claim(runtime)
    world.create_video_once(action)
    world.comments.append(RuntimeComment(3, 29, 1, 1, "Bitte eigenes Video anlegen", False))

    runtime.poll()

    assert world.create_calls == 1
    assert runtime.bindings.require(29).video_task_id is not None


def test_video_create_similar_unmarked_title_is_never_fuzzy_adopted(tmp_path) -> None:
    world = World()
    world.tasks[29] = {
        "id": 29,
        "project_id": 3,
        "title": "Lost ACK Kooperation",
        "due_date": "2027-01-10",
        "hex_color": "",
        "done": False,
        "related_tasks": {},
    }
    world.tasks[90] = {
        "id": 90,
        "project_id": 2,
        "title": "Lost ACK Kooperation ähnlich",
        "due_date": "2027-01-10",
        "description": "",
        "created_by": {"id": 2},
        "hex_color": "009e73",
        "bucket_id": 7,
        "related_tasks": {},
    }
    runtime = DialogRuntime(
        tmp_path / "bridge.db",
        world,
        world,
        project_id=3,
        gmail=world,
        tasks=world,
        gate=WorldGate(),
    )
    world.comments.append(RuntimeComment(3, 29, 1, 1, "Bitte eigenes Video anlegen", False))

    runtime.poll()

    assert world.create_calls == 1
    assert runtime.bindings.require(29).video_task_id != 90


def test_verified_video_create_is_reconciled_again_and_drift_becomes_sticky_review(
    tmp_path,
) -> None:
    world = World()
    world.tasks[29] = {
        "id": 29,
        "project_id": 3,
        "title": "Lost ACK Kooperation",
        "due_date": "2027-01-10",
        "hex_color": "",
        "done": False,
        "related_tasks": {},
    }
    world.relate_noop = True
    runtime = DialogRuntime(
        tmp_path / "bridge.db",
        world,
        world,
        project_id=3,
        gmail=world,
        tasks=world,
        gate=WorldGate(),
    )
    world.comments.append(RuntimeComment(3, 29, 1, 1, "Bitte eigenes Video anlegen", False))

    runtime.poll()
    action = VideoCreateAction("local:comment:1", 29, 2, "Lost ACK Kooperation", "2027-01-10", 2)
    ledger = VideoCreateLedger(runtime.database)
    assert ledger.status(action.action_key) == "VERIFIED"
    video_id = ledger.task_id(action.action_key)
    assert video_id is not None
    world.tasks[video_id]["title"] = "Nach Verifikation verändert"
    world.relate_noop = False

    with pytest.raises(RuntimeError, match="VIDEO_CREATE_REVIEW"):
        runtime._handle_intent(world.comments[0])

    assert world.create_calls == 1
    assert ledger.status(action.action_key) == "REVIEW"
    with pytest.raises(ValueError, match="binding_missing"):
        runtime.bindings.require(29)


def test_integration_links_existing_video_and_move_bucket_reads_back(tmp_path) -> None:
    world = World()
    world.tasks[29] = {
        "id": 29,
        "project_id": 3,
        "title": "Neue Kooperation",
        "due_date": "2027-01-10",
        "hex_color": "",
        "done": False,
        "related_tasks": {},
    }
    runtime = DialogRuntime(
        tmp_path / "bridge.db",
        world,
        world,
        project_id=3,
        gmail=world,
        tasks=world,
        gate=WorldGate(),
    )
    world.comments.append(
        RuntimeComment(3, 29, 1, 1, 'Integration mit Video "Aqara Video" verknüpfen', False)
    )
    runtime.poll()
    assert runtime.bindings.require(29).video_task_id == 12
    runtime._attest_case(29)

    world.comments.append(RuntimeComment(3, 29, 802, 1, "Status nach Umsetzung verschieben", False))
    runtime.poll()
    assert world.buckets[29] == 15


def test_mute_generation_rebaselines_without_unmute_catch_up(tmp_path) -> None:
    world = World()
    runtime = _runtime(tmp_path, world)
    runtime.poll()  # Persist the initial unmuted generation.

    world.muted = True
    world.comments.append(RuntimeComment(3, 28, 1, 1, "Während mute", False))
    runtime.poll()
    world.muted = False
    world.comments.append(RuntimeComment(3, 28, 2, 1, "Vor Unmute-Poll", False))
    runtime.poll()

    assert world.submitted == []

    world.comments.append(RuntimeComment(3, 28, 3, 1, "Wie ist der neue Stand?", False))
    runtime.poll()
    assert world.submitted == ["Wie ist der neue Stand?"]


def test_shadow_detects_same_cardinality_database_update(tmp_path) -> None:
    world = World()
    database = tmp_path / "bridge.db"
    runtime = _runtime(tmp_path, world)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO dialog_run(admission_key,task_id,run_id,delivered) "
            "VALUES ('admission',28,'before',1)"
        )
    world.comments.append(RuntimeComment(3, 28, 1, 1, "[IN] Nachricht", True))

    original = world.reply_context

    def mutating_reply_context(message_id: str) -> SimpleNamespace:
        with sqlite3.connect(database) as connection:
            connection.execute(
                "UPDATE dialog_run SET run_id='after' WHERE admission_key='admission'"
            )
        return original(message_id)

    world.reply_context = mutating_reply_context  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="shadow_state_mutated"):
        runtime.shadow()
