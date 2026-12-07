from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import stat
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "infrastructure" / "due-confirmation-systemd"
GATE = DEPLOY / "root-systemd-probe-gate"
HEX_A = "a" * 40
HEX_B = "b" * 40
HEX_C = "c" * 40


def load_gate():
    loader = importlib.machinery.SourceFileLoader("root_systemd_probe_gate", str(GATE))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class RootSystemdProbeGateTests(unittest.TestCase):
    def test_request_is_exactly_three_lowercase_git_object_ids(self) -> None:
        gate = load_gate()
        canonical = f"commit={HEX_A}\ntree={HEX_B}\nmanifest={HEX_C}\n".encode("ascii")
        self.assertEqual(
            gate.parse_request(canonical),
            {"commit": HEX_A, "tree": HEX_B, "manifest": HEX_C},
        )
        invalid = (
            canonical.rstrip(b"\n"),
            canonical + b"extra=x\n",
            canonical.replace(b"commit=", b"tree=", 1),
            canonical.replace(b"a", b"A", 1),
            canonical.replace(b"a" * 40, b"a" * 39, 1),
            canonical.replace(b"manifest=", b"path=", 1),
            canonical + b"\x00",
        )
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                gate.parse_request(value)

    def test_policy_is_exact_and_cannot_delegate_paths_or_commands(self) -> None:
        gate = load_gate()
        artifacts = {path: "d" * 64 for path in gate.REQUIRED_ARTIFACTS}
        policy = {
            "schema": 1,
            "caller_uid": 992,
            "commit": HEX_A,
            "tree": HEX_B,
            "manifest": HEX_C,
            "artifacts": artifacts,
        }
        self.assertEqual(gate.validate_policy(policy), policy)
        for key, value in (
            ("command", "/bin/sh"),
            ("path", "/tmp/payload"),
            ("unit", "attacker.service"),
            ("arguments", ["--anything"]),
        ):
            mutated = dict(policy)
            mutated[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                gate.validate_policy(mutated)
        missing = dict(policy)
        missing["artifacts"] = dict(artifacts)
        missing["artifacts"].pop(next(iter(gate.REQUIRED_ARTIFACTS)))
        with self.assertRaises(ValueError):
            gate.validate_policy(missing)

    def test_attested_read_rejects_symlink_and_writable_file(self) -> None:
        gate = load_gate()
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            trusted = base / "trusted"
            trusted.write_bytes(b"trusted\n")
            trusted.chmod(0o444)
            self.assertEqual(
                gate.read_attested_file(
                    trusted,
                    os.geteuid(),
                    "trusted",
                    expected_gid=os.getegid(),
                ),
                b"trusted\n",
            )
            trusted.chmod(0o644)
            with self.assertRaises(PermissionError):
                gate.read_attested_file(trusted, os.geteuid(), "trusted")
            trusted.chmod(0o444)
            link = base / "link"
            link.symlink_to(trusted)
            with self.assertRaises(OSError):
                gate.read_attested_file(link, os.geteuid(), "trusted")

    def test_attested_descriptor_pins_bytes_across_path_replacement(self) -> None:
        gate = load_gate()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "payload"
            replacement = Path(directory) / "replacement"
            path.write_bytes(b"reviewed\n")
            path.chmod(0o444)
            descriptor, data = gate.open_attested_file(
                path,
                os.geteuid(),
                "payload",
                expected_gid=os.getegid(),
            )
            try:
                replacement.write_bytes(b"attacker\n")
                replacement.chmod(0o444)
                replacement.replace(path)
                os.lseek(descriptor, 0, os.SEEK_SET)
                self.assertEqual(data, b"reviewed\n")
                self.assertEqual(os.read(descriptor, 64), b"reviewed\n")
            finally:
                os.close(descriptor)

    def test_probe_command_executes_only_pinned_artifact_descriptors(self) -> None:
        gate = load_gate()
        descriptors = {
            name: index for index, name in enumerate(gate.REQUIRED_ARTIFACTS, start=10)
        }
        command, inherited = gate.build_probe_command(descriptors)
        self.assertEqual(
            command,
            [
                "/usr/bin/timeout",
                "--signal=TERM",
                "--kill-after=5",
                "60",
                "/usr/bin/bash",
                "/proc/self/fd/11",
                "/proc/self/fd/12",
                "/proc/self/fd/13",
                "/proc/self/fd/14",
            ],
        )
        self.assertEqual(inherited, (11, 12, 13, 14))
        self.assertNotIn(str(gate.PROBE), command)

    def test_repository_contract_has_exact_no_argument_sudo_bridge(self) -> None:
        sudoers = (DEPLOY / "root-systemd-probe.sudoers").read_text()
        self.assertEqual(
            sudoers,
            'gha-coop ALL=(root) NOPASSWD: /usr/local/libexec/coop-due-confirmation-probe/gate ""\n',
        )
        self.assertNotIn("*", sudoers)
        self.assertNotIn("SETENV", sudoers)
        gate_text = GATE.read_text()
        self.assertIn("len(sys.argv) != 1", gate_text)
        self.assertNotIn("shell=True", gate_text)
        self.assertNotIn("os.system", gate_text)
        self.assertNotIn("/bin/sh", gate_text)

    def test_self_hosted_ci_invokes_exact_checkout_bound_root_gate(self) -> None:
        workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
        expected = """      - name: Run exact root systemd lifecycle gate
        run: |
          set -Eeuo pipefail
          commit="$(git rev-parse --verify 'HEAD^{commit}')"
          tree="$(git rev-parse --verify 'HEAD^{tree}')"
          manifest="$(git rev-parse --verify 'HEAD:infrastructure/due-confirmation-systemd/expected-root-systemd-probe.sha256')"
          [[ "$commit" =~ ^[0-9a-f]{40}$ ]]
          [[ "$tree" =~ ^[0-9a-f]{40}$ ]]
          [[ "$manifest" =~ ^[0-9a-f]{40}$ ]]
          [[ "$(git cat-file -t "$manifest")" == blob ]]
          printf 'commit=%s\\ntree=%s\\nmanifest=%s\\n' "$commit" "$tree" "$manifest" \\
            | sudo -n /usr/local/libexec/coop-due-confirmation-probe/gate
          printf 'ROOT_SYSTEMD_LIFECYCLE_PASS\\n'
"""
        self.assertEqual(workflow.count(expected), 1)
        self.assertEqual(
            workflow.count(
                "sudo -n /usr/local/libexec/coop-due-confirmation-probe/gate"
            ),
            1,
        )
        checkout = workflow.index("- uses: actions/checkout@")
        gate = workflow.index(expected)
        self.assertLess(checkout, gate)
        quality = workflow.split("  quality:\n", 1)[1]
        self.assertIn(
            "runs-on: [self-hosted, linux, x64, repo-coop-video-planning-dashboard]",
            quality,
        )

    def test_exact_sha_negative_matrix_is_a_root_owned_install_artifact(self) -> None:
        gate = load_gate()
        destination = (
            "/usr/local/libexec/coop-due-confirmation-probe/test-negative-escape-matrix"
        )
        self.assertIn(destination, gate.REQUIRED_ARTIFACTS)
        harness = DEPLOY / "test-negative-escape-matrix"
        self.assertTrue(harness.is_file())
        self.assertEqual(stat.S_IMODE(harness.stat().st_mode), 0o755)
        text = harness.read_text()
        self.assertIn("len(sys.argv) != 1", text)
        self.assertIn("evidence-", text)
        self.assertNotIn("shell=True", text)
        self.assertNotIn("os.system", text)

    def test_root_probe_manifest_is_committed_current_and_exact(self) -> None:
        gate = load_gate()
        manifest = DEPLOY / "expected-root-systemd-probe.sha256"
        updater = DEPLOY / "update-root-systemd-probe-manifest"
        self.assertTrue(manifest.is_file())
        self.assertEqual(
            os.spawnv(os.P_WAIT, str(updater), [str(updater), "--check"]), 0
        )
        destinations = [
            line.split("  ", 1)[1] for line in manifest.read_text().splitlines()
        ]
        self.assertEqual(
            destinations,
            [*gate.REQUIRED_ARTIFACTS, "/etc/sudoers.d/coop-due-confirmation-probe"],
        )

    def test_root_artifacts_are_executable_only_after_platform_install(self) -> None:
        expected_modes = {
            "root-systemd-probe-gate": 0o755,
            "test-live-unit-lifecycle": 0o755,
            "cleanup-runtime-snapshot": 0o755,
            "test-negative-escape-matrix": 0o755,
            "root-systemd-probe.sudoers": 0o440,
        }
        for name, mode in expected_modes.items():
            path = DEPLOY / name
            self.assertTrue(path.is_file(), name)
            if name != "root-systemd-probe.sudoers":
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode, name)


if __name__ == "__main__":
    unittest.main()
