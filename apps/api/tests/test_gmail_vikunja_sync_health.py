"""Health-check contract: exit codes, sanitised errors, role and schema attest."""

from __future__ import annotations

import json
import re
from types import SimpleNamespace

import httpx
import pytest

from app.gmail_vikunja_sync import health

ROLE = health.EXPECTED_DATABASE_ROLE
DATABASE_URL = f"postgresql+psycopg://{ROLE}:secret-placeholder@192.0.2.10:5432/coop"
pytestmark = pytest.mark.no_db


class _Result:
    def __init__(self, value: object) -> None:
        self.value = value

    def scalar(self) -> object:
        return self.value


class _Connection:
    def __init__(self, role: str) -> None:
        self.role = role

    def __enter__(self) -> _Connection:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def execute(self, statement: object) -> _Result:
        if "current_user" in str(statement).lower():
            return _Result(self.role)
        return _Result(1)


class _Engine:
    def __init__(self, role: str = ROLE) -> None:
        self.role = role

    def connect(self) -> _Connection:
        return _Connection(self.role)


class _Session:
    def __init__(
        self, *, checkpoints: int, uncertain: int, head: str | None, head_error: bool = False
    ) -> None:
        self.checkpoints = checkpoints
        self.uncertain = uncertain
        self.head = head
        self.head_error = head_error

    def __enter__(self) -> _Session:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def scalar(self, statement: object) -> int:
        sql = str(statement).lower()
        if "gmail_vikunja_operation" in sql:
            return self.uncertain
        if "gmail_vikunja_sync_checkpoint" in sql:
            return self.checkpoints
        raise AssertionError(sql)

    def execute(self, statement: object) -> _Result:
        if self.head_error:
            raise RuntimeError("alembic_version does not exist")
        return _Result(self.head)


class _Config:
    def validate(self) -> _Config:
        return self


class _Transport:
    def __enter__(self) -> _Transport:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


class _Client:
    def __init__(self, config: object, transport: object) -> None:
        pass

    def attest(self) -> None:
        return None


def _patch(
    monkeypatch: pytest.MonkeyPatch,
    *,
    session: _Session,
    engine: _Engine | None = None,
    head: str | None = "head",
    config_error: Exception | None = None,
    database_url: str = DATABASE_URL,
) -> None:
    def config_factory() -> _Config:
        if config_error is not None:
            raise config_error
        return _Config()

    monkeypatch.setattr(health, "engine", engine or _Engine())
    monkeypatch.setattr(health, "Session", lambda _engine: session)
    monkeypatch.setattr(health, "_config_from_env", config_factory)
    monkeypatch.setattr(health, "VikunjaIntakeClient", _Client)
    monkeypatch.setattr(
        health,
        "httpx",
        SimpleNamespace(Client=lambda **kwargs: _Transport(), HTTPError=httpx.HTTPError),
    )
    monkeypatch.setattr(health, "expected_schema_head", lambda: head)
    monkeypatch.setenv("DATABASE_URL", database_url)


def test_healthy_run_returns_zero(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch(monkeypatch, session=_Session(checkpoints=3, uncertain=0, head="head"))
    assert health.main() == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "healthy": True,
        "checkpoints": 3,
        "uncertain": 0,
        "schema_current": "head",
        "schema_expected": "head",
        "schema_drift": False,
        "outcome": "OK",
    }


def test_uncertain_operations_exit_four(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch(monkeypatch, session=_Session(checkpoints=1, uncertain=2, head="head"))
    # Must not be 3: the oneshot unit treats exit 3 as a successful lock skip.
    assert health.main() == 4
    captured = capsys.readouterr()
    payload = json.loads(captured.err)
    assert payload["outcome"] == "UNCERTAIN_OPERATIONS"
    assert payload["uncertain"] == 2
    assert payload["healthy"] is False


def test_uncertain_exits_four_before_a_failing_attest(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A hung operation must win even when Vikunja attest cannot complete.

    Mocking attest() to succeed hides the production order bug: attest runs
    before the ledger read, and any exception is mapped to exit 1.
    """

    class _FailingClient:
        def __init__(self, config: object, transport: object) -> None:
            pass

        def attest(self) -> None:
            raise httpx.ConnectError("vikunja down")

    _patch(monkeypatch, session=_Session(checkpoints=1, uncertain=1, head="head"))
    monkeypatch.setattr(health, "VikunjaIntakeClient", _FailingClient)
    assert health.main() == 4
    payload = json.loads(capsys.readouterr().err)
    assert payload["outcome"] == "UNCERTAIN_OPERATIONS"
    assert payload["uncertain"] == 1


def test_database_role_mismatch_exit_two(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch(
        monkeypatch,
        session=_Session(checkpoints=0, uncertain=0, head="head"),
        engine=_Engine(role="postgres"),
    )
    assert health.main() == 2
    assert json.loads(capsys.readouterr().err)["outcome"] == "DATABASE_ROLE_MISMATCH"


def test_unpinned_database_role_is_rejected(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch(
        monkeypatch,
        session=_Session(checkpoints=0, uncertain=0, head="head"),
        database_url="postgresql+psycopg://someone_else:secret-placeholder@192.0.2.10:5432/coop",
    )
    assert health.main() == 2
    assert json.loads(capsys.readouterr().err)["outcome"] == "DATABASE_ROLE_MISMATCH"


def test_schema_drift_is_visible_and_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch(monkeypatch, session=_Session(checkpoints=0, uncertain=0, head="old"), head="new")
    assert health.main() == 2
    payload = json.loads(capsys.readouterr().err)
    assert payload["outcome"] == "SCHEMA_DRIFT"
    assert payload["schema_current"] == "old"
    assert payload["schema_expected"] == "new"
    assert payload["schema_drift"] is True


def test_unreadable_schema_counts_as_drift(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch(monkeypatch, session=_Session(checkpoints=0, uncertain=0, head=None, head_error=True))
    assert health.main() == 2
    payload = json.loads(capsys.readouterr().err)
    assert payload["outcome"] == "SCHEMA_DRIFT"
    assert payload["schema_current"] is None


def test_errors_are_logged_as_categories_without_secrets(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = "postgresql://writer:super-secret-token@192.0.2.10:5432/coop"
    _patch(
        monkeypatch,
        session=_Session(checkpoints=0, uncertain=0, head="head"),
        config_error=ValueError(f"configuration_invalid {secret}"),
    )
    assert health.main() == 1
    captured = capsys.readouterr()
    assert "super-secret-token" not in captured.err
    assert secret not in captured.err
    assert json.loads(captured.err) == {"healthy": False, "error": "configuration_invalid"}


def test_error_categories_are_a_fixed_set() -> None:
    assert health.error_category(ValueError("DATABASE_URL=secret")) == "configuration_invalid"
    assert health.error_category(httpx.ConnectError("token=secret")) == "vikunja_unreachable"
    assert health.error_category(OSError("password=secret")) == "runtime_io_error"
    assert health.error_category(RuntimeError("secret")) == "unexpected_error"


def test_role_matches_only_the_pinned_writer() -> None:
    assert health.role_matches(ROLE, DATABASE_URL) is True
    assert health.role_matches("postgres", DATABASE_URL) is False
    assert health.role_matches(None, DATABASE_URL) is False
    assert health.role_matches(ROLE, "not-a-url") is False


def test_repository_heads_are_resolvable() -> None:
    head = health.expected_schema_head()
    assert head is not None
    assert re.fullmatch(r"[0-9a-f]{12,40}", head)
    assert health.schema_drift(head, head) is False
    assert health.schema_drift(None, head) is True
    assert health.schema_drift(head, None) is True
