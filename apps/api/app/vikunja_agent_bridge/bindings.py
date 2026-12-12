"""Persisted, attestable cooperation/package/deliverable topology."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass(frozen=True)
class CaseBinding:
    coop_task_id: int
    deliverable_key: str
    video_task_id: int | None
    package_master_id: int | None = None
    delivery_kind: str = "integration"

    @property
    def kind(self) -> str:
        return "package" if self.package_master_id is not None else "standalone"

    @property
    def attestation(self) -> str:
        return hashlib.sha256(
            json.dumps(asdict(self), sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()


class BindingStore:
    def __init__(self, database: str | Path) -> None:
        self.database = Path(database)
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS case_binding (
                    coop_task_id INTEGER PRIMARY KEY,
                    deliverable_key TEXT NOT NULL UNIQUE,
                    video_task_id INTEGER,
                    package_master_id INTEGER,
                    delivery_kind TEXT NOT NULL,
                    attestation TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )

    def register(self, binding: CaseBinding) -> None:
        if (
            binding.coop_task_id <= 0
            or not binding.deliverable_key
            or binding.delivery_kind not in {"integration", "dedicated", "package_master"}
        ):
            raise ValueError("binding_invalid")
        if binding.delivery_kind == "package_master":
            if binding.video_task_id is not None or binding.package_master_id is not None:
                raise ValueError("binding_invalid")
        elif binding.video_task_id is None or binding.video_task_id <= 0:
            raise ValueError("binding_invalid")
        if binding.package_master_id is not None and binding.package_master_id <= 0:
            raise ValueError("binding_invalid")
        values = (
            binding.coop_task_id,
            binding.deliverable_key,
            binding.video_task_id,
            binding.package_master_id,
            binding.delivery_kind,
            binding.attestation,
        )
        with sqlite3.connect(self.database, isolation_level="IMMEDIATE") as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT coop_task_id, deliverable_key, video_task_id, package_master_id, "
                "delivery_kind, attestation "
                "FROM case_binding WHERE coop_task_id = ?",
                (binding.coop_task_id,),
            ).fetchone()
            if existing is not None and existing != values:
                raise ValueError("binding_immutable")
            connection.execute(
                "INSERT OR IGNORE INTO case_binding VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)",
                values,
            )

    def require(self, coop_task_id: int) -> CaseBinding:
        with sqlite3.connect(self.database) as connection:
            row = connection.execute(
                "SELECT deliverable_key, video_task_id, package_master_id, "
                "delivery_kind, attestation "
                "FROM case_binding WHERE coop_task_id = ?",
                (coop_task_id,),
            ).fetchone()
        if row is None:
            raise ValueError("binding_missing")
        binding = CaseBinding(
            coop_task_id,
            str(row[0]),
            None if row[1] is None else int(row[1]),
            None if row[2] is None else int(row[2]),
            str(row[3]),
        )
        if binding.attestation != row[4]:
            raise ValueError("binding_attestation_invalid")
        return binding

    def for_master(self, master_id: int) -> tuple[CaseBinding, ...]:
        with sqlite3.connect(self.database) as connection:
            identifiers = [
                int(row[0])
                for row in connection.execute(
                    "SELECT coop_task_id FROM case_binding WHERE package_master_id=? "
                    "ORDER BY coop_task_id",
                    (master_id,),
                )
            ]
        return tuple(self.require(identifier) for identifier in identifiers)

    def import_json(self, path: str | Path) -> int:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(payload, list):
            raise ValueError("binding_inventory_invalid")
        count = 0
        for item in payload:
            if not isinstance(item, dict):
                raise ValueError("binding_inventory_invalid")
            expected = {
                "coop_task_id",
                "deliverable_key",
                "video_task_id",
                "package_master_id",
                "delivery_kind",
            }
            if set(item) != expected:
                raise ValueError("binding_inventory_invalid")
            self.register(CaseBinding(**item))
            count += 1
        return count
