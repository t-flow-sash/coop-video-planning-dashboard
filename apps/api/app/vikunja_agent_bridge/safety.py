"""Runtime-enforced activation, kill-switch and durable provider budgets."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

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
STAGED_ACTIVATION_KEYS = ACTIVATION_KEYS | {"source_tree", "approval"}
APPROVAL_KEYS = {"schema", "stage", "platform", "message_id", "text", "text_sha256"}
HEX64 = re.compile(r"^[0-9a-f]{64}$")
SHA40 = re.compile(r"^[0-9a-f]{40}$")
CEREMONY = re.compile(r"^[A-Za-z0-9_.:-]{16,120}$")
RECEIPT_NAMES = (
    "migration-receipt.json",
    "baseline-receipt.json",
    "shadow-a.json",
    "shadow-b.json",
    "review-b-pass.json",
    "health-receipt.json",
)
_SECURE_READ_RACE_HOOK: Callable[[Path, str], None] | None = None
SHADOW_RECEIPT_KEYS = {
    "schema",
    "outcome",
    "command",
    "ceremony_id",
    "source_sha",
    "baseline_instance_key",
    "baseline_generation",
    "mapping_digest",
    "watermark_digest",
    "state_digest",
    "credential_fingerprint",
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
}
SHADOW_ZERO_FIELDS = (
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


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def shadow_receipt_bytes(value: dict[str, object]) -> bytes:
    """Return the one permitted byte representation for a shadow receipt."""
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()


def validate_shadow_receipt(raw: bytes) -> dict[str, object]:
    try:
        value = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("shadow_receipt_invalid") from error
    if not isinstance(value, dict) or set(value) != SHADOW_RECEIPT_KEYS:
        raise ValueError("shadow_receipt_invalid")
    if raw != shadow_receipt_bytes(value):
        raise ValueError("shadow_receipt_noncanonical")
    if (
        value["schema"] != 1
        or value["outcome"] != "shadow"
        or value["command"] != "shadow"
        or not CEREMONY.fullmatch(str(value["ceremony_id"]))
        or not SHA40.fullmatch(str(value["source_sha"]))
        or not isinstance(value["baseline_instance_key"], str)
        or not value["baseline_instance_key"]
        or isinstance(value["baseline_generation"], bool)
        or not isinstance(value["baseline_generation"], int)
        or value["baseline_generation"] < 1
        or not all(
            HEX64.fullmatch(str(value[key]))
            for key in (
                "mapping_digest",
                "watermark_digest",
                "state_digest",
                "credential_fingerprint",
            )
        )
        or any(
            isinstance(value[key], bool) or not isinstance(value[key], int) or value[key] < 0
            for key in SHADOW_ZERO_FIELDS
        )
    ):
        raise ValueError("shadow_receipt_invalid")
    if any(value[key] != 0 for key in SHADOW_ZERO_FIELDS):
        raise ValueError("shadow_receipt_not_quiescent")
    return value


def validate_shadow_pair(first: bytes, second: bytes) -> tuple[dict[str, object], str]:
    try:
        first_value = validate_shadow_receipt(first)
        second_value = validate_shadow_receipt(second)
    except ValueError as error:
        raise ValueError("shadow_receipts_differ") from error
    if first != second or _sha256(first) != _sha256(second) or first_value != second_value:
        raise ValueError("shadow_receipts_differ")
    return first_value, _sha256(first)


def _shadow_context(database: Path, activation: dict[str, Any]) -> dict[str, object]:
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as connection:
        rows = connection.execute(
            "SELECT state,source_sha,watermarks_json FROM baseline_generation "
            "WHERE instance_key=? AND generation=?",
            (activation["baseline_instance_key"], activation["baseline_generation"]),
        ).fetchall()
    if len(rows) != 1 or rows[0][0] != "SEALED" or rows[0][1] != activation["source_sha"]:
        raise ValueError("baseline_not_sealed")
    try:
        watermarks = json.loads(str(rows[0][2]))
    except json.JSONDecodeError as error:
        raise ValueError("baseline_watermarks_invalid") from error
    return {
        "ceremony_id": activation["ceremony_id"],
        "source_sha": activation["source_sha"],
        "baseline_instance_key": activation["baseline_instance_key"],
        "baseline_generation": activation["baseline_generation"],
        "mapping_digest": activation["binding_digest"],
        "watermark_digest": _sha256(
            json.dumps(watermarks, sort_keys=True, separators=(",", ":")).encode()
        ),
        "state_digest": activation["state_digest"],
        "credential_fingerprint": activation["credential_fingerprint"],
    }


def _secure_bytes(
    path: Path,
    *,
    expected_uid: int = 0,
    expected_gid: int = 0,
    expected_mode: int = 0o600,
    maximum: int = 1_048_576,
) -> bytes:
    directory_fd = -1
    descriptor = -1
    try:
        directory_fd = os.open(
            path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
        )
        descriptor = os.open(
            path.name,
            os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW,
            dir_fd=directory_fd,
        )
    except OSError as error:
        if directory_fd >= 0:
            os.close(directory_fd)
        raise ValueError("activation_invalid") from error
    try:
        before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != expected_uid
            or before.st_gid != expected_gid
            or before.st_nlink != 1
            or stat.S_IMODE(before.st_mode) != expected_mode
            or not 1 <= before.st_size <= maximum
        ):
            raise ValueError("activation_invalid")
        payload = b""
        while chunk := os.read(descriptor, 65536):
            payload += chunk
        if _SECURE_READ_RACE_HOOK is not None:
            _SECURE_READ_RACE_HOOK(path, "after-read")
        after = os.fstat(descriptor)
        try:
            current = os.stat(path.name, dir_fd=directory_fd, follow_symlinks=False)
        except OSError as error:
            raise ValueError("activation_changed_during_read") from error

        def identity(value: os.stat_result) -> tuple[int, int, int, int, int, int]:
            return (
                value.st_dev,
                value.st_ino,
                value.st_mode,
                value.st_uid,
                value.st_gid,
                value.st_nlink,
            )

        if (
            identity(before) != identity(after)
            or identity(after) != identity(current)
            or (
                before.st_size,
                before.st_mtime_ns,
            )
            != (after.st_size, after.st_mtime_ns)
        ):
            raise ValueError("activation_changed_during_read")
        return payload
    finally:
        os.close(descriptor)
        os.close(directory_fd)


def validate_stage_approval(
    path: Path,
    *,
    expected_stage: str,
    expected_uid: int = 0,
    expected_gid: int = 0,
    expected_mode: int = 0o600,
) -> dict[str, object]:
    """Load one immutable, canonical, stage-specific user approval."""
    try:
        raw = _secure_bytes(
            path,
            expected_uid=expected_uid,
            expected_gid=expected_gid,
            expected_mode=expected_mode,
        )
        value = json.loads(raw)
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("approval_invalid") from error
    canonical = (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()
    if not isinstance(value, dict) or set(value) != APPROVAL_KEYS or raw != canonical:
        raise ValueError("approval_invalid")
    text = value.get("text")
    if (
        value.get("schema") != 1
        or value.get("stage") != expected_stage
        or value.get("platform") != "discord"
        or not re.fullmatch(r"[1-9][0-9]{5,119}", str(value.get("message_id", "")))
        or not isinstance(text, str)
        or not 1 <= len(text.encode()) <= 1000
        or not HEX64.fullmatch(str(value.get("text_sha256", "")))
        or _sha256(text.encode()) != value["text_sha256"]
    ):
        raise ValueError("approval_invalid")
    return value


def validate_timer_enable_receipt(
    raw: bytes,
    activation: dict[str, Any],
    activation_sha: str,
    arm_raw: bytes,
) -> dict[str, Any]:
    """Validate the separate, immutable timer authorization."""
    try:
        value = json.loads(raw)
        arm = json.loads(arm_raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("timer_receipt_invalid") from error
    keys = {
        "schema",
        "stage",
        "source_sha",
        "source_tree",
        "generation",
        "ceremony_id",
        "activation_sha256",
        "arm_receipt_sha256",
        "approval",
        "persistent",
        "catch_up",
    }
    approval = value.get("approval") if isinstance(value, dict) else None
    arm_approval = arm.get("approval") if isinstance(arm, dict) else None
    canonical = (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()
    if (
        not isinstance(value, dict)
        or set(value) != keys
        or raw != canonical
        or value.get("schema") != 1
        or value.get("stage") != "enable-timer"
        or value.get("source_sha") != activation["source_sha"]
        or value.get("source_tree") != activation["source_tree"]
        or value.get("generation") != activation["generation"]
        or value.get("ceremony_id") != activation["ceremony_id"]
        or value.get("activation_sha256") != activation_sha
        or value.get("arm_receipt_sha256") != _sha256(arm_raw)
        or value.get("persistent") is not False
        or value.get("catch_up") is not False
        or not isinstance(approval, dict)
        or set(approval) != APPROVAL_KEYS
        or approval.get("schema") != 1
        or approval.get("stage") != "enable-timer"
        or approval.get("platform") != "discord"
        or not re.fullmatch(r"[1-9][0-9]{5,119}", str(approval.get("message_id", "")))
        or not isinstance(approval.get("text"), str)
        or _sha256(str(approval.get("text", "")).encode()) != approval.get("text_sha256")
        or not isinstance(arm_approval, dict)
        or int(str(approval["message_id"])) <= int(str(arm_approval.get("message_id", "0")))
    ):
        raise ValueError("timer_receipt_invalid")
    return value


def receipt_bundle_digest(
    directory: Path,
    *,
    expected_uid: int = 0,
    expected_gid: int = 0,
    expected_mode: int = 0o600,
    shadow_context: dict[str, object] | None = None,
) -> str:
    try:
        directory_fd = os.open(
            directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
        )
    except OSError as error:
        raise ValueError("receipt_bundle_invalid") from error
    try:
        metadata = os.fstat(directory_fd)
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != expected_uid
            or metadata.st_gid != expected_gid
            or stat.S_IMODE(metadata.st_mode) not in {0o700, 0o750}
        ):
            raise ValueError("receipt_bundle_invalid")
        hashes: dict[str, str] = {}
        payloads: dict[str, bytes] = {}
        for name in RECEIPT_NAMES:
            try:
                descriptor = os.open(
                    name, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW, dir_fd=directory_fd
                )
            except OSError as error:
                raise ValueError("receipt_bundle_invalid") from error
            try:
                item = os.fstat(descriptor)
                if (
                    not stat.S_ISREG(item.st_mode)
                    or item.st_uid != expected_uid
                    or item.st_gid != expected_gid
                    or item.st_nlink != 1
                    or stat.S_IMODE(item.st_mode) != expected_mode
                    or not 1 <= item.st_size <= 1_048_576
                ):
                    raise ValueError("receipt_bundle_invalid")
                payload = b""
                while chunk := os.read(descriptor, 65536):
                    payload += chunk
                if _SECURE_READ_RACE_HOOK is not None:
                    _SECURE_READ_RACE_HOOK(directory / name, "after-read")
                after = os.fstat(descriptor)
                try:
                    current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                except OSError as error:
                    raise ValueError("receipt_bundle_changed") from error

                def identity(value: os.stat_result) -> tuple[int, int, int, int, int, int]:
                    return (
                        value.st_dev,
                        value.st_ino,
                        value.st_mode,
                        value.st_uid,
                        value.st_gid,
                        value.st_nlink,
                    )

                if (
                    identity(item) != identity(after)
                    or identity(after) != identity(current)
                    or (item.st_size, item.st_mtime_ns) != (after.st_size, after.st_mtime_ns)
                ):
                    raise ValueError("receipt_bundle_changed")
                hashes[name] = _sha256(payload)
                payloads[name] = payload
            finally:
                os.close(descriptor)
        try:
            shadow, _shadow_digest = validate_shadow_pair(
                payloads["shadow-a.json"], payloads["shadow-b.json"]
            )
            if shadow_context is not None and any(
                shadow.get(key) != expected for key, expected in shadow_context.items()
            ):
                raise ValueError("shadow_activation_context_drift")
        except ValueError as error:
            raise ValueError("receipt_bundle_invalid") from error
        return _sha256(json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode())
    finally:
        os.close(directory_fd)


def load_binding_inventory(
    path: Path,
    *,
    expected_uid: int | None = None,
    expected_gid: int | None = None,
    expected_mode: int | None = None,
) -> list[Any]:
    """Read the immutable binding evidence through its current directory entry."""
    uid = os.geteuid() if expected_uid is None else expected_uid
    gid = os.getegid() if expected_gid is None else expected_gid
    if expected_mode is None:
        try:
            mode = int(os.environ.get("DIALOG_EVIDENCE_MODE", "600"), 8)
        except ValueError as error:
            raise ValueError("binding_inventory_invalid") from error
    else:
        mode = expected_mode
    try:
        payload = json.loads(
            _secure_bytes(
                path,
                expected_uid=uid,
                expected_gid=gid,
                expected_mode=mode,
            )
        )
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("binding_inventory_invalid") from error
    if not isinstance(payload, list):
        raise ValueError("binding_inventory_invalid")
    return payload


def binding_digest(path: Path) -> str:
    payload = load_binding_inventory(path)
    return _sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())


def _positive_id(values: dict[str, str], key: str) -> int:
    raw = values.get(key, "")
    if not re.fullmatch(r"[1-9][0-9]*", raw):
        raise ValueError("credential_fingerprint_invalid")
    return int(raw)


def _runtime_url(values: dict[str, str], key: str) -> str:
    raw = values.get(key, "")
    parsed = urlsplit(raw)
    if (
        not raw
        or raw.strip() != raw
        or parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("credential_fingerprint_invalid")
    return raw.rstrip("/")


def _gmail_credential_identity(values: dict[str, str]) -> str:
    raw_path = values.get("GMAIL_AUTHORIZED_USER_PATH", "")
    mode_raw = values.get("DIALOG_CREDENTIAL_MODE", values.get("DIALOG_EVIDENCE_MODE", "600"))
    try:
        expected_mode = int(mode_raw, 8)
    except ValueError as error:
        raise ValueError("credential_fingerprint_invalid") from error
    if expected_mode not in {0o400, 0o600} or not raw_path:
        raise ValueError("credential_fingerprint_invalid")
    try:
        payload = _secure_bytes(
            Path(raw_path),
            expected_uid=os.geteuid(),
            expected_gid=os.getegid(),
            expected_mode=expected_mode,
            maximum=131_072,
        )
    except ValueError as error:
        raise ValueError("credential_fingerprint_invalid") from error
    try:
        loaded = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("credential_fingerprint_invalid") from error
    fields = ("client_id", "client_secret", "refresh_token")
    if not isinstance(loaded, dict) or any(
        not isinstance(loaded.get(key), str) or not loaded[key] for key in fields
    ):
        raise ValueError("credential_fingerprint_invalid")
    # Bind the complete semantic authorized-user document, not its pathname or
    # only the three secret-bearing fields.  This also covers authorization
    # routing such as token_uri/universe_domain while canonical JSON keeps
    # whitespace and object-key order irrelevant.  Only the digest escapes.
    try:
        canonical = json.dumps(
            loaded, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    except (TypeError, ValueError) as error:
        raise ValueError("credential_fingerprint_invalid") from error
    return _sha256(canonical)


def credential_fingerprint(environment: dict[str, str] | None = None) -> str:
    values = dict(os.environ if environment is None else environment)
    required_strings = (
        "VIKUNJA_TOKEN",
        "HERMES_API_KEY",
        "GOOGLE_CALENDAR_ID",
        "GMAIL_SOURCE_ID",
    )
    if any(not values.get(key) or values[key].strip() != values[key] for key in required_strings):
        raise ValueError("credential_fingerprint_invalid")
    account = values.get("GMAIL_ACCOUNT_SHA256", "")
    source_id = values["GMAIL_SOURCE_ID"]
    if not HEX64.fullmatch(account) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,120}", source_id):
        raise ValueError("credential_fingerprint_invalid")
    canonical = {
        "schema": 2,
        "actors": {
            "human_user_id": _positive_id(values, "DIALOG_HUMAN_USER_ID"),
            "bot_user_id": _positive_id(values, "DIALOG_BOT_USER_ID"),
        },
        "gmail": {
            "account_sha256": account,
            "authorized_user_credential_sha256": _gmail_credential_identity(values),
            "source_id": source_id,
        },
        "google": {"calendar_id": values["GOOGLE_CALENDAR_ID"]},
        "hermes": {
            "api_key_sha256": _sha256(values["HERMES_API_KEY"].encode()),
            "runs_url": _runtime_url(values, "HERMES_RUNS_URL"),
        },
        "vikunja": {
            "token_sha256": _sha256(values["VIKUNJA_TOKEN"].encode()),
            "url": _runtime_url(values, "VIKUNJA_URL"),
            "project_id": _positive_id(values, "VIKUNJA_PROJECT_ID"),
            "view_id": _positive_id(values, "VIKUNJA_VIEW_ID"),
            "video_project_id": _positive_id(values, "VIKUNJA_VIDEO_PROJECT_ID"),
            "video_view_id": _positive_id(values, "VIKUNJA_VIDEO_VIEW_ID"),
            "video_bucket_id": _positive_id(values, "VIKUNJA_VIDEO_BUCKET_ID"),
            "mute_label_id": _positive_id(values, "VIKUNJA_MUTE_LABEL_ID"),
        },
    }
    return _sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode())


def control_state_digest(database: Path) -> str:
    """Digest immutable release control state, excluding run-time ledgers."""
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as connection:
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        baselines = connection.execute(
            "SELECT instance_key,generation,state,cutoff,inventory_digest,"
            "binding_inventory_digest,source_sha,denominator,task_denominator,"
            "raw_input_denominator,watermarks_json,runs_at_seal,drafts_at_seal,"
            "approvals_at_seal,outbox_at_seal FROM baseline_generation "
            "ORDER BY instance_key,generation"
        ).fetchall()
    return _sha256(json.dumps((version, baselines), default=str, separators=(",", ":")).encode())


def parse_activation(raw: bytes) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as error:
        raise ValueError("activation_invalid") from error
    valid_keys = {frozenset(ACTIVATION_KEYS), frozenset(STAGED_ACTIVATION_KEYS)}
    if not isinstance(value, dict) or frozenset(value) not in valid_keys:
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
    staged = value["schema"] == 3
    if (
        value["schema"] not in {2, 3}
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
        or (not staged and value["armed"] is not True)
        or (not staged and value["kill_switch"] is not False)
        or (staged and value["armed"] is not False)
        or (staged and value["kill_switch"] is not True)
        or not 1 <= int(value["max_external_writes_per_generation"]) <= 20
        or not 1 <= int(value["max_partner_sends_per_generation"]) <= 3
    ):
        if not staged and value.get("kill_switch") is True:
            raise ValueError("kill_switch_active")
        raise ValueError("activation_invalid" if staged else "runtime_not_armed")
    if staged:
        approval = value.get("approval")
        if (
            not SHA40.fullmatch(str(value.get("source_tree", "")))
            or not isinstance(approval, dict)
            or set(approval) != APPROVAL_KEYS
            or approval.get("schema") != 1
            or approval.get("stage") != "register-activation-generation"
            or approval.get("platform") != "discord"
            or not re.fullmatch(r"[1-9][0-9]{5,119}", str(approval.get("message_id", "")))
            or not isinstance(approval.get("text"), str)
            or not 1 <= len(str(approval["text"]).encode()) <= 1000
            or not HEX64.fullmatch(str(approval.get("text_sha256", "")))
            or _sha256(str(approval["text"]).encode()) != approval["text_sha256"]
        ):
            raise ValueError("activation_invalid")
    return value


def register_activation(
    database: Path,
    activation_path: Path,
    bindings_path: Path,
    *,
    expected_source_sha: str,
    environment: dict[str, str] | None = None,
    activation_owner_uid: int = 0,
    activation_owner_gid: int = 0,
    receipt_directory: Path | None = None,
) -> None:
    raw = _secure_bytes(
        activation_path, expected_uid=activation_owner_uid, expected_gid=activation_owner_gid
    )
    activation = parse_activation(raw)
    if activation["source_sha"] != expected_source_sha:
        raise ValueError("release_identity_mismatch")
    observed_state = control_state_digest(database)
    observed_bindings = binding_digest(bindings_path)
    observed_credentials = credential_fingerprint(environment)
    observed_receipts = receipt_bundle_digest(
        receipt_directory or activation_path.parent,
        expected_uid=activation_owner_uid,
        expected_gid=activation_owner_gid,
        shadow_context=_shadow_context(database, activation),
    )
    if (
        activation["state_digest"] != observed_state
        or activation["binding_digest"] != observed_bindings
        or activation["credential_fingerprint"] != observed_credentials
        or activation["receipt_bundle_sha256"] != observed_receipts
    ):
        raise ValueError("activation_binding_drift")
    generation = int(activation["generation"])
    activation_sha = _sha256(raw)
    expected_row = (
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
    )
    with sqlite3.connect(database, isolation_level="IMMEDIATE") as connection:
        connection.execute("BEGIN IMMEDIATE")
        previous = connection.execute(
            "SELECT MAX(generation) FROM activation_generation"
        ).fetchone()
        previous_generation = 0 if previous is None or previous[0] is None else int(previous[0])
        if generation == previous_generation:
            existing = connection.execute(
                "SELECT ceremony_id,source_sha,activation_sha256,receipt_bundle_sha256,"
                "state_digest,binding_digest,credential_fingerprint,baseline_instance_key,"
                "baseline_generation,max_external_writes,max_partner_sends "
                "FROM activation_generation WHERE generation=?",
                (generation,),
            ).fetchone()
            execution = connection.execute(
                "SELECT COUNT(*) FROM runtime_execution WHERE generation=? AND state='OPEN'",
                (generation,),
            ).fetchone()
            if existing == expected_row and execution == (1,):
                return
            raise ValueError("activation_generation_replay_mismatch")
        if generation < previous_generation:
            raise ValueError("activation_generation_not_monotone")
        baseline = connection.execute(
            "SELECT state FROM baseline_generation WHERE instance_key=? AND generation=?",
            (activation["baseline_instance_key"], activation["baseline_generation"]),
        ).fetchone()
        if baseline != ("SEALED",):
            raise ValueError("baseline_not_sealed")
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
        activation_owner_gid: int = 0,
        receipt_directory: str | Path | None = None,
        evidence_mode: int = 0o600,
        source_tree: str | None = None,
    ) -> None:
        self.database = Path(database)
        self.activation_path = Path(activation_path)
        self.quarantine_path = Path(quarantine_path)
        self.source_sha = source_sha
        self.bindings_path = Path(bindings_path) if bindings_path is not None else None
        self.environment = environment
        self.activation_owner_uid = activation_owner_uid
        self.activation_owner_gid = activation_owner_gid
        self.evidence_mode = evidence_mode
        self.source_tree = source_tree or (environment or {}).get("DIALOG_SOURCE_TREE", "")
        self.receipt_directory = (
            Path(receipt_directory)
            if receipt_directory is not None
            else self.activation_path.parent
        )
        self.smoke_receipt_path = self.activation_path.parent / "activation-smoke-receipt.json"
        self.arm_receipt_path = self.activation_path.parent / "arm-receipt.json"
        self.timer_receipt_path = self.activation_path.parent / "timer-enable-receipt.json"
        self.armed_marker_path = self.activation_path.parent / "armed"
        self.mutation_attempts: dict[str, int] = {}

    def _registered_activation(self) -> tuple[dict[str, Any], str]:
        raw = _secure_bytes(
            self.activation_path,
            expected_uid=self.activation_owner_uid,
            expected_gid=self.activation_owner_gid,
            expected_mode=self.evidence_mode,
        )
        value = parse_activation(raw)
        activation_sha = _sha256(raw)
        if value["source_sha"] != self.source_sha:
            raise ValueError("release_identity_mismatch")
        if value["receipt_bundle_sha256"] != receipt_bundle_digest(
            self.receipt_directory,
            expected_uid=self.activation_owner_uid,
            expected_gid=self.activation_owner_gid,
            expected_mode=self.evidence_mode,
            shadow_context=_shadow_context(self.database, value),
        ):
            raise ValueError("receipt_bundle_drift")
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

    def assert_registered_quarantined(self) -> dict[str, object]:
        """Attest a staged registration while retaining the write-blocking quarantine."""
        if not os.path.lexists(self.quarantine_path):
            raise ValueError("restore_quarantine_missing")
        value, activation_sha = self._registered_activation()
        if value["schema"] != 3 or value["armed"] is not False or value["kill_switch"] is not True:
            raise ValueError("staged_activation_required")
        return {
            "generation": value["generation"],
            "source_sha": value["source_sha"],
            "source_tree": value["source_tree"],
            "ceremony_id": value["ceremony_id"],
            "activation_sha256": activation_sha,
        }

    def _activation(self) -> tuple[dict[str, Any], str]:
        if os.path.lexists(self.quarantine_path):
            raise ValueError("restore_quarantine_active")
        value, activation_sha = self._registered_activation()
        if value["schema"] == 3:
            if self.source_tree != value["source_tree"]:
                raise ValueError("release_tree_mismatch")
            smoke_raw = _secure_bytes(
                self.smoke_receipt_path,
                expected_uid=self.activation_owner_uid,
                expected_gid=self.activation_owner_gid,
                expected_mode=self.evidence_mode,
            )
            arm_raw = _secure_bytes(
                self.arm_receipt_path,
                expected_uid=self.activation_owner_uid,
                expected_gid=self.activation_owner_gid,
                expected_mode=self.evidence_mode,
            )
            marker = _secure_bytes(
                self.armed_marker_path,
                expected_uid=self.activation_owner_uid,
                expected_gid=self.activation_owner_gid,
                expected_mode=self.evidence_mode,
            )
            timer_raw = _secure_bytes(
                self.timer_receipt_path,
                expected_uid=self.activation_owner_uid,
                expected_gid=self.activation_owner_gid,
                expected_mode=self.evidence_mode,
            )
            try:
                smoke = json.loads(smoke_raw)
                arm = json.loads(arm_raw)
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise ValueError("arm_receipt_invalid") from error
            approval = arm.get("approval") if isinstance(arm, dict) else None
            if (
                marker != b"armed\n"
                or not isinstance(smoke, dict)
                or not isinstance(arm, dict)
                or arm_raw
                != (json.dumps(arm, sort_keys=True, separators=(",", ":")) + "\n").encode()
                or set(arm)
                != {
                    "schema",
                    "stage",
                    "source_sha",
                    "source_tree",
                    "generation",
                    "ceremony_id",
                    "activation_sha256",
                    "smoke_receipt_sha256",
                    "approval",
                }
                or arm.get("schema") != 1
                or arm.get("stage") != "arm"
                or arm.get("source_sha") != value["source_sha"]
                or arm.get("source_tree") != value["source_tree"]
                or arm.get("generation") != value["generation"]
                or arm.get("ceremony_id") != value["ceremony_id"]
                or arm.get("activation_sha256") != activation_sha
                or arm.get("smoke_receipt_sha256") != _sha256(smoke_raw)
                or not isinstance(approval, dict)
                or set(approval) != APPROVAL_KEYS
                or approval.get("stage") != "arm"
                or approval.get("platform") != "discord"
                or not re.fullmatch(r"[1-9][0-9]{5,119}", str(approval.get("message_id", "")))
                or int(str(approval["message_id"])) <= int(str(value["approval"]["message_id"]))
                or _sha256(str(approval.get("text", "")).encode()) != approval.get("text_sha256")
                or smoke.get("activation_sha256") != activation_sha
                or smoke.get("generation") != value["generation"]
            ):
                raise ValueError("arm_receipt_invalid")
            validate_timer_enable_receipt(timer_raw, value, activation_sha, arm_raw)
        return value, activation_sha

    def assert_writable(self, action: str) -> None:
        self.mutation_attempts[action] = self.mutation_attempts.get(action, 0) + 1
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
        current_raw = _secure_bytes(
            self.activation_path,
            expected_uid=self.activation_owner_uid,
            expected_gid=self.activation_owner_gid,
            expected_mode=self.evidence_mode,
        )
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
            _sha256(
                _secure_bytes(
                    self.activation_path,
                    expected_uid=self.activation_owner_uid,
                    expected_gid=self.activation_owner_gid,
                    expected_mode=self.evidence_mode,
                )
            )
            != activation_sha
        ):
            raise ValueError("activation_changed_during_send_claim")
        return True

    def assert_armed(self) -> None:
        self._activation()

    def status(self) -> dict[str, Any]:
        activation, _activation_sha = self._activation()
        status = dict(activation)
        if status["schema"] == 3:
            status["armed"] = True
            status["kill_switch"] = False
        return status
