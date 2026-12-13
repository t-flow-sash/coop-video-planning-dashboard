from __future__ import annotations

import json
import sqlite3

import pytest

from app.vikunja_agent_bridge.bindings import BindingStore, CaseBinding

pytestmark = pytest.mark.no_db


def test_binding_is_persisted_attested_and_immutable(tmp_path) -> None:
    store = BindingStore(tmp_path / "state.db")
    binding = CaseBinding(28, "package-a:youtube", 12, 27, "dedicated")

    store.register(CaseBinding(27, "package-a", None, None, "package_master"))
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
    path.chmod(0o600)

    assert BindingStore(tmp_path / "state.db").import_json(path) == 1


@pytest.mark.parametrize(
    "rows",
    [
        [CaseBinding(11, "child", 50, 99, "dedicated")],
        [CaseBinding(10, "ordinary", 51), CaseBinding(11, "child", 50, 10, "dedicated")],
        [CaseBinding(10, "self", 50, 10, "dedicated")],
    ],
)
def test_package_master_reference_must_resolve_exactly_to_package_master(tmp_path, rows) -> None:
    store = BindingStore(tmp_path / "state.db")
    with pytest.raises(ValueError, match="package_master_binding_invalid"):
        store.replace_inventory(rows)
    with sqlite3.connect(tmp_path / "state.db") as connection:
        assert connection.execute("SELECT COUNT(*) FROM case_binding").fetchone() == (0,)


def test_binding_inventory_accepts_child_before_master_atomically(tmp_path) -> None:
    store = BindingStore(tmp_path / "state.db")
    master = CaseBinding(10, "master", None, None, "package_master")
    child = CaseBinding(11, "child", 50, 10, "dedicated")
    assert store.replace_inventory([child, master]) == 2
    assert store.require(10) == master
    assert store.require(11) == child


def test_binding_inventory_rejects_duplicate_task_id(tmp_path) -> None:
    store = BindingStore(tmp_path / "state.db")
    with pytest.raises(ValueError, match="binding_inventory_duplicate"):
        store.replace_inventory(
            [
                CaseBinding(10, "first", None, None, "package_master"),
                CaseBinding(10, "second", None, None, "package_master"),
            ]
        )


def test_static_inventory_restart_preserves_valid_runtime_additions(tmp_path) -> None:
    store = BindingStore(tmp_path / "state.db")
    static = CaseBinding(10, "static", 50, None, "integration")
    dynamic = CaseBinding(11, "dynamic", 51, None, "dedicated")
    store.replace_inventory([static])
    store.register(dynamic)

    assert store.replace_inventory([static]) == 1
    assert store.require(11) == dynamic


def test_static_inventory_restart_rejects_changed_pinned_row(tmp_path) -> None:
    store = BindingStore(tmp_path / "state.db")
    store.replace_inventory([CaseBinding(10, "static", 50, None, "integration")])
    with pytest.raises(ValueError, match="binding_inventory_immutable"):
        store.replace_inventory([CaseBinding(10, "static", 99, None, "integration")])
