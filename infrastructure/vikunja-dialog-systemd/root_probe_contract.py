"""Canonical source and target inventory for the dialog root probe."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

BASE = Path(__file__).resolve().parent
REPOSITORY = BASE.parents[1]
PROBE_PREFIX = "usr/local/libexec/coop-vikunja-dialog-probe"

CORE: dict[str, tuple[str, int]] = {
    "gate": ("infrastructure/vikunja-dialog-systemd/root-dialog-probe-gate", 0o555),
    "install-bundle": ("infrastructure/vikunja-dialog-systemd/install-bundle", 0o555),
    "run": ("infrastructure/vikunja-dialog-systemd/run", 0o555),
    "quarantine": ("infrastructure/vikunja-dialog-systemd/quarantine", 0o555),
    "verify-quarantine": (
        "infrastructure/vikunja-dialog-systemd/verify-quarantine",
        0o555,
    ),
    "verify-installation": (
        "infrastructure/vikunja-dialog-systemd/verify-installation",
        0o555,
    ),
    "verify-private-bundle": (
        "infrastructure/vikunja-dialog-systemd/verify-private-bundle",
        0o555,
    ),
    "release-tree": (
        "infrastructure/vikunja-dialog-systemd/release-tree",
        0o555,
    ),
    "secure_snapshot.py": (
        "infrastructure/vikunja-dialog-systemd/secure_snapshot.py",
        0o444,
    ),
    "activate": ("infrastructure/vikunja-dialog-systemd/activate", 0o555),
    "register-activation-generation": (
        "infrastructure/vikunja-dialog-systemd/register-activation-generation",
        0o555,
    ),
    "activation-smoke": (
        "infrastructure/vikunja-dialog-systemd/activation-smoke",
        0o555,
    ),
    "arm": ("infrastructure/vikunja-dialog-systemd/arm", 0o555),
    "enable-timer": ("infrastructure/vikunja-dialog-systemd/enable-timer", 0o555),
    "evidence-file": (
        "infrastructure/vikunja-dialog-systemd/evidence-file",
        0o555,
    ),
    "lifecycle-lock": (
        "infrastructure/vikunja-dialog-systemd/lifecycle-lock",
        0o555,
    ),
    "rollback": ("infrastructure/vikunja-dialog-systemd/rollback", 0o555),
    "migrate-state": ("infrastructure/vikunja-dialog-systemd/migrate-state", 0o555),
    "rollback-state": ("infrastructure/vikunja-dialog-systemd/rollback-state", 0o555),
    "test-root-dialog-lifecycle": (
        "infrastructure/vikunja-dialog-systemd/test-root-dialog-lifecycle",
        0o555,
    ),
    "test-negative-dialog-matrix": (
        "infrastructure/vikunja-dialog-systemd/test-negative-dialog-matrix",
        0o555,
    ),
    "coop-vikunja-dialog.service": (
        "infrastructure/vikunja-dialog-systemd/coop-vikunja-dialog.service",
        0o444,
    ),
    "coop-vikunja-dialog.timer": (
        "infrastructure/vikunja-dialog-systemd/coop-vikunja-dialog.timer",
        0o444,
    ),
    "expected-release.sha256": (
        "infrastructure/vikunja-dialog-systemd/expected-release.sha256",
        0o444,
    ),
    "helper-capabilities.json": (
        "infrastructure/vikunja-dialog-systemd/helper-capabilities.json",
        0o444,
    ),
    "README.md": ("infrastructure/vikunja-dialog-systemd/README.md", 0o444),
    "BEDIENUNG.md": ("docs/coop-manager-bedienung.md", 0o444),
    "ROOT-README.md": (
        "infrastructure/vikunja-dialog-systemd/README-root-dialog-probe.md",
        0o444,
    ),
}


def tracked_runtime_sources() -> list[str]:
    completed = subprocess.run(
        ["git", "ls-files", "-z", "--", "apps/api/app"],
        cwd=REPOSITORY,
        check=True,
        capture_output=True,
    )
    paths = completed.stdout.decode("utf-8").split("\0")
    result = sorted(path for path in paths if path)
    if not result or any(not path.startswith("apps/api/app/") for path in result):
        raise ValueError("runtime_source_inventory_invalid")
    return result


def artifact_sources() -> dict[str, tuple[str, int]]:
    artifacts = dict(CORE)
    for source in tracked_runtime_sources():
        key = f"runtime/{source}"
        if key in artifacts:
            raise ValueError("artifact_collision")
        artifacts[key] = (source, 0o444)
    return dict(sorted(artifacts.items()))


def private_manifest() -> bytes:
    artifacts: dict[str, dict[str, object]] = {}
    for key, (source, mode) in artifact_sources().items():
        payload = (REPOSITORY / source).read_bytes()
        artifacts[key] = {
            "gid": 0,
            "mode": f"{mode:04o}",
            "sha256": hashlib.sha256(payload).hexdigest(),
            "source": source,
            "uid": 0,
        }
    return (
        json.dumps(
            {"artifacts": artifacts, "schema": 1}, sort_keys=True, separators=(",", ":")
        )
        + "\n"
    ).encode()


def root_manifest_entries() -> dict[str, bytes]:
    entries = {
        f"{PROBE_PREFIX}/{key}": (REPOSITORY / source).read_bytes()
        for key, (source, _mode) in artifact_sources().items()
    }
    entries[f"{PROBE_PREFIX}/private-bundle.json"] = private_manifest()
    entries["etc/sudoers.d/coop-vikunja-dialog-probe"] = (
        BASE / "root-dialog-probe.sudoers"
    ).read_bytes()
    return dict(sorted(entries.items()))
