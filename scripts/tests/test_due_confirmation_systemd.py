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
    def _live_install_command(
        self, root: Path, mapping: Path, provider: Path
    ) -> list[str]:
        return [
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

    @staticmethod
    def _valid_provider_text() -> str:
        return "".join(
            f"{key}=value\n"
            for key in (
                "VIKUNJA_URL",
                "VIKUNJA_URL_SHA256",
                "VIKUNJA_TOKEN",
                "VIKUNJA_BOT_USER_ID",
                "VIKUNJA_BOT_USERNAME_SHA256",
                "GMAIL_CLIENT_ID",
                "GMAIL_CLIENT_SECRET",
                "GMAIL_REFRESH_TOKEN",
                "GMAIL_ACCOUNT",
                "GMAIL_ACCOUNT_SHA256",
            )
        )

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
        self.assertIn('[[ -f "$snapshot/armed" ]]', runner)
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
        self.assertIn("python -m app.due_confirmation.cli baseline", runner)
        self.assertNotIn("--env-file", runner)
        self.assertIn('provider_env+=(--env "$key=$value")', runner)

    def test_runtime_snapshot_cleanup_is_narrow_and_fail_closed(self) -> None:
        cleanup = DEPLOY / "cleanup-runtime-snapshot"
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            runtime = base / "runtime"
            runtime.mkdir(mode=0o700)

            snapshot = runtime / "snapshot.ABC123"
            snapshot.mkdir(mode=0o700)
            sealed = snapshot / "provider.env"
            sealed.write_text("secret-placeholder\n")
            sealed.chmod(0o444)
            snapshot.chmod(0o555)
            cleanup_command = [str(cleanup), str(runtime), str(snapshot)]
            if os.geteuid() == 0:
                cleanup_command = [
                    "capsh",
                    "--drop=all",
                    "--caps=",
                    "--",
                    "-c",
                    'exec "$@"',
                    "--",
                    *cleanup_command,
                ]
            self.assertEqual(
                subprocess.run(cleanup_command, check=False).returncode,
                0,
            )
            self.assertFalse(snapshot.exists())

            outside = base / "outside"
            outside.mkdir()
            sentinel = outside / "sentinel"
            sentinel.write_text("keep")
            symlink = runtime / "snapshot.DEF456"
            symlink.symlink_to(outside, target_is_directory=True)
            self.assertNotEqual(
                subprocess.run(
                    [str(cleanup), str(runtime), str(symlink)], check=False
                ).returncode,
                0,
            )
            self.assertEqual(sentinel.read_text(), "keep")

            manipulated = runtime / "snapshot.GHI789"
            manipulated.mkdir(mode=0o700)
            nested = manipulated / "unexpected"
            nested.mkdir(mode=0o555)
            manipulated.chmod(0o555)
            self.assertNotEqual(
                subprocess.run(
                    [str(cleanup), str(runtime), str(manipulated)], check=False
                ).returncode,
                0,
            )
            self.assertTrue(manipulated.exists())

    def test_live_service_accepts_only_review_exit_two(self) -> None:
        service = (DEPLOY / "due-confirmation-live.service").read_text()
        success_lines = [
            line for line in service.splitlines() if line.startswith("SuccessExitStatus=")
        ]
        self.assertEqual(success_lines, ["SuccessExitStatus=2"])
        self.assertNotIn("SuccessExitStatus=1", service)
        self.assertNotIn("SuccessExitStatus=3", service)

    def test_runner_registers_cleanup_before_snapshot_acquisition(self) -> None:
        runner = (DEPLOY / "run-live").read_text()
        empty_snapshot = runner.index('snapshot=""')
        cleanup_trap = runner.index("trap cleanup EXIT")
        snapshot_acquisition = runner.index('snapshot="$(/usr/local/libexec/')
        self.assertLess(empty_snapshot, cleanup_trap)
        self.assertLess(cleanup_trap, snapshot_acquisition)
        self.assertIn('if [[ -n "$snapshot" ]]; then', runner)

    def test_runner_surfaces_snapshot_cleanup_failure_and_preserves_worker_status(
        self,
    ) -> None:
        runner = (DEPLOY / "run-live").read_text()
        self.assertIn('cleanup_failed=false', runner)
        self.assertIn('cleanup-runtime-snapshot "$runtime" "$snapshot"', runner)
        self.assertIn('[[ "$cleanup_failed" == false ]] || status=1', runner)
        self.assertNotIn('rm -rf -- "$ciddir" "$snapshot"', runner)

    def test_exact_live_unit_sandbox_executes_exit_and_cleanup_contract(self) -> None:
        probe = DEPLOY / "test-live-unit-lifecycle"
        self.assertTrue(probe.is_file())
        self.assertIn("exit_contract.py", probe.read_text())
        if os.geteuid() != 0:
            if os.environ.get("GITHUB_ACTIONS") != "true":
                self.skipTest("exact systemd sandbox probe requires root or the CI gate")
            commit = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=ROOT,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            tree = subprocess.run(
                ["git", "rev-parse", "HEAD^{tree}"],
                cwd=ROOT,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            manifest = subprocess.run(
                [
                    "git",
                    "rev-parse",
                    "HEAD:infrastructure/due-confirmation-systemd/expected-root-systemd-probe.sha256",
                ],
                cwd=ROOT,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            request = f"commit={commit}\ntree={tree}\nmanifest={manifest}\n"
            result = subprocess.run(
                [
                    "/usr/bin/sudo",
                    "-n",
                    "/usr/local/libexec/coop-due-confirmation-probe/gate",
                ],
                input=request,
                cwd=ROOT,
                check=False,
                capture_output=True,
                text=True,
                timeout=75,
            )
        else:
            result = subprocess.run(
                [
                    str(probe),
                    str(DEPLOY / "cleanup-runtime-snapshot"),
                    str(ROOT / "apps/api/app/due_confirmation/exit_contract.py"),
                    str(DEPLOY / "due-confirmation-live.service"),
                ],
                cwd=ROOT,
                check=False,
                capture_output=True,
                text=True,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        evidence = json.loads(result.stdout.splitlines()[-1])
        self.assertEqual(evidence["sandbox"], "exact")
        self.assertEqual(evidence["snapshots_remaining"], 0)
        self.assertEqual(
            evidence["statuses"],
            {
                "review": [2, "success"],
                "failure": [1, "exit-code"],
                "send_uncertain": [1, "exit-code"],
                "mixed": [1, "exit-code"],
                "other_nonzero": [42, "exit-code"],
                "cleanup_after_zero": [1, "exit-code"],
                "cleanup_after_review": [1, "exit-code"],
                "sigint": [130, "exit-code"],
                "sigterm": [143, "exit-code"],
            },
        )

    def test_provider_environment_is_an_exact_fail_closed_allowlist(self) -> None:
        invalid_lines = (
            "PYTHONPATH=/state",
            "LD_PRELOAD=/state/evil.so",
            "SSL_CERT_FILE=/state/ca.pem",
            "HTTP_PROXY=http://unexpected.invalid",
            "HTTPS_PROXY=http://unexpected.invalid",
            "NO_PROXY=localhost",
            "http_proxy=http://lowercase.invalid",
            "https_proxy=http://lowercase.invalid",
            "no_proxy=localhost",
            "ALL_PROXY=socks5://unexpected.invalid",
            "all_proxy=socks5://unexpected.invalid",
            "DUE_CONFIRMATION_ARMED=true",
            "UNKNOWN=value",
        )
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            mapping = base / "mapping.json"
            mapping.write_text('{"schema_version":4,"cases":[]}\n')
            for index, invalid in enumerate(invalid_lines):
                root = base / f"root-{index}"
                root.mkdir()
                provider = base / f"provider-{index}.env"
                provider.write_text(self._valid_provider_text() + invalid + "\n")
                result = subprocess.run(
                    self._live_install_command(root, mapping, provider),
                    cwd=ROOT,
                    check=False,
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(result.returncode, 0, invalid)

            duplicate_root = base / "root-duplicate"
            duplicate_root.mkdir()
            duplicate = base / "provider-duplicate.env"
            duplicate.write_text(self._valid_provider_text() + "VIKUNJA_TOKEN=again\n")
            result = subprocess.run(
                self._live_install_command(duplicate_root, mapping, duplicate),
                cwd=ROOT,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)

    def test_expected_release_manifest_is_committed_current_and_source_bound(
        self,
    ) -> None:
        manifest = DEPLOY / "expected-release.sha256"
        helper = DEPLOY / "update-release-manifest"
        self.assertTrue(manifest.is_file())
        subprocess.run([str(helper), "--check"], cwd=ROOT, check=True)
        entries = manifest.read_text().splitlines()
        self.assertEqual(len(entries), 12)
        self.assertTrue(
            any(
                line.endswith("  usr/local/libexec/coop-due-confirmation-live/run")
                for line in entries
            )
        )
        self.assertTrue(
            any(
                line.endswith(
                    "  usr/local/libexec/coop-due-confirmation-live/prepare-runtime-snapshot"
                )
                for line in entries
            )
        )
        self.assertTrue(
            any(
                line.endswith(
                    "  usr/local/libexec/coop-due-confirmation-live/verify-runtime-snapshot"
                )
                for line in entries
            )
        )

        with tempfile.TemporaryDirectory() as directory:
            copied = Path(directory) / "deploy"
            subprocess.run(["cp", "-a", str(DEPLOY), str(copied)], check=True)
            (copied / "run-live").write_bytes(
                (copied / "run-live").read_bytes() + b"# mutation\n"
            )
            base = Path(directory)
            root = base / "root"
            root.mkdir()
            mapping = base / "mapping.json"
            provider = base / "provider.env"
            mapping.write_text('{"schema_version":4,"cases":[]}\n')
            provider.write_text(self._valid_provider_text())
            command = self._live_install_command(root, mapping, provider)
            command[0] = str(copied / "install-live.sh")
            self.assertNotEqual(
                subprocess.run(command, cwd=ROOT, check=False).returncode, 0
            )

    def test_installer_pins_verified_sources_before_installation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            copied = base / "deploy"
            subprocess.run(["cp", "-a", str(DEPLOY), str(copied)], check=True)
            trusted_run = (copied / "run-live").read_bytes()
            installer = copied / "install-live.sh"
            marker = "# VERIFIED_SOURCE_SNAPSHOT_BOUNDARY"
            installer_text = installer.read_text()
            self.assertIn(marker, installer_text)
            installer.write_text(
                installer_text.replace(
                    marker,
                    'printf \'# deterministic source race\\n\' >> "$base/run-live"\n'
                    + marker,
                    1,
                )
            )

            root = base / "root"
            root.mkdir()
            mapping = base / "mapping.json"
            provider = base / "provider.env"
            mapping.write_text('{"schema_version":4,"cases":[]}\n')
            provider.write_text(self._valid_provider_text())
            command = self._live_install_command(root, mapping, provider)
            command[0] = str(installer)

            subprocess.run(command, cwd=ROOT, check=True)
            installed_run = (
                root / "usr/local/libexec/coop-due-confirmation-live/run"
            )
            self.assertEqual(installed_run.read_bytes(), trusted_run)
            verifier = (
                root
                / "usr/local/libexec/coop-due-confirmation-live/verify-installation"
            )
            subprocess.run([str(verifier), str(root)], cwd=ROOT, check=True)

    def test_installer_rolls_back_when_post_install_attestation_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "root"
            root.mkdir()
            mapping = base / "mapping.json"
            provider = base / "provider.env"
            mapping.write_text('{"schema_version":4,"cases":[]}\n')
            provider.write_text(self._valid_provider_text())
            subprocess.run(
                self._live_install_command(root, mapping, provider),
                cwd=ROOT,
                check=True,
            )
            installed_run = (
                root / "usr/local/libexec/coop-due-confirmation-live/run"
            )
            trusted_run = installed_run.read_bytes()

            copied = base / "deploy"
            subprocess.run(["cp", "-a", str(DEPLOY), str(copied)], check=True)
            installer = copied / "install-live.sh"
            marker = '"$(path /usr/local/libexec/coop-due-confirmation-live/verify-installation)" "$root"'
            installer_text = installer.read_text()
            self.assertIn(marker, installer_text)
            installer.write_text(
                installer_text.replace(
                    marker,
                    'printf \'# corrupt installed release\\n\' >> "$(path /usr/local/libexec/coop-due-confirmation-live/run)"\n'
                    + marker,
                    1,
                )
            )
            command = self._live_install_command(root, mapping, provider)
            command[0] = str(installer)

            self.assertNotEqual(
                subprocess.run(command, cwd=ROOT, check=False).returncode, 0
            )
            self.assertEqual(installed_run.read_bytes(), trusted_run)
            verifier = (
                root
                / "usr/local/libexec/coop-due-confirmation-live/verify-installation"
            )
            subprocess.run([str(verifier), str(root)], cwd=ROOT, check=True)

    def test_runtime_snapshot_pins_attested_inputs_and_rejects_drift(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "root"
            root.mkdir()
            mapping = base / "mapping.json"
            provider = base / "provider.env"
            mapping.write_text('{"schema_version":4,"cases":[]}\n')
            provider.write_text(self._valid_provider_text())
            subprocess.run(
                self._live_install_command(root, mapping, provider),
                cwd=ROOT,
                check=True,
            )
            config = root / "etc/coop-due-confirmation-live"
            runtime = root / "run/coop-due-confirmation-live"
            runtime.mkdir(parents=True)
            helper = (
                root
                / "usr/local/libexec/coop-due-confirmation-live/prepare-runtime-snapshot"
            )
            snapshot = Path(
                subprocess.run(
                    [str(helper), "shadow", str(config), str(runtime)],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()
            )
            pinned_mapping = (snapshot / "case-mapping.json").read_bytes()
            pinned_provider = (snapshot / "provider.env").read_bytes()
            pinned_image = (snapshot / "image.env").read_bytes()
            pinned_runtime_manifest = (snapshot / "runtime-inputs.sha256").read_bytes()
            expected_owner = (os.geteuid(), os.getegid())
            self.assertEqual(
                (
                    snapshot.stat().st_uid,
                    snapshot.stat().st_gid,
                    stat.S_IMODE(snapshot.stat().st_mode),
                ),
                (*expected_owner, 0o555),
            )
            for sealed_name in (
                "runtime-inputs.sha256",
                "case-mapping.json",
                "provider.env",
                "image.env",
                "snapshot.sha256",
            ):
                sealed = snapshot / sealed_name
                self.assertEqual(
                    (
                        sealed.stat().st_uid,
                        sealed.stat().st_gid,
                        stat.S_IMODE(sealed.stat().st_mode),
                    ),
                    (*expected_owner, 0o444),
                    sealed_name,
                )
            (config / "case-mapping.json").write_text("{}\n")
            (config / "provider.env").write_text("HTTPS_PROXY=http://evil.invalid\n")
            (config / "image.env").write_text(
                f"IMAGE_ID={IMAGE_ID}\nSOURCE_REVISION={'3' * 40}\n"
            )
            (config / "runtime-inputs.sha256").write_text("0" * 64 + "  invalid\n")
            self.assertEqual(
                (snapshot / "case-mapping.json").read_bytes(), pinned_mapping
            )
            self.assertEqual((snapshot / "provider.env").read_bytes(), pinned_provider)
            self.assertEqual((snapshot / "image.env").read_bytes(), pinned_image)
            self.assertEqual(
                (snapshot / "runtime-inputs.sha256").read_bytes(),
                pinned_runtime_manifest,
            )
            launched_mapping = subprocess.run(
                [
                    "python3",
                    "-c",
                    "import pathlib,sys; sys.stdout.buffer.write(pathlib.Path(sys.argv[1]).read_bytes())",
                    str(snapshot / "case-mapping.json"),
                ],
                check=True,
                capture_output=True,
            ).stdout
            self.assertEqual(launched_mapping, pinned_mapping)
            self.assertNotEqual(
                subprocess.run(
                    [str(helper), "shadow", str(config), str(runtime)], check=False
                ).returncode,
                0,
            )

    def test_final_runtime_snapshot_gate_rejects_drift_addition_and_replace(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "root"
            root.mkdir()
            mapping = base / "mapping.json"
            provider = base / "provider.env"
            mapping.write_text('{"schema_version":4,"cases":[]}\n')
            provider.write_text(self._valid_provider_text())
            subprocess.run(
                self._live_install_command(root, mapping, provider),
                cwd=ROOT,
                check=True,
            )
            config = root / "etc/coop-due-confirmation-live"
            runtime = root / "run/coop-due-confirmation-live"
            runtime.mkdir(parents=True)
            prepare = (
                root
                / "usr/local/libexec/coop-due-confirmation-live/prepare-runtime-snapshot"
            )
            snapshot = Path(
                subprocess.run(
                    [str(prepare), "shadow", str(config), str(runtime)],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()
            )
            verifier = (
                root
                / "usr/local/libexec/coop-due-confirmation-live/verify-runtime-snapshot"
            )
            self.assertTrue(verifier.is_file())
            subprocess.run([str(verifier), "shadow", str(snapshot)], check=True)

            provider_snapshot = snapshot / "provider.env"
            provider_bytes = provider_snapshot.read_bytes()
            provider_snapshot.chmod(0o644)
            provider_snapshot.write_bytes(provider_bytes.replace(b"value", b"drift", 1))
            provider_snapshot.chmod(0o444)
            self.assertNotEqual(
                subprocess.run(
                    [str(verifier), "shadow", str(snapshot)], check=False
                ).returncode,
                0,
            )
            provider_snapshot.chmod(0o644)
            provider_snapshot.write_bytes(provider_bytes)
            provider_snapshot.chmod(0o444)

            snapshot.chmod(0o755)
            unexpected = snapshot / "unexpected"
            unexpected.mkdir(mode=0o555)
            snapshot.chmod(0o555)
            self.assertNotEqual(
                subprocess.run(
                    [str(verifier), "shadow", str(snapshot)], check=False
                ).returncode,
                0,
            )
            snapshot.chmod(0o755)
            unexpected.rmdir()
            replacement = snapshot / "replacement"
            replacement.write_text("{}\n")
            replacement.chmod(0o444)
            replacement.replace(snapshot / "case-mapping.json")
            snapshot.chmod(0o555)
            self.assertNotEqual(
                subprocess.run(
                    [str(verifier), "shadow", str(snapshot)], check=False
                ).returncode,
                0,
            )

    def test_runner_verifies_then_uses_only_runtime_snapshot_inputs(self) -> None:
        runner = (DEPLOY / "run-live").read_text()
        verify_index = runner.index("verify-installation")
        snapshot_index = runner.index("prepare-runtime-snapshot")
        docker_index = runner.index("common=(docker run")
        final_snapshot_gate = runner.rindex("verify-runtime-snapshot")
        docker_dispatch = runner.index('if [[ "$mode" == live ]]', docker_index)
        self.assertLess(verify_index, snapshot_index)
        self.assertLess(snapshot_index, docker_index)
        self.assertGreater(final_snapshot_gate, docker_index)
        self.assertLess(final_snapshot_gate, docker_dispatch)
        self.assertIn('metadata="$snapshot/image.env"', runner)
        self.assertIn('provider="$snapshot/provider.env"', runner)
        self.assertIn('mapping="$snapshot/case-mapping.json"', runner)
        self.assertIn('activation="$snapshot/activation.env"', runner)
        self.assertNotIn('provider="$config/provider.env"', runner)
        self.assertNotIn('mapping="$config/case-mapping.json"', runner)

    def test_live_snapshot_pins_activation_and_marker_after_verification(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "root"
            root.mkdir()
            mapping = base / "mapping.json"
            provider = base / "provider.env"
            mapping.write_text('{"schema_version":4,"cases":[]}\n')
            provider.write_text(self._valid_provider_text())
            subprocess.run(
                self._live_install_command(root, mapping, provider),
                cwd=ROOT,
                check=True,
            )
            config = root / "etc/coop-due-confirmation-live"
            runtime = root / "run/coop-due-confirmation-live"
            runtime.mkdir(parents=True)
            activation = config / "activation.env"
            approved = (
                f"DUE_CONFIRMATION_ARMED=true\nKILL_SWITCH=false\nAPPROVED_SHA={SHA}\n"
            )
            activation.write_text(approved)
            activation.chmod(0o600)
            marker = config / "armed"
            marker.touch()
            marker.chmod(0o600)
            helper = (
                root
                / "usr/local/libexec/coop-due-confirmation-live/prepare-runtime-snapshot"
            )
            snapshot = Path(
                subprocess.run(
                    [str(helper), "live", str(config), str(runtime)],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()
            )
            activation.write_text(
                "DUE_CONFIRMATION_ARMED=false\nKILL_SWITCH=true\nAPPROVED_SHA=\n"
            )
            marker.unlink()
            self.assertEqual((snapshot / "activation.env").read_text(), approved)
            self.assertTrue((snapshot / "armed").is_file())
            expected_owner = (os.geteuid(), os.getegid())
            for sealed in (
                snapshot / "activation.env",
                snapshot / "armed",
                snapshot / "snapshot.sha256",
            ):
                self.assertEqual(
                    (
                        sealed.stat().st_uid,
                        sealed.stat().st_gid,
                        stat.S_IMODE(sealed.stat().st_mode),
                    ),
                    (*expected_owner, 0o444),
                )
            verifier = (
                root
                / "usr/local/libexec/coop-due-confirmation-live/verify-runtime-snapshot"
            )
            subprocess.run([str(verifier), "live", str(snapshot)], check=True)
            snapshot_activation = snapshot / "activation.env"
            snapshot_activation.chmod(0o644)
            snapshot_activation.write_text(
                "DUE_CONFIRMATION_ARMED=false\nKILL_SWITCH=true\nAPPROVED_SHA=\n"
            )
            snapshot_activation.chmod(0o444)
            self.assertNotEqual(
                subprocess.run(
                    [str(verifier), "live", str(snapshot)], check=False
                ).returncode,
                0,
            )

    def test_live_sandbox_install_uses_separate_paths_and_resets_to_disarmed(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "root"
            root.mkdir()
            mapping = Path(directory) / "mapping.json"
            provider = Path(directory) / "provider.env"
            mapping.write_text('{"schema_version":4,"cases":[]}\n')
            provider.write_text(self._valid_provider_text())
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
            self.assertNotIn(
                'rm -rf -- "$(path /var/lib/coop-due-confirmation-live)', installer
            )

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
                    [str(guard), mode, str(config), source_revision, str(config)],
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
            for invalid_bytes in (
                valid.rstrip("\n"),
                valid + "\n",
                valid.replace("\n", "\r\n"),
                valid + valid,
                valid + "EXTRA",
            ):
                self.assertNotEqual(result("live", invalid_bytes, marker=True), 0)

    def test_installed_manifest_detects_every_static_artifact_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "root"
            root.mkdir()
            mapping = base / "mapping.json"
            provider = base / "provider.env"
            mapping.write_text('{"schema_version":4,"cases":[]}\n')
            provider.write_text(self._valid_provider_text())
            command = self._live_install_command(root, mapping, provider)
            subprocess.run(command, cwd=ROOT, check=True)
            verifier = (
                root
                / "usr/local/libexec/coop-due-confirmation-live/verify-installation"
            )
            subprocess.run([str(verifier), str(root)], cwd=ROOT, check=True)
            manifest = root / "etc/coop-due-confirmation-live/expected-release.sha256"
            expected_owner = (
                (0, 0) if os.geteuid() == 0 else (os.geteuid(), os.getegid())
            )
            self.assertEqual(
                (manifest.stat().st_uid, manifest.stat().st_gid), expected_owner
            )
            self.assertEqual(stat.S_IMODE(manifest.stat().st_mode), 0o600)
            artifacts = [
                line.split("  ", 1)[1] for line in manifest.read_text().splitlines()
            ]
            self.assertIn(
                "usr/local/libexec/coop-due-confirmation-live/verify-live", artifacts
            )
            self.assertGreaterEqual(len(artifacts), 9)
            for relative in artifacts:
                artifact = root / relative
                original = artifact.read_bytes()
                artifact.write_bytes(original + b"# mutation\n")
                result = subprocess.run(
                    [str(verifier), str(root)], cwd=ROOT, check=False
                )
                self.assertNotEqual(result.returncode, 0, relative)
                artifact.write_bytes(original)
            subprocess.run([str(verifier), str(root)], cwd=ROOT, check=True)
            runtime_manifest = (
                root / "etc/coop-due-confirmation-live/runtime-inputs.sha256"
            )
            self.assertEqual(
                (runtime_manifest.stat().st_uid, runtime_manifest.stat().st_gid),
                expected_owner,
            )
            self.assertEqual(stat.S_IMODE(runtime_manifest.stat().st_mode), 0o600)
            self.assertIn(
                "etc/coop-due-confirmation-live/image.env",
                runtime_manifest.read_text(),
            )
            for line in runtime_manifest.read_text().splitlines():
                relative = line.split("  ", 1)[1]
                artifact = root / relative
                original = artifact.read_bytes()
                artifact.write_bytes(original + b"# runtime mutation\n")
                self.assertNotEqual(
                    subprocess.run([str(verifier), str(root)], check=False).returncode,
                    0,
                    relative,
                )
                artifact.write_bytes(original)

    def test_live_install_permissions_and_numeric_owners_are_exact(self) -> None:
        if os.geteuid() != 0:
            self.skipTest("numeric production ownership requires root")
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "root"
            root.mkdir()
            mapping = base / "mapping.json"
            provider = base / "provider.env"
            mapping.write_text('{"schema_version":4,"cases":[]}\n')
            provider.write_text(self._valid_provider_text())
            subprocess.run(
                self._live_install_command(root, mapping, provider),
                cwd=ROOT,
                check=True,
            )
            config = root / "etc/coop-due-confirmation-live"
            runtime = root / "var/lib/coop-due-confirmation-live"
            state = runtime / "state"
            self.assertEqual(
                (
                    config.stat().st_uid,
                    config.stat().st_gid,
                    stat.S_IMODE(config.stat().st_mode),
                ),
                (0, 0, 0o700),
            )
            self.assertEqual(
                (
                    runtime.stat().st_uid,
                    runtime.stat().st_gid,
                    stat.S_IMODE(runtime.stat().st_mode),
                ),
                (0, 0, 0o700),
            )
            self.assertEqual(
                (
                    state.stat().st_uid,
                    state.stat().st_gid,
                    stat.S_IMODE(state.stat().st_mode),
                ),
                (10001, 10001, 0o700),
            )
            self.assertEqual(
                stat.S_IMODE((config / "case-mapping.json").stat().st_mode), 0o600
            )
            verifier = (
                root
                / "usr/local/libexec/coop-due-confirmation-live/verify-installation"
            )
            for path, mode in (
                (config, 0o755),
                (runtime, 0o755),
                (state, 0o755),
                (config / "case-mapping.json", 0o644),
            ):
                old_mode = stat.S_IMODE(path.stat().st_mode)
                path.chmod(mode)
                self.assertNotEqual(
                    subprocess.run([str(verifier), str(root)], check=False).returncode,
                    0,
                )
                path.chmod(old_mode)
            for path, expected_owner in (
                (config, (0, 0)),
                (runtime, (0, 0)),
                (config / "case-mapping.json", (0, 0)),
                (state, (10001, 10001)),
            ):
                os.chown(path, 1234, 1234)
                self.assertNotEqual(
                    subprocess.run([str(verifier), str(root)], check=False).returncode,
                    0,
                )
                os.chown(path, *expected_owner)

    def test_expect_enabled_has_strict_scheduler_and_service_state_contract(
        self,
    ) -> None:
        verifier = (DEPLOY / "verify-live.sh").read_text()
        self.assertIn("--expect-enabled", verifier)
        self.assertIn("UnitFileState", verifier)
        self.assertIn("ActiveState", verifier)
        self.assertIn("SubState", verifier)
        self.assertIn("Result", verifier)
        runbook = (DEPLOY / "README-live.md").read_text()
        enable = "systemctl enable --now due-confirmation-live.timer"
        self.assertLess(
            runbook.index(enable), runbook.index("verify-live --expect-enabled")
        )

    def test_expect_enabled_rejects_each_scheduler_and_service_state_drift(
        self,
    ) -> None:
        verifier = DEPLOY / "verify-live-unit-state"
        valid = [
            "enabled",
            "loaded",
            "enabled",
            "active",
            "waiting",
            "success",
            "loaded",
            "inactive",
            "dead",
            "success",
        ]
        self.assertEqual(
            subprocess.run([str(verifier), *valid], check=False).returncode, 0
        )
        drifts = {
            1: "not-found",
            2: "disabled",
            3: "inactive",
            4: "elapsed",
            5: "failed",
            6: "not-found",
            7: "active",
            8: "running",
            9: "failed",
        }
        for index, drift in drifts.items():
            arguments = valid.copy()
            arguments[index] = drift
            self.assertNotEqual(
                subprocess.run([str(verifier), *arguments], check=False).returncode,
                0,
                (index, drift),
            )

    def test_live_validation_checks_ownership_activation_and_disabled_timer(
        self,
    ) -> None:
        verifier = "\n".join(
            (DEPLOY / name).read_text()
            for name in (
                "verify-live.sh",
                "verify-installation",
                "validate-live-activation",
                "verify-live-unit-state",
            )
        )
        self.assertIn("%u:%g %a", verifier)
        self.assertIn("expected_uid=0", verifier)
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
        runner = (DEPLOY / "run-live").read_text()
        self.assertIn('"$mode" "$config" "$runtime"', runner)

    def test_ci_checks_every_live_shell_and_unit_artifact(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        unit_verifier = (DEPLOY / "verify-units.sh").read_text()
        self.assertIn("run-live", workflow)
        self.assertIn("run-live", unit_verifier)
        for artifact in (
            "validate-live-activation",
            "validate-provider-env",
            "verify-installation",
            "verify-live-unit-state",
            "prepare-runtime-snapshot",
            "verify-runtime-snapshot",
            "cleanup-runtime-snapshot",
            "test-live-unit-lifecycle",
            "update-release-manifest",
        ):
            self.assertIn(artifact, workflow)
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
        for name in (
            "run-fixture-shadow",
            "run-live",
            "validate-live-activation",
            "validate-provider-env",
            "verify-installation",
            "verify-live-unit-state",
            "prepare-runtime-snapshot",
            "verify-runtime-snapshot",
            "cleanup-runtime-snapshot",
            "test-live-unit-lifecycle",
            "update-release-manifest",
        ):
            self.assertTrue(os.access(DEPLOY / name, os.X_OK), name)


if __name__ == "__main__":
    unittest.main()
