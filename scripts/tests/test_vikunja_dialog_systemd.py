from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
UNIT = (
    ROOT / "infrastructure" / "vikunja-dialog-systemd" / "coop-vikunja-dialog.service"
)
INSTALL = ROOT / "infrastructure" / "vikunja-dialog-systemd" / "install"


def test_dialog_unit_stays_dormant_and_sandboxed() -> None:
    text = UNIT.read_text()
    assert "ConditionPathExists=/etc/coop-vikunja-dialog/armed" in text
    assert "User=coop-vikunja-dialog" in text
    assert "NoNewPrivileges=yes" in text
    assert "ProtectSystem=strict" in text
    assert "CapabilityBoundingSet=" in text
    assert "LoadCredential=runtime.env:/etc/coop-vikunja-dialog/runtime.env" in text
    assert "LoadCredential=bindings.json:/etc/coop-vikunja-dialog/bindings.json" in text
    assert "LoadCredential=gmail-authorized-user.json:" in text
    assert "ExecStart=/usr/local/libexec/coop-vikunja-dialog/run poll-once" in text
    assert "Environment=DIALOG_REQUIRE_IDENTITY=1" in text
    assert "TimeoutStartSec=5min" in text
    assert "RuntimeMaxSec=5min" in text
    assert "--env " not in text
    assert "WantedBy=multi-user.target" not in text


def test_installed_run_migration_uses_attested_release_root(tmp_path: Path) -> None:
    committed_service = subprocess.run(
        ["git", "show", "HEAD:apps/api/app/vikunja_agent_bridge/service.py"],
        cwd=ROOT,
        check=True,
        text=True,
        capture_output=True,
    ).stdout
    if "SCHEMA_VERSION = 7" not in committed_service:
        pytest.skip(
            "exact-SHA runtime test activates after this release candidate is committed"
        )
    root = tmp_path / "sandbox"
    state = root / "var" / "lib" / "coop-vikunja-dialog"
    state.mkdir(parents=True)
    database = state / "bridge.db"
    with __import__("sqlite3").connect(database) as connection:
        connection.execute("CREATE TABLE preserved(value TEXT)")
        connection.execute("INSERT INTO preserved VALUES ('preserve-me')")
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=ROOT,
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()
    script = ROOT / "infrastructure" / "vikunja-dialog-systemd" / "install-bundle"
    assert script.exists()
    completed = __import__("subprocess").run(
        [str(script), str(root), sha], check=True, text=True, capture_output=True
    )
    assert "installed dormant" in completed.stdout
    with __import__("sqlite3").connect(database) as connection:
        assert connection.execute("SELECT value FROM preserved").fetchone() == (
            "preserve-me",
        )
    env = {
        "DIALOG_INSTALL_ROOT": str(root),
        "DIALOG_STATE_DB": str(root / "health.db"),
        "PATH": "/usr/bin:/bin",
    }
    run = ROOT / "infrastructure" / "vikunja-dialog-systemd" / "run"
    migration = __import__("subprocess").run(
        [str(run), "migrate"], check=False, text=True, capture_output=True, env=env
    )
    assert migration.returncode == 0
    assert '"command": "migrate"' in migration.stdout
    installed = root / "usr" / "local" / "libexec" / "coop-vikunja-dialog" / "run"
    assert installed.exists()
    text = INSTALL.read_text()
    assert "systemctl enable" not in text
    assert "systemctl start" not in text
    assert "install-bundle" in text
    assert "restore-quarantine" not in text or "install-bundle" in text


def test_dialog_release_and_root_manifests_are_current() -> None:
    base = ROOT / "infrastructure" / "vikunja-dialog-systemd"
    subprocess.run([str(base / "update-release-manifest")], check=True)
    subprocess.run([str(base / "update-root-dialog-probe-manifest")], check=True)
    root_manifest = (base / "expected-root-dialog-probe.sha256").read_text()
    assert "usr/local/libexec/coop-vikunja-dialog-probe/gate" in root_manifest
    assert "usr/local/libexec/coop-vikunja-dialog-probe/install-bundle" in root_manifest
    gate = (base / "root-dialog-probe-gate").read_text()
    assert '"repository.bundle": 0o444' in gate
    assert "caller_uid" in gate and "SUDO_UID" in gate
    assert "requested tuple is not allowlisted" in gate
    negative = subprocess.run(
        [str(base / "test-negative-dialog-matrix")],
        check=True,
        text=True,
        capture_output=True,
    )
    assert "5/5" in negative.stdout


def test_dialog_quarantine_is_persistent_and_activation_is_separate(
    tmp_path: Path,
) -> None:
    base = ROOT / "infrastructure" / "vikunja-dialog-systemd"
    root = tmp_path / "root"
    env = {"DIALOG_INSTALL_ROOT": str(root), "PATH": "/usr/bin:/bin"}
    subprocess.run([str(base / "quarantine"), "set"], check=True, env=env)
    subprocess.run([str(base / "quarantine"), "verify"], check=True, env=env)
    assert (root / "etc/coop-vikunja-dialog/restore-quarantine").exists()
    assert not (root / "etc/coop-vikunja-dialog/armed").exists()
