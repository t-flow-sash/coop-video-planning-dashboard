"""Read-only health check for the host-local Slice A worker."""

from __future__ import annotations

import json
import sys

import httpx
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.db import engine
from app.gmail_vikunja_sync.models import GmailVikunjaOperation, GmailVikunjaSyncCheckpoint
from app.gmail_vikunja_sync.runtime import VikunjaIntakeClient
from app.gmail_vikunja_sync.worker import _config_from_env


def main() -> int:
    try:
        config = _config_from_env().validate()
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        with httpx.Client(timeout=30, follow_redirects=False) as transport:
            VikunjaIntakeClient(config, transport).attest()
        with Session(engine) as session:
            checkpoints = session.scalar(
                select(func.count()).select_from(GmailVikunjaSyncCheckpoint)
            )
            uncertain = session.scalar(
                select(func.count())
                .select_from(GmailVikunjaOperation)
                .where(GmailVikunjaOperation.status.in_(("ATTEMPTING", "UNCERTAIN")))
            )
        print(json.dumps({"healthy": True, "checkpoints": checkpoints, "uncertain": uncertain}))
        return 0
    except Exception:
        print(json.dumps({"healthy": False}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
