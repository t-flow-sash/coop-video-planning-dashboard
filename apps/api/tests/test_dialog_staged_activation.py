from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from app.vikunja_agent_bridge.runtime import _ShadowGuard
from app.vikunja_agent_bridge.safety import (
    parse_activation,
    validate_stage_approval,
    validate_timer_enable_receipt,
)
from app.vikunja_agent_bridge.service import dispatch, migrate

pytestmark = pytest.mark.no_db


def _approval(stage: str = "register-activation-generation") -> dict[str, object]:
    text = f"Ich genehmige ausschließlich {stage} für Generation 7."
    return {
        "schema": 1,
        "stage": stage,
        "platform": "discord",
        "message_id": "1312345678901234567",
        "text": text,
        "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
    }


def _registration() -> dict[str, object]:
    approval = _approval()
    return {
        "schema": 3,
        "source_sha": "a" * 40,
        "source_tree": "b" * 40,
        "generation": 7,
        "ceremony_id": "ceremony-staged-0007",
        "state_digest": "c" * 64,
        "binding_digest": "d" * 64,
        "credential_fingerprint": "e" * 64,
        "receipt_bundle_sha256": "f" * 64,
        "baseline_instance_key": "instance",
        "baseline_generation": 1,
        "armed": False,
        "kill_switch": True,
        "max_external_writes_per_generation": 20,
        "max_partner_sends_per_generation": 1,
        "approval": approval,
    }


def test_staged_registration_is_quarantined_and_binds_tree_and_exact_approval() -> None:
    value = _registration()
    assert parse_activation((json.dumps(value) + "\n").encode()) == value


@pytest.mark.parametrize(
    ("field", "replacement"),
    (
        ("source_tree", "wrong"),
        ("armed", True),
        ("kill_switch", False),
    ),
)
def test_staged_registration_fails_closed_on_contract_mismatch(
    field: str, replacement: object
) -> None:
    value = _registration()
    value[field] = replacement
    with pytest.raises(ValueError, match=r"activation_invalid|runtime_not_quarantined"):
        parse_activation(json.dumps(value).encode())


def test_stage_approval_rejects_wrong_stage_or_text_hash(tmp_path: Path) -> None:
    approval = _approval("arm")
    path = tmp_path / "approval.json"
    path.write_text(json.dumps(approval, sort_keys=True, separators=(",", ":")) + "\n")
    path.chmod(0o600)
    assert (
        validate_stage_approval(
            path,
            expected_stage="arm",
            expected_uid=path.stat().st_uid,
            expected_gid=path.stat().st_gid,
        )
        == approval
    )
    approval["text_sha256"] = "0" * 64
    path.write_text(json.dumps(approval, sort_keys=True, separators=(",", ":")) + "\n")
    with pytest.raises(ValueError, match="approval_invalid"):
        validate_stage_approval(
            path,
            expected_stage="arm",
            expected_uid=path.stat().st_uid,
            expected_gid=path.stat().st_gid,
        )


@pytest.mark.parametrize("attack", ("symlink", "mode"))
def test_stage_approval_rejects_symlink_or_mode_drift(tmp_path: Path, attack: str) -> None:
    raw = json.dumps(_approval("arm"), sort_keys=True, separators=(",", ":")) + "\n"
    target = tmp_path / "target.json"
    target.write_text(raw)
    target.chmod(0o600)
    path = target
    if attack == "symlink":
        path = tmp_path / "approval.json"
        path.symlink_to(target)
    else:
        target.chmod(0o644)
    with pytest.raises(ValueError, match="approval_invalid"):
        validate_stage_approval(
            path,
            expected_stage="arm",
            expected_uid=target.stat().st_uid,
            expected_gid=target.stat().st_gid,
        )


def test_activation_smoke_executes_one_zero_write_periodic_path(
    tmp_path: Path, monkeypatch
) -> None:
    database = tmp_path / "bridge.db"
    migrate(database)
    quarantine = tmp_path / "restore-quarantine"
    quarantine.write_text("quarantined\n")
    monkeypatch.setenv("DIALOG_STATE_DB", str(database))
    monkeypatch.setenv("DIALOG_QUARANTINE_PATH", str(quarantine))
    monkeypatch.setenv("DIALOG_ACTIVATION_PATH", str(tmp_path / "activation.json"))
    monkeypatch.setenv("DIALOG_BINDINGS_PATH", str(tmp_path / "bindings.json"))
    monkeypatch.setenv("DIALOG_SOURCE_SHA", "a" * 40)
    monkeypatch.setenv("DIALOG_SOURCE_TREE", "b" * 40)
    monkeypatch.setenv("DIALOG_CEREMONY_ID", "ceremony-smoke-0007")

    calls: list[str] = []

    class Gate:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def assert_registered_quarantined(self) -> dict[str, object]:
            calls.append("gate")
            return {"generation": 7, "source_tree": "b" * 40, "activation_sha256": "c" * 64}

    class Runtime:
        gate = type("MutationAttestor", (), {"mutation_attempts": {}})()

        def shadow(self) -> dict[str, int]:
            calls.append("shadow")
            return {
                key: 0
                for key in (
                    "comments",
                    "inbounds",
                    "bindings",
                    "package_bindings",
                    "mute",
                    "transitions",
                    "send_ready",
                    "approvals",
                    "send_uncertain",
                    "submitted",
                    "writes",
                    "outbox",
                    "provider_mutations",
                    "calendar_writes",
                    "vikunja_writes",
                    "hermes_writes",
                    "gmail_business_writes",
                )
            }

    monkeypatch.setattr("app.vikunja_agent_bridge.safety.RuntimeGate", Gate)
    monkeypatch.setattr("app.vikunja_agent_bridge.cli.build_runtime", lambda _database: Runtime())
    before = database.read_bytes()
    payload = json.loads(dispatch(["activation-smoke"]))
    assert calls == ["gate", "shadow"]
    assert database.read_bytes() == before
    assert payload["command"] == "activation-smoke"
    assert payload["generation"] == 7
    for key in (
        "outbox",
        "send_ready",
        "send_uncertain",
        "writes",
        "provider_mutations",
        "calendar_writes",
        "vikunja_writes",
        "hermes_writes",
        "gmail_business_writes",
    ):
        assert payload[key] == 0


def test_activation_smoke_rejects_any_write_attempt(tmp_path: Path, monkeypatch) -> None:
    database = tmp_path / "bridge.db"
    migrate(database)
    monkeypatch.setenv("DIALOG_STATE_DB", str(database))
    monkeypatch.setenv("DIALOG_QUARANTINE_PATH", str(tmp_path / "restore-quarantine"))
    monkeypatch.setenv("DIALOG_ACTIVATION_PATH", str(tmp_path / "activation.json"))
    monkeypatch.setenv("DIALOG_BINDINGS_PATH", str(tmp_path / "bindings.json"))
    monkeypatch.setenv("DIALOG_SOURCE_SHA", "a" * 40)

    class Gate:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def assert_registered_quarantined(self) -> dict[str, object]:
            return {"generation": 7}

    class Runtime:
        gate = type("MutationAttestor", (), {"mutation_attempts": {}})()

        def shadow(self) -> dict[str, int]:
            return {"outbox": 1}

    monkeypatch.setattr("app.vikunja_agent_bridge.safety.RuntimeGate", Gate)
    monkeypatch.setattr("app.vikunja_agent_bridge.cli.build_runtime", lambda _database: Runtime())
    with pytest.raises(ValueError, match="activation_smoke_write_attempt"):
        dispatch(["activation-smoke"])


def test_activation_smoke_rejects_transport_attempt_even_with_zero_receipt(
    tmp_path: Path, monkeypatch
) -> None:
    database = tmp_path / "bridge.db"
    migrate(database)
    monkeypatch.setenv("DIALOG_STATE_DB", str(database))
    monkeypatch.setenv("DIALOG_QUARANTINE_PATH", str(tmp_path / "restore-quarantine"))
    monkeypatch.setenv("DIALOG_ACTIVATION_PATH", str(tmp_path / "activation.json"))
    monkeypatch.setenv("DIALOG_BINDINGS_PATH", str(tmp_path / "bindings.json"))
    monkeypatch.setenv("DIALOG_SOURCE_SHA", "a" * 40)

    class Gate:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def assert_registered_quarantined(self) -> dict[str, object]:
            return {"generation": 7}

    class Runtime:
        gate = type("MutationAttestor", (), {"mutation_attempts": {"vikunja:comment": 1}})()

        def shadow(self) -> dict[str, int]:
            return {
                key: 0
                for key in (
                    "outbox",
                    "send_ready",
                    "send_uncertain",
                    "writes",
                    "submitted",
                    "approvals",
                    "transitions",
                    "provider_mutations",
                    "calendar_writes",
                    "vikunja_writes",
                    "hermes_writes",
                    "gmail_business_writes",
                )
            }

    monkeypatch.setattr("app.vikunja_agent_bridge.safety.RuntimeGate", Gate)
    monkeypatch.setattr("app.vikunja_agent_bridge.cli.build_runtime", lambda _database: Runtime())
    with pytest.raises(ValueError, match="activation_smoke_transport_mutation_attempt"):
        dispatch(["activation-smoke"])


def test_shadow_guard_is_deny_by_default_and_counts_actual_provider_mutations() -> None:
    calls: list[str] = []

    class Provider:
        def read(self) -> str:
            calls.append("read")
            return "ok"

        def __getattr__(self, name: str):
            def mutation(*_args, **_kwargs) -> None:
                calls.append(name)

            return mutation

    mutations = (
        "create_video_once",
        "ensure_video_bucket",
        "comment",
        "post_comment",
        "relate",
        "update_due",
        "insert_event",
        "update_event",
        "project",
        "submit",
        "resolve_unknown",
        "send_reply",
        "future_provider_mutation",
    )
    guard = _ShadowGuard(Provider(), allowed_reads={"read"})
    assert guard.read() == "ok"
    for name in mutations:
        with pytest.raises(RuntimeError, match=f"shadow_write_attempt:{name}"):
            getattr(guard, name)()
    assert guard.attempted == list(mutations)
    assert calls == ["read"]


def test_timer_receipt_is_a_separate_runtime_authorization() -> None:
    activation = _registration()
    activation_raw = (json.dumps(activation, sort_keys=True, separators=(",", ":")) + "\n").encode()
    activation_sha = hashlib.sha256(activation_raw).hexdigest()
    arm_approval = _approval("arm")
    arm_approval["message_id"] = "1312345678901234568"
    arm_approval["text_sha256"] = hashlib.sha256(str(arm_approval["text"]).encode()).hexdigest()
    arm = {"approval": arm_approval}
    arm_raw = (json.dumps(arm, sort_keys=True, separators=(",", ":")) + "\n").encode()
    timer_approval = _approval("enable-timer")
    timer_approval["message_id"] = "1312345678901234569"
    timer_approval["text_sha256"] = hashlib.sha256(str(timer_approval["text"]).encode()).hexdigest()
    receipt = {
        "schema": 1,
        "stage": "enable-timer",
        "source_sha": activation["source_sha"],
        "source_tree": activation["source_tree"],
        "generation": activation["generation"],
        "ceremony_id": activation["ceremony_id"],
        "activation_sha256": activation_sha,
        "arm_receipt_sha256": hashlib.sha256(arm_raw).hexdigest(),
        "approval": timer_approval,
        "persistent": False,
        "catch_up": False,
    }
    raw = (json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n").encode()
    assert validate_timer_enable_receipt(raw, activation, activation_sha, arm_raw) == receipt
    receipt["catch_up"] = True
    with pytest.raises(ValueError, match="timer_receipt_invalid"):
        validate_timer_enable_receipt(
            (json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n").encode(),
            activation,
            activation_sha,
            arm_raw,
        )
