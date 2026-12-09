from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.no_db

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
    assert "LoadCredential=runtime.env" in text or "Environment=HERMES_RUNS_URL" in text
    assert "ExecStart=/usr/local/libexec/coop-vikunja-dialog/run poll-once" in text
    assert "Environment=DIALOG_REQUIRE_IDENTITY=1" in text
    assert "--env " not in text
    assert "WantedBy=multi-user.target" not in text


def test_installed_run_health_uses_release_root(tmp_path: Path) -> None:
    root = tmp_path / "sandbox"
    state = root / "var" / "lib" / "coop-vikunja-dialog"
    state.mkdir(parents=True)
    database = state / "bridge.db"
    database.write_bytes(b"preserve-me")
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
    assert database.read_bytes() == b"preserve-me"
    env = {
        "DIALOG_INSTALL_ROOT": str(root),
        "DIALOG_STATE_DB": str(root / "health.db"),
        "PATH": "/usr/bin:/bin",
    }
    run = ROOT / "infrastructure" / "vikunja-dialog-systemd" / "run"
    health = __import__("subprocess").run(
        [str(run), "health"], check=False, text=True, capture_output=True, env=env
    )
    assert health.returncode == 0
    assert "human_user_id" in health.stdout
    installed = root / "usr" / "local" / "libexec" / "coop-vikunja-dialog" / "run"
    assert installed.exists()
    text = INSTALL.read_text()
    assert "systemctl enable" not in text
    assert "systemctl start" not in text
    assert "install-bundle" in text
    assert "restore-quarantine" not in text or "install-bundle" in text
