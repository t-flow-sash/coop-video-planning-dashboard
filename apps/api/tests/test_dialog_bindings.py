from __future__ import annotations

import json
import sqlite3

import pytest

from app.vikunja_agent_bridge.bindings import BindingStore, CaseBinding

pytestmark = pytest.mark.no_db


def test_binding_is_persisted_attested_and_immutable(tmp_path) -> None:
    store = BindingStore(tmp_path / "state.db")
    binding = CaseBinding(28, "package-a:youtube", 12, 27, "dedicated")

    store.register(binding)

    assert store.require(28) == binding
    with pytest.raises(ValueError, match="binding_immutable"):
        store.register(CaseBinding(28, "package-a:youtube", 13, 27, "dedicated"))


def test_binding_attestation_tamper_fails_closed(tmp_path) -> None:
    database = tmp_path / "state.db"
    store = BindingStore(database)
    store.register(CaseBinding(28, "deliverable-a", 12))
    with sqlite3.connect(database) as connection:
        connection.execute("UPDATE case_binding SET video_task_id=99 WHERE coop_task_id=28")

    with pytest.raises(ValueError, match="binding_attestation_invalid"):
        store.require(28)


def test_binding_inventory_requires_exact_schema(tmp_path) -> None:
    path = tmp_path / "bindings.json"
    path.write_text(
        json.dumps(
            [
                {
                    "coop_task_id": 28,
                    "deliverable_key": "deliverable-a",
                    "video_task_id": 12,
                    "package_master_id": None,
                    "delivery_kind": "integration",
                }
            ]
        ),
        encoding="utf-8",
    )

    assert BindingStore(tmp_path / "state.db").import_json(path) == 1
