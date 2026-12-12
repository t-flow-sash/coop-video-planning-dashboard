"""Runtime-enforced activation, kill-switch and durable provider budgets."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
from pathlib import Path
from typing import Any

ACTIVATION_KEYS = {
    "schema",
    "source_sha",
    "generation",
    "ceremony_id",
    "state_digest",
    "binding_digest",
    "credential_fingerprint",
    "receipt_bundle_sha256",
    "baseline_instance_key",
    "baseline_generation",
    "armed",
    "kill_switch",
    "max_external_writes_per_generation",
    "max_partner_sends_per_generation",
}
HEX64 = re.compile(r"^[0-9a-f]{64}$")
SHA40 = re.compile(r"^[0-9a-f]{40}$")
CEREMONY = re.compile(r"^[A-Za-z0-9_.:-]{16,120}$")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _secure_bytes(path: Path, *, expected_uid: int = 0) -> bytes:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    except OSError as error:
        raise ValueError("activation_invalid") from error
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != expected_uid
            or stat.S_IMODE(metadata.st_mode) != 0o600
        ):
            raise ValueError("activation_invalid")
        with os.fdopen(os.dup(descriptor), "rb") as source:
            return source.read()
    finally:
        os.close(descriptor)


def binding_digest(path: Path) -> str:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError("binding_inventory_invalid") from error
    if not isinstance(payload, list):
        raise ValueError("binding_inventory_invalid")
    return _sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())


def credential_fingerprint(environment: dict[str, str] | None = None) -> str:
    values = environment or os.environ
    account = values.get("GMAIL_ACCOUNT_SHA256", "")
    token = values.get("VIKUNJA_TOKEN", "")
    hermes = values.get("HERMES_API_KEY", "")
    calendar = values.get("GOOGLE_CALENDAR_ID", "")
    if not HEX64.fullmatch(account) or not token or not hermes or not calendar:
        raise ValueError("credential_fingerprint_invalid")
    return _sha256(
        json.dumps(
            {
                "gmail": account,
                "vikunja": _sha256(token.encode()),
                "hermes": _sha256(hermes.encode()),
                "calendar": calendar,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    )


def control_state_digest(database: Path) -> str:
    """Digest immutable release control state, excluding run-time ledgers."""
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as connection:
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        bindings = connection.execute(
            "SELECT coop_task_id,deliverable_key,video_task_id,package_master_id,"
            "delivery_kind,attestation FROM case_binding ORDER BY coop_task_id"
        ).fetchall()
        baselines = connection.execute(
            "SELECT instance_key,generation,state,cutoff,inventory_digest,"
            "binding_inventory_digest,source_sha,denominator,task_denominator,"
            "raw_input_denominator,watermarks_json,runs_at_seal,drafts_at_seal,"
            "approvals_at_seal,outbox_at_seal FROM baseline_generation "
            "ORDER BY instance_key,generation"
        ).fetchall()
    return _sha256(
        json.dumps((version, bindings, baselines), default=str, separators=(",", ":")).encode()
    )


def parse_activation(raw: bytes) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as error:
        raise ValueError("activation_invalid") from error
    if not isinstance(value, dict) or set(value) != ACTIVATION_KEYS:
        raise ValueError("activation_invalid")
    integer_fields = (
        "generation",
        "baseline_generation",
        "max_external_writes_per_generation",
        "max_partner_sends_per_generation",
    )
    if any(
        isinstance(value[key], bool) or not isinstance(value[key], int) for key in integer_fields
    ):
        raise ValueError("activation_invalid")
    if (
        value["schema"] != 2
        or not SHA40.fullmatch(str(value["source_sha"]))
        or int(value["generation"]) < 1
        or int(value["baseline_generation"]) < 1
        or not CEREMONY.fullmatch(str(value["ceremony_id"]))
        or not all(
            HEX64.fullmatch(str(value[key]))
            for key in (
                "state_digest",
                "binding_digest",
                "credential_fingerprint",
                "receipt_bundle_sha256",
            )
        )
        or not isinstance(value["baseline_instance_key"], str)
        or not value["baseline_instance_key"]
        or value["armed"] is not True
        or value["kill_switch"] is not False
        or not 1 <= int(value["max_external_writes_per_generation"]) <= 20
        or not 1 <= int(value["max_partner_sends_per_generation"]) <= 3
    ):
        if value.get("kill_switch") is True:
            raise ValueError("kill_switch_active")
        raise ValueError("runtime_not_armed")
    return value


def register_activation(
    database: Path,
    activation_path: Path,
    bindings_path: Path,
    *,
    expected_source_sha: str,
    environment: dict[str, str] | None = None,
    activation_owner_uid: int = 0,
) -> None:
    raw = _secure_bytes(activation_path, expected_uid=activation_owner_uid)
    activation = parse_activation(raw)
    if activation["source_sha"] != expected_source_sha:
        raise ValueError("release_identity_mismatch")
    observed_state = control_state_digest(database)
    observed_bindings = binding_digest(bindings_path)
    observed_credentials = credential_fingerprint(environment)
    if (
        activation["state_digest"] != observed_state
        or activation["binding_digest"] != observed_bindings
        or activation["credential_fingerprint"] != observed_credentials
    ):
        raise ValueError("activation_binding_drift")
    generation = int(activation["generation"])
    with sqlite3.connect(database, isolation_level="IMMEDIATE") as connection:
        connection.execute("BEGIN IMMEDIATE")
        previous = connection.execute(
            "SELECT MAX(generation) FROM activation_generation"
        ).fetchone()
        previous_generation = 0 if previous is None or previous[0] is None else int(previous[0])
        if generation <= previous_generation:
            raise ValueError("activation_generation_not_monotone")
        baseline = connection.execute(
            "SELECT state FROM baseline_generation WHERE instance_key=? AND generation=?",
            (activation["baseline_instance_key"], activation["baseline_generation"]),
        ).fetchone()
        if baseline != ("SEALED",):
            raise ValueError("baseline_not_sealed")
        activation_sha = _sha256(raw)
        connection.execute(
            "INSERT INTO activation_generation(generation,ceremony_id,source_sha,"
            "activation_sha256,receipt_bundle_sha256,state_digest,binding_digest,"
            "credential_fingerprint,baseline_instance_key,baseline_generation,"
            "max_external_writes,max_partner_sends) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                generation,
                activation["ceremony_id"],
                activation["source_sha"],
                activation_sha,
                activation["receipt_bundle_sha256"],
                activation["state_digest"],
                activation["binding_digest"],
                activation["credential_fingerprint"],
                activation["baseline_instance_key"],
                activation["baseline_generation"],
                activation["max_external_writes_per_generation"],
                activation["max_partner_sends_per_generation"],
            ),
        )
        execution_id = f"{activation['ceremony_id']}:{generation}"
        connection.execute(
            "INSERT INTO runtime_execution(execution_id,generation,state) VALUES (?,?,'OPEN')",
            (execution_id, generation),
        )


class RuntimeGate:
    def __init__(
        self,
        database: str | Path,
        activation_path: str | Path,
        quarantine_path: str | Path,
        source_sha: str,
        *,
        bindings_path: str | Path | None = None,
        environment: dict[str, str] | None = None,
        activation_owner_uid: int = 0,
    ) -> None:
        self.database = Path(database)
        self.activation_path = Path(activation_path)
        self.quarantine_path = Path(quarantine_path)
        self.source_sha = source_sha
        self.bindings_path = Path(bindings_path) if bindings_path is not None else None
        self.environment = environment
        self.activation_owner_uid = activation_owner_uid

    def _activation(self) -> tuple[dict[str, Any], str]:
        if os.path.lexists(self.quarantine_path):
            raise ValueError("restore_quarantine_active")
        raw = _secure_bytes(self.activation_path, expected_uid=self.activation_owner_uid)
        value = parse_activation(raw)
        activation_sha = _sha256(raw)
        if value["source_sha"] != self.source_sha:
            raise ValueError("release_identity_mismatch")
        if self.bindings_path is not None and value["binding_digest"] != binding_digest(
            self.bindings_path
        ):
            raise ValueError("activation_binding_drift")
        if self.environment is not None and value[
            "credential_fingerprint"
        ] != credential_fingerprint(self.environment):
            raise ValueError("activation_binding_drift")
        if value["state_digest"] != control_state_digest(self.database):
            raise ValueError("activation_state_drift")
        with sqlite3.connect(f"file:{self.database}?mode=ro", uri=True) as connection:
            row = connection.execute(
                "SELECT ceremony_id,source_sha,activation_sha256,receipt_bundle_sha256,"
                "state_digest,binding_digest,credential_fingerprint,baseline_instance_key,"
                "baseline_generation,max_external_writes,max_partner_sends "
                "FROM activation_generation WHERE generation=?",
                (value["generation"],),
            ).fetchone()
            expected = (
                value["ceremony_id"],
                value["source_sha"],
                activation_sha,
                value["receipt_bundle_sha256"],
                value["state_digest"],
                value["binding_digest"],
                value["credential_fingerprint"],
                value["baseline_instance_key"],
                value["baseline_generation"],
                value["max_external_writes_per_generation"],
                value["max_partner_sends_per_generation"],
            )
            if row != expected:
                raise ValueError("activation_generation_unbound")
            execution = connection.execute(
                "SELECT COUNT(*) FROM runtime_execution WHERE generation=? AND state='OPEN'",
                (value["generation"],),
            ).fetchone()
            if execution != (1,):
                raise ValueError("runtime_execution_invalid")
        return value, activation_sha

    def assert_writable(self, action: str) -> None:
        activation, activation_sha = self._activation()
        generation = int(activation["generation"])
        send = action == "gmail_send"
        with sqlite3.connect(self.database, isolation_level="IMMEDIATE") as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT external_writes,partner_sends,activation_sha256 "
                "FROM runtime_write_budget WHERE generation=?",
                (generation,),
            ).fetchone()
            if row is None:
                connection.execute(
                    "INSERT INTO runtime_write_budget(generation,activation_sha256) VALUES (?,?)",
                    (generation, activation_sha),
                )
                writes, sends, bound_sha = 0, 0, activation_sha
            else:
                writes, sends, bound_sha = int(row[0]), int(row[1]), str(row[2])
            if bound_sha != activation_sha:
                raise ValueError("activation_budget_binding_drift")
            if writes >= int(activation["max_external_writes_per_generation"]):
                raise ValueError("external_write_rate_exceeded")
            if send and sends >= int(activation["max_partner_sends_per_generation"]):
                raise ValueError("partner_send_rate_exceeded")
            connection.execute(
                "UPDATE runtime_write_budget SET external_writes=external_writes+1,"
                "partner_sends=partner_sends+? WHERE generation=? AND activation_sha256=?",
                (int(send), generation, activation_sha),
            )
        current_raw = _secure_bytes(self.activation_path, expected_uid=self.activation_owner_uid)
        if _sha256(current_raw) != activation_sha:
            raise ValueError("activation_changed_during_budget_reservation")

    def claim_send(self, action_key: str) -> bool:
        """Atomically CAS the send ledger and reserve this generation's send call."""
        activation, activation_sha = self._activation()
        generation = int(activation["generation"])
        with sqlite3.connect(self.database, isolation_level="IMMEDIATE") as connection:
            connection.execute("BEGIN IMMEDIATE")
            claimed = connection.execute(
                "UPDATE send_intent_v2 SET status='SEND_UNCERTAIN',updated_at=CURRENT_TIMESTAMP "
                "WHERE action_key=? AND status='RECORDED'",
                (action_key,),
            ).rowcount
            if claimed != 1:
                return False
            row = connection.execute(
                "SELECT external_writes,partner_sends,activation_sha256 "
                "FROM runtime_write_budget WHERE generation=?",
                (generation,),
            ).fetchone()
            if row is None:
                writes, sends, bound_sha = 0, 0, activation_sha
                connection.execute(
                    "INSERT INTO runtime_write_budget(generation,activation_sha256) VALUES (?,?)",
                    (generation, activation_sha),
                )
            else:
                writes, sends, bound_sha = int(row[0]), int(row[1]), str(row[2])
            if bound_sha != activation_sha:
                raise ValueError("activation_budget_binding_drift")
            if writes >= int(activation["max_external_writes_per_generation"]):
                raise ValueError("external_write_rate_exceeded")
            if sends >= int(activation["max_partner_sends_per_generation"]):
                raise ValueError("partner_send_rate_exceeded")
            connection.execute(
                "UPDATE runtime_write_budget SET external_writes=external_writes+1,"
                "partner_sends=partner_sends+1 WHERE generation=? AND activation_sha256=?",
                (generation, activation_sha),
            )
        if (
            _sha256(_secure_bytes(self.activation_path, expected_uid=self.activation_owner_uid))
            != activation_sha
        ):
            raise ValueError("activation_changed_during_send_claim")
        return True

    def assert_armed(self) -> None:
        self._activation()

    def status(self) -> dict[str, Any]:
        activation, _activation_sha = self._activation()
        return dict(activation)
