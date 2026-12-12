"""Runtime-enforced arm, quarantine, kill-switch and blast-radius gates."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path


class RuntimeGate:
    def __init__(
        self,
        database: str | Path,
        activation_path: str | Path,
        quarantine_path: str | Path,
        source_sha: str,
    ) -> None:
        self.database = Path(database)
        self.activation_path = Path(activation_path)
        self.quarantine_path = Path(quarantine_path)
        self.source_sha = source_sha
        self.run_id = os.environ.get("DIALOG_RUN_ID", "manual")
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS runtime_write_budget (
                    run_id TEXT NOT NULL, generation INTEGER NOT NULL,
                    external_writes INTEGER NOT NULL DEFAULT 0,
                    partner_sends INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(run_id, generation)
                )
                """
            )

    def _activation(self) -> dict[str, object]:
        if self.quarantine_path.exists():
            raise ValueError("restore_quarantine_active")
        try:
            raw = self.activation_path.read_text(encoding="utf-8")
            value = json.loads(raw)
        except (OSError, json.JSONDecodeError) as error:
            raise ValueError("activation_invalid") from error
        if not isinstance(value, dict) or set(value) != {
            "schema",
            "source_sha",
            "generation",
            "armed",
            "kill_switch",
            "max_external_writes_per_run",
            "max_partner_sends_per_run",
        }:
            raise ValueError("activation_invalid")
        if (
            value["schema"] != 1
            or value["source_sha"] != self.source_sha
            or not isinstance(value["generation"], int)
            or int(value["generation"]) < 1
            or value["armed"] is not True
            or value["kill_switch"] is not False
            or not isinstance(value["max_external_writes_per_run"], int)
            or not isinstance(value["max_partner_sends_per_run"], int)
            or not 1 <= int(value["max_external_writes_per_run"]) <= 20
            or not 1 <= int(value["max_partner_sends_per_run"]) <= 3
        ):
            if value.get("kill_switch") is True:
                raise ValueError("kill_switch_active")
            raise ValueError("runtime_not_armed")
        return value

    def assert_writable(self, action: str) -> None:
        activation = self._activation()  # live re-read before every write
        raw_generation = activation["generation"]
        raw_max_writes = activation["max_external_writes_per_run"]
        raw_max_sends = activation["max_partner_sends_per_run"]
        if (
            not isinstance(raw_generation, int)
            or not isinstance(raw_max_writes, int)
            or not isinstance(raw_max_sends, int)
        ):
            raise ValueError("activation_invalid")
        generation = raw_generation
        send = action == "gmail_send"
        with sqlite3.connect(self.database, isolation_level="IMMEDIATE") as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT OR IGNORE INTO runtime_write_budget(run_id,generation) VALUES (?,?)",
                (self.run_id, generation),
            )
            row = connection.execute(
                "SELECT external_writes,partner_sends FROM runtime_write_budget "
                "WHERE run_id=? AND generation=?",
                (self.run_id, generation),
            ).fetchone()
            assert row is not None
            if int(row[0]) >= raw_max_writes:
                raise ValueError("external_write_rate_exceeded")
            if send and int(row[1]) >= raw_max_sends:
                raise ValueError("partner_send_rate_exceeded")
            connection.execute(
                "UPDATE runtime_write_budget SET external_writes=external_writes+1,"
                "partner_sends=partner_sends+? WHERE run_id=? AND generation=?",
                (int(send), self.run_id, generation),
            )

    def assert_armed(self) -> None:
        self._activation()
