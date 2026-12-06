from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "infrastructure" / "due-confirmation-systemd"
SHA = "1" * 40
IMAGE_ID = "sha256:" + "2" * 64


class DueConfirmationSystemdContractTests(unittest.TestCase):
    def test_live_units_are_marker_gated_hardened_and_dormant_after_install(
        self,
    ) -> None:
        service = (DEPLOY / "due-confirmation-live.service").read_text()
        timer = (DEPLOY / "due-confirmation-live.timer").read_text()
        installer = (DEPLOY / "install-live.sh").read_text()

        self.assertIn(
            "ConditionPathExists=/etc/coop-due-confirmation-live/armed", service
        )
        self.assertIn("Type=oneshot", service)
        self.assertIn(
            "ExecStart=/usr/local/libexec/coop-due-confirmation-live/run live", service
        )
        for directive in (
            "NoNewPrivileges=yes",
            "ProtectSystem=strict",
            "ProtectHome=yes",
            "PrivateTmp=yes",
            "CapabilityBoundingSet=",
            "DevicePolicy=closed",
        ):
            self.assertIn(directive, service)
        self.assertIn("ReadOnlyPaths=/etc/coop-due-confirmation-live", service)
        self.assertIn("ReadWritePaths=/var/lib/coop-due-confirmation-live", service)
        self.assertIn("OnUnitActiveSec=30min", timer)
        self.assertIn("Persistent=false", timer)
        self.assertIn("RandomizedDelaySec=0", timer)
        self.assertNotIn("systemctl enable", installer)
        self.assertNotIn("systemctl start", installer)
        self.assertIn("stop_installed_live_units", installer)
        self.assertIn('systemctl disable --now "$unit"', installer)
        self.assertIn('systemctl stop "$unit"', installer)

    def test_live_runner_has_exact_activation_provenance_and_container_guards(
        self,
    ) -> None:
        runner = (DEPLOY / "run-live").read_text()

        self.assertIn("/etc/coop-due-confirmation-live", runner)
        self.assertIn("/var/lib/coop-due-confirmation-live", runner)
        self.assertIn("/run/coop-due-confirmation-live", runner)
        self.assertIn('exec 9>"$runtime/run.lock"', runner)
        self.assertIn('[[ -f "$config/armed" ]]', runner)
        self.assertIn('[[ "$armed" == true ]]', runner)
        self.assertIn('[[ "$kill_switch" == false ]]', runner)
        self.assertIn('[[ "$approved_sha" == "$source_revision" ]]', runner)
        self.assertIn("docker image inspect", runner)
        self.assertIn("org.opencontainers.image.revision", runner)
        self.assertIn("/app/image-source-revision", runner)
        self.assertIn("--network host", runner)
        self.assertIn("--read-only", runner)
        self.assertIn("--user 10001:10001", runner)
        self.assertIn("--cap-drop ALL", runner)
        self.assertIn("no-new-privileges", runner)
        self.assertIn("dst=/config/case-mapping.json,readonly", runner)
        self.assertIn("dst=/state", runner)
        self.assertIn("python -m app.due_confirmation.cli live", runner)
        self.assertIn("python -m app.due_confirmation.cli shadow", runner)

    def test_live_sandbox_install_uses_separate_paths_and_resets_to_disarmed(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "root"
            root.mkdir()
            mapping = Path(directory) / "mapping.json"
            provider = Path(directory) / "provider.env"
            mapping.write_text('{"schema_version":4,"cases":[]}\n')
            provider.write_text("VIKUNJA_TOKEN=placeholder\n")
            command = [
                str(DEPLOY / "install-live.sh"),
                "--root",
                str(root),
                "--image-id",
                IMAGE_ID,
                "--source-revision",
                SHA,
                "--mapping",
                str(mapping),
                "--provider-env",
                str(provider),
            ]
            subprocess.run(command, cwd=ROOT, check=True)
            activation = root / "etc/coop-due-confirmation-live/activation.env"
            self.assertEqual(
                activation.read_text(),
                "DUE_CONFIRMATION_ARMED=false\nKILL_SWITCH=true\nAPPROVED_SHA=\n",
            )
            self.assertFalse((activation.parent / "armed").exists())
            self.assertFalse((root / "etc/coop-due-confirmation").exists())
            state = root / "var/lib/coop-due-confirmation-live/state"
            self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o700)
            self.assertEqual(
                (state.stat().st_uid, state.stat().st_gid),
                (10001, 10001) if os.geteuid() == 0 else (os.geteuid(), os.getegid()),
            )
            sentinel = state / "persistent"
            sentinel.write_text("keep")
            (activation.parent / "armed").touch()
            activation.write_text(
                f"DUE_CONFIRMATION_ARMED=true\nKILL_SWITCH=false\nAPPROVED_SHA={SHA}\n"
            )
            subprocess.run(command, cwd=ROOT, check=True)
            self.assertEqual(sentinel.read_text(), "keep")
            self.assertFalse((activation.parent / "armed").exists())
            self.assertEqual(
                activation.read_text(),
                "DUE_CONFIRMATION_ARMED=false\nKILL_SWITCH=true\nAPPROVED_SHA=\n",
            )
            installer = (DEPLOY / "install-live.sh").read_text()
            self.assertNotIn("cp -r", installer)
            self.assertNotIn("rm -rf", installer)

    def test_live_runbook_has_exact_no_catch_up_rollout_and_rollback(self) -> None:
        runbook = (DEPLOY / "README-live.md").read_text()
        for text in (
            "No-Catch-up",
            "run baseline",
            "run shadow",
            "zweimal",
            "outbox=0",
            "SEND_READY=0",
            "DUE_CONFIRMATION_ARMED=true",
            "KILL_SWITCH=false",
            "APPROVED_SHA=$SOURCE_REVISION",
            "systemctl enable --now due-confirmation-live.timer",
            "systemctl disable --now due-confirmation-live.timer",
            "DUE_CONFIRMATION_ARMED=false",
            "KILL_SWITCH=true",
            "maximal eine Sendung pro Lauf",
        ):
            self.assertIn(text, runbook)

    def test_activation_guard_accepts_only_exact_live_tuple_and_marker(self) -> None:
        guard = DEPLOY / "validate-live-activation"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory)
            activation = config / "activation.env"
            source_revision = SHA

            def result(mode: str, text: str, marker: bool = False) -> int:
                activation.write_text(text)
                armed_marker = config / "armed"
                armed_marker.unlink(missing_ok=True)
                if marker:
                    armed_marker.touch()
                return subprocess.run(
                    [str(guard), mode, str(config), source_revision],
                    cwd=ROOT,
                    check=False,
                ).returncode

            valid = (
                f"DUE_CONFIRMATION_ARMED=true\nKILL_SWITCH=false\nAPPROVED_SHA={SHA}\n"
            )
            self.assertNotEqual(result("live", valid), 0)
            self.assertEqual(result("live", valid, marker=True), 0)
            self.assertNotEqual(
                result(
                    "live",
                    f"DUE_CONFIRMATION_ARMED=True\nKILL_SWITCH=false\nAPPROVED_SHA={SHA}\n",
                    marker=True,
                ),
                0,
            )
            self.assertNotEqual(
                result(
                    "live",
                    f"DUE_CONFIRMATION_ARMED=true\nKILL_SWITCH=false\nAPPROVED_SHA={'2' * 40}\n",
                    marker=True,
                ),
                0,
            )
            self.assertEqual(
                result(
                    "shadow",
                    "DUE_CONFIRMATION_ARMED=false\nKILL_SWITCH=true\nAPPROVED_SHA=\n",
                ),
                0,
            )
            self.assertNotEqual(result("shadow", valid, marker=True), 0)

    def test_live_validation_checks_ownership_activation_and_disabled_timer(
        self,
    ) -> None:
        verifier = (DEPLOY / "verify-live.sh").read_text()
        self.assertIn("root:root", verifier)
        self.assertIn("DUE_CONFIRMATION_ARMED=false", verifier)
        self.assertIn("KILL_SWITCH=true", verifier)
        self.assertIn("APPROVED_SHA=", verifier)
        self.assertIn("UnitFileState", verifier)
        self.assertIn("disabled", verifier)
        self.assertIn("ActiveState", verifier)
        self.assertIn("inactive", verifier)
        self.assertIn("case-mapping.json", verifier)
        self.assertIn("provider.env", verifier)
        self.assertIn("image-source-revision", verifier)

    def test_ci_checks_every_live_shell_and_unit_artifact(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        unit_verifier = (DEPLOY / "verify-units.sh").read_text()
        self.assertIn("run-live", workflow)
        self.assertIn("run-live", unit_verifier)
        self.assertIn("due-confirmation-live.service", unit_verifier)
        self.assertIn("due-confirmation-live.timer", unit_verifier)

    def test_units_are_fixture_only_fail_closed_and_hardened(self) -> None:
        service = (DEPLOY / "due-confirmation-fixture-shadow.service").read_text()
        timer = (DEPLOY / "due-confirmation-fixture-shadow.timer").read_text()

        self.assertIn(
            "ConditionPathExists=/etc/coop-due-confirmation/fixture-shadow.enabled",
            service,
        )
        self.assertIn("Type=oneshot", service)
        self.assertIn(
            "ExecStart=/usr/local/libexec/coop-due-confirmation/run-fixture-shadow",
            service,
        )
        self.assertIn("NoNewPrivileges=yes", service)
        self.assertIn("ProtectSystem=strict", service)
        self.assertIn("ProtectHome=yes", service)
        self.assertIn("PrivateTmp=yes", service)
        self.assertIn("CapabilityBoundingSet=", service)
        self.assertIn("DevicePolicy=closed", service)
        self.assertIn("ReadWritePaths=/var/lib/coop-due-confirmation", service)
        self.assertNotIn("live", service.lower())
        self.assertNotIn("gmail", service.lower())
        self.assertIn("Persistent=false", timer)
        self.assertIn("RandomizedDelaySec=", timer)

    def test_runner_is_sendless_digest_pinned_and_networkless(self) -> None:
        runner = (DEPLOY / "run-fixture-shadow").read_text()
        self.assertIn("python -m app.due_confirmation.cli shadow", runner)
        self.assertIn("--fixture /config/fixture.json", runner)
        self.assertIn("--network none", runner)
        self.assertIn("--read-only", runner)
        self.assertIn("--cap-drop ALL", runner)
        self.assertIn("no-new-privileges", runner)
        self.assertIn("--user 10001:10001", runner)
        self.assertNotIn("--env-file", runner)
        self.assertNotIn("GMAIL_", runner)
        self.assertNotIn("VIKUNJA_", runner)
        self.assertNotRegex(runner, r"docker run[^\n]*:[A-Za-z0-9_.-]+")
        self.assertIn("--cidfile", runner)
        self.assertIn('cidfile="$ciddir/cid"', runner)
        self.assertNotIn('cidfile="$(mktemp ', runner)
        self.assertIn('docker rm -f "$owned_cid"', runner)
        self.assertNotIn('docker rm -f "$container"', runner)

    def test_fixture_and_mapping_are_synthetic_and_empty(self) -> None:
        mapping = json.loads((DEPLOY / "case-mapping.fixture.json").read_text())
        fixture = json.loads((DEPLOY / "fixture.json").read_text())
        self.assertEqual(mapping, {"schema_version": 4, "cases": []})
        self.assertEqual(fixture, {"tasks": {}, "threads": {}})
        corpus = json.dumps({"mapping": mapping, "fixture": fixture}).lower()
        self.assertNotIn("@", corpus)
        self.assertNotIn("gmail", corpus)
        self.assertNotIn("vikunja", corpus)

    def test_sandbox_install_is_idempotent_disabled_and_owner_only(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            command = [
                str(DEPLOY / "install.sh"),
                "--root",
                str(root),
                "--image-id",
                IMAGE_ID,
                "--source-revision",
                SHA,
            ]
            subprocess.run(command, cwd=ROOT, check=True)
            subprocess.run(command, cwd=ROOT, check=True)

            config = root / "etc/coop-due-confirmation"
            runtime = root / "var/lib/coop-due-confirmation"
            state = runtime / "state"
            self.assertFalse((config / "fixture-shadow.enabled").exists())
            self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(runtime.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o700)
            self.assertEqual(
                stat.S_IMODE((config / "case-mapping.json").stat().st_mode), 0o600
            )
            self.assertEqual(
                stat.S_IMODE((config / "fixture.json").stat().st_mode), 0o600
            )
            expected_runtime_owner = (os.geteuid(), os.getegid())
            expected_state_owner = (
                (10001, 10001) if os.geteuid() == 0 else expected_runtime_owner
            )
            self.assertEqual(
                (state.stat().st_uid, state.stat().st_gid), expected_state_owner
            )
            self.assertEqual(
                (runtime.stat().st_uid, runtime.stat().st_gid), expected_runtime_owner
            )
            self.assertEqual(stat.S_IMODE((config / "image.env").stat().st_mode), 0o600)
            values = (config / "image.env").read_text()
            self.assertIn(f"IMAGE_ID={IMAGE_ID}", values)
            self.assertIn(f"SOURCE_REVISION={SHA}", values)

    def test_enable_script_requires_successful_verify_marker(self) -> None:
        text = (DEPLOY / "enable-fixture-timer.sh").read_text()
        self.assertIn("verified-at", text)
        self.assertIn("fixture-success-count", text)
        self.assertIn(
            "systemctl enable --now due-confirmation-fixture-shadow.timer", text
        )
        self.assertNotIn("due-confirmation-live", text)

    def test_verify_requires_explicit_disabled_unit_state(self) -> None:
        text = (DEPLOY / "verify.sh").read_text()
        self.assertIn("UnitFileState", text)
        self.assertIn("== disabled", text)
        self.assertNotIn("if systemctl is-enabled", text)

    def test_uninstall_preserves_state_without_explicit_purge(self) -> None:
        text = (DEPLOY / "uninstall.sh").read_text()
        self.assertIn("--purge-state", text)
        self.assertIn('systemctl disable --now "$unit"', text)
        self.assertIn('systemctl stop "$unit"', text)
        self.assertIn("stop_installed_units", text)
        self.assertNotIn(
            "systemctl stop due-confirmation-fixture-shadow.service >/dev/null 2>&1 || true",
            text,
        )
        self.assertNotIn("coop-due-date-calendar", text)

    def test_install_fails_closed_when_existing_units_do_not_stop(self) -> None:
        text = (DEPLOY / "install.sh").read_text()
        self.assertIn("state_uid=10001", text)
        self.assertIn("config_uid=0", text)
        self.assertIn("realpath -e", text)
        self.assertIn("-type l", text)
        self.assertIn("stop_installed_units", text)
        self.assertIn("fixture service remains active", text)
        self.assertNotIn(
            "systemctl stop due-confirmation-fixture-shadow.service >/dev/null 2>&1 || true",
            text,
        )

    def test_runner_uses_capabilityless_readable_staging_and_records_success(
        self,
    ) -> None:
        text = (DEPLOY / "run-fixture-shadow").read_text()
        self.assertIn('install -d -o root -g root -m 0700 "$runtime"', text)
        self.assertIn('chmod 0755 "$staging"', text)
        self.assertIn("install -o root -g root -m 0444", text)
        self.assertNotIn('chown 10001:10001 "$staging"', text)
        self.assertIn('export DOCKER_CONFIG="$runtime/docker-config"', text)
        self.assertIn("fixture-success-count", text)
        self.assertIn('state="$runtime_state/state"', text)

    def test_build_output_is_atomic_without_chmodding_parent(self) -> None:
        text = (DEPLOY / "build-image.sh").read_text()
        self.assertIn("mktemp --tmpdir=", text)
        self.assertNotIn('install -d -m 0700 "$(dirname "$output")"', text)

    def test_ci_runs_systemd_contract_and_shellcheck(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        self.assertIn("scripts.tests.test_due_confirmation_systemd", workflow)
        self.assertIn("shellcheck infrastructure/due-confirmation-systemd/", workflow)

    def test_scripts_are_executable(self) -> None:
        for path in DEPLOY.glob("*.sh"):
            self.assertTrue(os.access(path, os.X_OK), path)
        for name in ("run-fixture-shadow", "run-live", "validate-live-activation"):
            self.assertTrue(os.access(DEPLOY / name, os.X_OK), name)


if __name__ == "__main__":
    unittest.main()
