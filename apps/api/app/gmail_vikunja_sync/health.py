"""Read-only health check for the host-local Slice A worker."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import httpx
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.db import engine
from app.gmail_vikunja_sync.models import GmailVikunjaOperation, GmailVikunjaSyncCheckpoint
from app.gmail_vikunja_sync.runtime import VikunjaIntakeClient
from app.gmail_vikunja_sync.worker import _config_from_env

EXPECTED_DATABASE_ROLE = "gmail_vikunja_writer"
ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"


def error_category(error: BaseException) -> str:
    """Map any failure to a fixed category; messages may contain secrets."""
    if isinstance(error, ValueError):
        return "configuration_invalid"
    if isinstance(error, httpx.HTTPError):
        return "vikunja_unreachable"
    if isinstance(error, OSError):
        return "runtime_io_error"
    if type(error).__name__ in {
        "DBAPIError",
        "IntegrityError",
        "OperationalError",
        "ProgrammingError",
    }:
        return "database_error"
    return "unexpected_error"


def expected_role(database_url: str) -> str | None:
    try:
        return make_url(database_url).username
    except Exception:
        return None


def role_matches(current_user: str | None, database_url: str) -> bool:
    role = expected_role(database_url)
    return role == EXPECTED_DATABASE_ROLE and current_user == role


def expected_schema_head() -> str | None:
    try:
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        config = Config(str(ALEMBIC_INI))
        config.set_main_option("script_location", str(ALEMBIC_INI.parent / "alembic"))
        return ScriptDirectory.from_config(config).get_current_head()
    except Exception:
        return None


def schema_drift(applied_head: str | None, expected_head: str | None) -> bool:
    # An unreadable repository head is treated as drift, never as healthy.
    return expected_head is None or applied_head != expected_head


def main() -> int:
    try:
        config = _config_from_env().validate()
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
            current_user = connection.execute(text("SELECT current_user")).scalar()
        if not role_matches(current_user, os.environ.get("DATABASE_URL", "")):
            print(
                json.dumps({"healthy": False, "outcome": "DATABASE_ROLE_MISMATCH"}), file=sys.stderr
            )
            return 2
        # Ledger first. A hung ATTEMPTING/UNCERTAIN operation must exit 4 even
        # when Vikunja is unreachable. attest() raises, and the outer handler
        # maps every exception to exit 1, so a network call must not precede
        # this read.
        with Session(engine) as session:
            checkpoints = session.scalar(
                select(func.count()).select_from(GmailVikunjaSyncCheckpoint)
            )
            uncertain = session.scalar(
                select(func.count())
                .select_from(GmailVikunjaOperation)
                .where(GmailVikunjaOperation.status.in_(("ATTEMPTING", "UNCERTAIN")))
            )
            try:
                applied_head = session.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar()
            except Exception:
                applied_head = None
        if uncertain:
            # Exit 4, not 3: the oneshot unit maps exit 3 to SuccessExitStatus
            # because that code means "another run holds the lock". A hung
            # ATTEMPTING/UNCERTAIN operation must stay a failed unit.
            print(
                json.dumps(
                    {
                        "healthy": False,
                        "checkpoints": checkpoints,
                        "uncertain": uncertain,
                        "outcome": "UNCERTAIN_OPERATIONS",
                    }
                ),
                file=sys.stderr,
            )
            return 4
        with httpx.Client(timeout=30, follow_redirects=False) as transport:
            VikunjaIntakeClient(config, transport).attest()
        head = expected_schema_head()
        drifted = schema_drift(applied_head, head)
        result = {
            "healthy": not drifted,
            "checkpoints": checkpoints,
            "uncertain": uncertain,
            "schema_current": applied_head,
            "schema_expected": head,
            "schema_drift": drifted,
        }
        if drifted:
            print(json.dumps({**result, "outcome": "SCHEMA_DRIFT"}), file=sys.stderr)
            return 2
        print(json.dumps({**result, "outcome": "OK"}))
        return 0
    except Exception as error:
        print(json.dumps({"healthy": False, "error": error_category(error)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
