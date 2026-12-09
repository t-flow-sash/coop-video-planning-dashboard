from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.no_db

ROOT = Path(__file__).parents[2]
UNIT = ROOT / "infrastructure" / "vikunja-dialog-systemd" / "coop-vikunja-dialog.service"
INSTALL = ROOT / "infrastructure" / "vikunja-dialog-systemd" / "install"


def test_dialog_unit_stays_dormant_and_sandboxed() -> None:
    text = UNIT.read_text()
    assert "ConditionPathExists=/etc/coop-vikunja-dialog/armed" in text
    assert "User=coop-vikunja-dialog" in text
    assert "NoNewPrivileges=yes" in text
    assert "ProtectSystem=strict" in text
    assert "CapabilityBoundingSet=" in text
    assert "LoadCredential=runtime.env" in text or "Environment=HERMES_RUNS_URL" in text
    assert "--env " not in text
    assert "WantedBy=multi-user.target" not in text


def test_install_script_never_enables_or_starts_the_unit() -> None:
    text = INSTALL.read_text()
    assert "systemctl enable" not in text
    assert "systemctl start" not in text
    assert "restore-quarantine" in text
    assert "armed" not in text.split("restore-quarantine", 1)[1]
