from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "infrastructure" / "gmail-vikunja-systemd"
SHA = "1" * 40
IMAGE_ID = "sha256:" + "2" * 64
SERVICE_USER = "coop-gmail-vikunja"


def read(name: str) -> str:
    return (DEPLOY / name).read_text(encoding="utf-8")


def assert_two_stage_attestation(
    testcase: unittest.TestCase,
    *,
    updater_source: str,
    updater_bytes: bytes,
    updater_digest_line: str,
    payload_manifest: str,
    readme: str,
) -> None:
    """Fail if the README two-stage claim no longer matches the updater source."""
    payload = _bash_array(updater_source, "files")
    testcase.assertGreaterEqual(len(payload), 1)
    testcase.assertNotIn("update-release-manifest", payload)
    testcase.assertNotIn("expected-release.sha256", payload)
    testcase.assertNotIn("expected-release-updater.sha256", payload)
    updater_digest, updater_name = updater_digest_line.strip().split(maxsplit=1)
    testcase.assertEqual(updater_name.strip(), "update-release-manifest")
    testcase.assertEqual(
        hashlib.sha256(updater_bytes).hexdigest(),
        updater_digest,
    )
    payload_names = {
        line.split(maxsplit=1)[1].strip()
        for line in payload_manifest.splitlines()
        if line.strip()
    }
    testcase.assertEqual(payload_names, payload)
    # Line-number citations drift; the claim must describe the files= exclusion.
    testcase.assertNotRegex(readme, r"Zeilen\s+\d+")
    testcase.assertNotRegex(readme, r"(?i)\blines?\s+\d+")
    testcase.assertIn(
        "Die `files`-Liste im Skript `update-release-manifest` schließt "
        "`update-release-manifest` selbst aus",
        readme,
    )
    testcase.assertIn(
        "dessen Digest steht ausschließlich in `expected-release-updater.sha256`",
        readme,
    )
    testcase.assertNotIn(
        "`expected-release.sha256` hasht jede ausgelieferte Datei, inklusive "
        "`install`, `verify-units` und `update-release-manifest`",
        readme,
    )
    testcase.assertRegex(
        readme,
        r"update-release-manifest[\s\S]{0,240}expected-release-updater\.sha256",
    )


def _bash_array(source: str, name: str) -> set[str]:
    """Extract a bash array assignment, ignoring comments and string quotes.

    A naive split() would treat a comment inside the parentheses as a member.
    Drift checks must see the tokens the script actually expands.
    """
    match = re.search(
        rf"(?m)^{re.escape(name)}=\((.*?)\)\s*$",
        source,
        re.DOTALL,
    )
    if match is None:
        raise AssertionError(f"{name}=() array not found")
    body = match.group(1)
    tokens: list[str] = []
    index = 0
    while index < len(body):
        char = body[index]
        if char in " \t\r\n":
            index += 1
            continue
        if char == "#":
            newline = body.find("\n", index)
            index = len(body) if newline < 0 else newline + 1
            continue
        if char in "\"'":
            end = body.find(char, index + 1)
            if end < 0:
                raise AssertionError(f"unterminated quote in {name}=()")
            tokens.append(body[index + 1 : end])
            index = end + 1
            continue
        end = index
        while end < len(body) and body[end] not in " \t\r\n#)\"'":
            end += 1
        tokens.append(body[index:end])
        index = end
    return set(tokens)


class GmailVikunjaSystemdContractTests(unittest.TestCase):
    def test_service_runs_as_dedicated_non_root_user_with_resource_limits(self) -> None:
        service = read("coop-gmail-vikunja.service")
        for required in (
            f"User={SERVICE_USER}",
            f"Group={SERVICE_USER}",
            "SupplementaryGroups=docker",
            "Environment=DOCKER_CONFIG=/run/coop-gmail-vikunja/docker-config",
            "MemoryHigh=768M",
            "MemoryMax=1G",
            "TasksMax=64",
        ):
            self.assertIn(required, service)
        self.assertNotIn("User=root", service)
        self.assertNotIn("Group=root", service)

    def test_service_is_marker_gated_and_hardened(self) -> None:
        service = read("coop-gmail-vikunja.service")
        for required in (
            "ConditionPathExists=/etc/coop-gmail-vikunja/armed",
            "ConditionPathExists=!/etc/coop-gmail-vikunja/restore-quarantine",
            "ExecStart=/usr/local/libexec/coop-gmail-vikunja/run live",
            "NoNewPrivileges=yes",
            "ProtectSystem=strict",
            "ProtectHome=yes",
            "PrivateTmp=yes",
            "PrivateDevices=yes",
            "ProtectKernelTunables=yes",
            "ProtectKernelModules=yes",
            "ProtectControlGroups=yes",
            "CapabilityBoundingSet=",
            "AmbientCapabilities=",
            "RestrictAddressFamilies=AF_UNIX AF_NETLINK",
            "SystemCallFilter=@system-service",
            "ReadOnlyPaths=/etc/coop-gmail-vikunja",
            "SuccessExitStatus=3",
            "TimeoutStartSec=10min",
        ):
            self.assertIn(required, service)
        self.assertNotIn("SuccessExitStatus=2", service)
        self.assertNotIn("SuccessExitStatus=4", service)
        self.assertNotIn("TimeoutStartSec=30min", service)
        # Lock contention (exit 3) must stay below the 15min timer period.
        timer = read("coop-gmail-vikunja.timer")
        self.assertIn("OnUnitActiveSec=15min", timer)
        self.assertIn("OnBootSec=2min", timer)
        # No root pre-validation step may run outside the unit's sandbox.
        self.assertNotIn("ExecStartPre", service)
        self.assertNotIn("ExecStartPre=!", service)

    def test_service_receives_protected_state_as_credentials(self) -> None:
        service = read("coop-gmail-vikunja.service")
        runner = read("run")
        for name in ("runtime.env", "network.env", "image.env", "activation", "armed"):
            self.assertIn(
                f"LoadCredential={name}:/etc/coop-gmail-vikunja/{name}", service
            )
        # The service user attests the credential copies itself; there is no
        # privileged pre-validation that could read the 0600 source files.
        self.assertIn("CREDENTIALS_DIRECTORY", runner)
        self.assertIn("validator_args+=(--credential)", runner)
        self.assertIn('"${validator_args[@]}" "$env_file"', runner)
        self.assertIn(
            '"$libexec/validate-network-bindings" "$env_file" "$network_file"', runner
        )
        self.assertIn('--env-file "$env_file"', runner)
        # Secrets must never be assembled as argv entries.
        self.assertNotIn('--env "$line"', runner)
        self.assertNotIn("env_args", runner)
        for secret in ("DATABASE_URL", "VIKUNJA_TOKEN", "VIKUNJA_URL"):
            self.assertNotIn(f'--env "{secret}', runner)

    def test_timer_never_catches_up_and_installer_leaves_it_dormant(self) -> None:
        timer = read("coop-gmail-vikunja.timer")
        installer = read("install")
        self.assertIn("Persistent=false", timer)
        self.assertIn("OnUnitActiveSec=15min", timer)
        self.assertNotIn("enable --now coop-gmail-vikunja.timer", installer)
        self.assertNotIn("start coop-gmail-vikunja.timer", installer)
        self.assertIn("disable --now coop-gmail-vikunja.timer", installer)
        self.assertIn("restore-quarantine", installer)

    def test_runner_uses_exact_image_and_container_guards(self) -> None:
        runner = read("run")
        for required in (
            "docker image inspect",
            "org.opencontainers.image.revision",
            "/app/image-source-revision",
            "--network coop-gmail-vikunja-egress",
            "--read-only",
            "--user 10001:10001",
            "--cap-drop ALL",
            "no-new-privileges",
            "--pids-limit 128",
            "--log-driver journald",
            'module="app.gmail_vikunja_sync.worker"',
            'python -m "$module"',
            "GMAIL_VIKUNJA_MODE=$worker_mode",
            "GMAIL_VIKUNJA_ARMED=$armed",
            "flock -n 9 || exit 3",
        ):
            self.assertIn(required, runner)
        for forbidden in (
            "--network host",
            "GMAIL_CLIENT_SECRET",
            "GMAIL_REFRESH_TOKEN",
            "DISCORD_TOKEN",
            "CALENDAR",
            "0.0.0.0",
        ):
            self.assertNotIn(forbidden, runner)

    def test_runtime_environment_is_exact_allowlist(self) -> None:
        validator = DEPLOY / "validate-runtime-env"
        allowed = {
            "DATABASE_URL": "postgresql+psycopg://user:pass@127.0.0.1:5432/coop",
            "VIKUNJA_URL": "https://127.0.0.1:3457",
            "VIKUNJA_URL_SHA256": "a" * 64,
            "VIKUNJA_TOKEN": "secret-placeholder",
            "VIKUNJA_BOT_USER_ID": "2",
            "VIKUNJA_BOT_USERNAME_SHA256": "b" * 64,
            "VIKUNJA_PROJECT_ID": "3",
            "VIKUNJA_VIEW_ID": "16",
            "VIKUNJA_DEFAULT_BUCKET_ID": "17",
            "VIKUNJA_REVIEW_LABEL_ID": "1",
            "VIKUNJA_INSTANCE_KEY": "zionhermes-vikunja",
            "GMAIL_VIKUNJA_SOURCE_ID": "11111111-1111-1111-1111-111111111111",
        }
        with tempfile.TemporaryDirectory() as directory:
            env = Path(directory) / "runtime.env"
            env.write_text(
                "".join(f"{key}={value}\n" for key, value in allowed.items())
            )
            env.chmod(0o600)
            self.assertEqual(
                subprocess.run([str(validator), str(env)], check=False).returncode, 0
            )
            for invalid in (
                "PYTHONPATH=/state",
                "LD_PRELOAD=/state/evil.so",
                "SSL_CERT_FILE=/state/ca.pem",
                "HTTPS_PROXY=http://proxy.invalid",
                "GMAIL_REFRESH_TOKEN=forbidden",
                "DISCORD_TOKEN=forbidden",
                "GMAIL_VIKUNJA_ARMED=true",
                "UNKNOWN=value",
            ):
                env.write_text(
                    "".join(f"{key}={value}\n" for key, value in allowed.items())
                    + invalid
                    + "\n"
                )
                self.assertNotEqual(
                    subprocess.run([str(validator), str(env)], check=False).returncode,
                    0,
                    invalid,
                )
            env.write_text(
                "".join(f"{key}={value}\n" for key, value in allowed.items())
            )
            env.chmod(0o644)
            self.assertNotEqual(
                subprocess.run([str(validator), str(env)], check=False).returncode, 0
            )
            env.chmod(0o400)
            self.assertEqual(
                subprocess.run(
                    [str(validator), "--credential", str(env)], check=False
                ).returncode,
                0,
            )
            self.assertNotEqual(
                subprocess.run([str(validator), str(env)], check=False).returncode, 0
            )

    def test_activation_is_byte_exact_and_quarantine_blocks_live(self) -> None:
        validator = DEPLOY / "validate-activation"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            activation = root / "activation"
            armed = root / "armed"
            quarantine = root / "restore-quarantine"
            armed.write_text("armed\n")
            activation.write_text(
                f"GMAIL_VIKUNJA_ARMED=true\nKILL_SWITCH=false\nAPPROVED_SHA={SHA}\n"
            )
            armed.chmod(0o600)
            activation.chmod(0o600)
            self.assertEqual(
                subprocess.run(
                    [str(validator), str(activation), str(armed), str(quarantine), SHA],
                    check=False,
                ).returncode,
                0,
            )
            quarantine.write_text("quarantined\n")
            self.assertNotEqual(
                subprocess.run(
                    [str(validator), str(activation), str(armed), str(quarantine), SHA],
                    check=False,
                ).returncode,
                0,
            )
            quarantine.unlink()
            activation.write_text(
                f"GMAIL_VIKUNJA_ARMED=true\nKILL_SWITCH=false\nAPPROVED_SHA={SHA}\n\n"
            )
            self.assertNotEqual(
                subprocess.run(
                    [str(validator), str(activation), str(armed), str(quarantine), SHA],
                    check=False,
                ).returncode,
                0,
            )
            activation.write_text(
                f"GMAIL_VIKUNJA_ARMED=true\nKILL_SWITCH=false\nAPPROVED_SHA={SHA}\n"
            )
            activation.chmod(0o400)
            armed.chmod(0o400)
            self.assertEqual(
                subprocess.run(
                    [
                        str(validator),
                        "--credential",
                        str(activation),
                        str(armed),
                        str(quarantine),
                        SHA,
                    ],
                    check=False,
                ).returncode,
                0,
            )
            self.assertNotEqual(
                subprocess.run(
                    [str(validator), str(activation), str(armed), str(quarantine), SHA],
                    check=False,
                ).returncode,
                0,
            )

    def test_restore_requires_host_quarantine_before_kubernetes_restore(self) -> None:
        restore = (ROOT / "scripts" / "restore-postgres.sh").read_text()
        quarantine = restore.index('"$HOST_GMAIL_VIKUNJA_QUARANTINE" set')
        first_kubectl_write = restore.index("kubectl -n flux-system patch")
        self.assertLess(quarantine, first_kubectl_write)
        self.assertIn('"$HOST_GMAIL_VIKUNJA_VERIFY" disarmed', restore)
        self.assertIn(
            "COOP_RESTORE_HOST_GMAIL_VIKUNJA_CONFIG:-/etc/coop-gmail-vikunja",
            restore,
        )
        self.assertIn(
            "COOP_RESTORE_HOST_GMAIL_VIKUNJA_QUARANTINE:-/usr/local/libexec/coop-gmail-vikunja/quarantine",
            restore,
        )
        self.assertIn(
            "COOP_RESTORE_HOST_GMAIL_VIKUNJA_VERIFY:-/usr/local/libexec/coop-gmail-vikunja/verify",
            restore,
        )

    def test_firewall_service_reapplies_least_privilege_rules_before_worker(
        self,
    ) -> None:
        service = read("coop-gmail-vikunja.service")
        firewall_unit = read("coop-gmail-vikunja-firewall.service")
        firewall = read("install-egress-firewall")
        self.assertIn(
            "Requires=docker.service coop-gmail-vikunja-firewall.service", service
        )
        self.assertIn("Before=coop-gmail-vikunja.service", firewall_unit)
        self.assertIn("CapabilityBoundingSet=CAP_NET_ADMIN", firewall_unit)
        self.assertIn("ipt -F COOP_GMAIL_VIKUNJA", firewall)
        self.assertIn("-j DROP", firewall)
        self.assertIn("iptables -w 5", firewall)
        self.assertNotIn("0.0.0.0/0 -j ACCEPT", firewall)

    def test_network_binding_validator_rejects_hostname_and_tuple_drift(self) -> None:
        validator = DEPLOY / "validate-network-bindings"
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory) / "runtime.env"
            network = Path(directory) / "network.env"
            network.write_text(
                "DB_IP=192.0.2.10\nDB_PORT=5432\nVIKUNJA_IP=192.0.2.11\nVIKUNJA_PORT=443\n"
            )
            runtime.write_text(
                "DATABASE_URL=postgresql+psycopg://user:secret@192.0.2.10:5432/coop\n"
                "VIKUNJA_URL=https://192.0.2.11:443\n"
            )
            self.assertEqual(
                subprocess.run(
                    [str(validator), str(runtime), str(network)], check=False
                ).returncode,
                0,
            )
            runtime.write_text(
                "DATABASE_URL=postgresql+psycopg://user:secret@db.internal:5432/coop\n"
                "VIKUNJA_URL=https://192.0.2.11:443\n"
            )
            self.assertNotEqual(
                subprocess.run(
                    [str(validator), str(runtime), str(network)], check=False
                ).returncode,
                0,
            )
            runtime.write_text(
                "DATABASE_URL=postgresql+psycopg://user:secret@192.0.2.10:5432/coop\n"
                "VIKUNJA_URL=https://192.0.2.12:443\n"
            )
            self.assertNotEqual(
                subprocess.run(
                    [str(validator), str(runtime), str(network)], check=False
                ).returncode,
                0,
            )
            # IPv4-only plus non-loopback/non-link-local is enforced centrally,
            # for the network tuple as well as for the runtime URLs.
            for db_ip, vikunja_ip in (
                ("169.254.10.10", "192.0.2.11"),
                ("0.0.0.0", "192.0.2.11"),
                ("::1", "192.0.2.11"),
                ("fd00::10", "192.0.2.11"),
                ("192.0.2.10", "169.254.1.1"),
                ("192.0.2.10", "::1"),
            ):
                network.write_text(
                    f"DB_IP={db_ip}\nDB_PORT=5432\n"
                    f"VIKUNJA_IP={vikunja_ip}\nVIKUNJA_PORT=443\n"
                )
                runtime.write_text(
                    f"DATABASE_URL=postgresql+psycopg://user:secret@{db_ip}:5432/coop\n"
                    f"VIKUNJA_URL=https://{vikunja_ip}:443\n"
                )
                self.assertNotEqual(
                    subprocess.run(
                        [str(validator), str(runtime), str(network)], check=False
                    ).returncode,
                    0,
                    f"{db_ip} -> {vikunja_ip}",
                )
            # Only the live host pins are exempt: the Vikunja proxy unit name and
            # the Coop DB container IP. Every other loopback stays forbidden.
            network.write_text(
                "DB_IP=172.18.0.2\nDB_PORT=5432\n"
                "VIKUNJA_IP=127.0.0.1\nVIKUNJA_PORT=3456\n"
                "VIKUNJA_PROXY_UNIT=vikunja-loopback-proxy.service\n"
            )
            runtime.write_text(
                "DATABASE_URL=postgresql+psycopg://user:secret@172.18.0.2:5432/coop\n"
                "VIKUNJA_URL=http://127.0.0.1:3456\n"
            )
            self.assertEqual(
                subprocess.run(
                    [str(validator), str(runtime), str(network)], check=False
                ).returncode,
                0,
            )
            runtime.write_text(
                "DATABASE_URL=postgresql+psycopg://user:secret@172.18.0.2:5432/coop\n"
                "VIKUNJA_URL=https://127.0.0.1:3456\n"
            )
            self.assertNotEqual(
                subprocess.run(
                    [str(validator), str(runtime), str(network)], check=False
                ).returncode,
                0,
            )
            for drifted in (
                "DB_IP=127.0.0.1\nDB_PORT=5432\nVIKUNJA_IP=127.0.0.1\nVIKUNJA_PORT=3456\n"
                "VIKUNJA_PROXY_UNIT=vikunja-loopback-proxy.service\n",
                "DB_IP=172.18.0.3\nDB_PORT=5432\nVIKUNJA_IP=127.0.0.1\nVIKUNJA_PORT=3456\n"
                "VIKUNJA_PROXY_UNIT=vikunja-loopback-proxy.service\n",
                "DB_IP=172.18.0.2\nDB_PORT=5432\nVIKUNJA_IP=127.0.0.2\nVIKUNJA_PORT=3456\n"
                "VIKUNJA_PROXY_UNIT=vikunja-loopback-proxy.service\n",
                "DB_IP=172.18.0.2\nDB_PORT=5432\nVIKUNJA_IP=127.0.0.1\nVIKUNJA_PORT=3456\n"
                "VIKUNJA_PROXY_UNIT=other.service\n",
                "DB_IP=172.18.0.2\nDB_PORT=5432\nVIKUNJA_IP=127.0.0.1\nVIKUNJA_PORT=3456\n",
            ):
                network.write_text(drifted)
                runtime.write_text(
                    "DATABASE_URL=postgresql+psycopg://user:secret@172.18.0.2:5432/coop\n"
                    "VIKUNJA_URL=http://127.0.0.1:3456\n"
                )
                if drifted.startswith("DB_IP=127.0.0.1"):
                    runtime.write_text(
                        "DATABASE_URL=postgresql+psycopg://user:secret@127.0.0.1:5432/coop\n"
                        "VIKUNJA_URL=http://127.0.0.1:3456\n"
                    )
                if "172.18.0.3" in drifted:
                    runtime.write_text(
                        "DATABASE_URL=postgresql+psycopg://user:secret@172.18.0.3:5432/coop\n"
                        "VIKUNJA_URL=http://127.0.0.1:3456\n"
                    )
                if "127.0.0.2" in drifted:
                    runtime.write_text(
                        "DATABASE_URL=postgresql+psycopg://user:secret@172.18.0.2:5432/coop\n"
                        "VIKUNJA_URL=http://127.0.0.2:3456\n"
                    )
                self.assertNotEqual(
                    subprocess.run(
                        [str(validator), str(runtime), str(network)], check=False
                    ).returncode,
                    0,
                    drifted,
                )

    def test_firewall_accepts_only_the_pinned_host_exception(self) -> None:
        firewall = read("install-egress-firewall")
        self.assertIn("-d 127.0.0.1", firewall)
        self.assertIn("--dport 3456", firewall)
        self.assertIn("-d 172.18.0.2", firewall)
        self.assertIn("--dport 5432", firewall)
        self.assertIn("-j DROP", firewall)
        self.assertLess(firewall.index("-d 127.0.0.1"), firewall.index("-j DROP"))
        self.assertLess(firewall.index("-d 172.18.0.2"), firewall.index("-j DROP"))

    def test_install_provisions_service_user_and_protected_state(self) -> None:
        installer = read("install")
        for required in (
            "umask 0077",
            "getent group docker",
            'groupadd --system "$runtime_user"',
            "useradd --system",
            "--shell /usr/sbin/nologin",
            'usermod -aG docker "$runtime_user"',
            "--root",
            'git -C "$base" rev-parse HEAD',
            'git -C "$base" diff --quiet --exit-code',
            "validate-network-bindings",
            "sha256sum --check --strict expected-release.sha256",
            "attest",
            "Stage -> verify -> activate",
            "write_state",
            'mv -f -- "$tmp" "$target"',
            "restore-quarantine",
            "systemd-analyze verify",
        ):
            self.assertIn(required, installer)
        # Host-only privileged work must be gated on the canonical root.
        self.assertIn('if [[ "$host_install" == true ]]', installer)
        self.assertNotIn("PY\nimport ipaddress", installer)

    def test_rollback_attests_the_bundle_before_executing_it(self) -> None:
        rollback = read("rollback")
        self.assertIn("sha256sum --check --strict expected-release.sha256", rollback)
        self.assertIn("rollback bundle failed hash attestation", rollback)
        self.assertLess(
            rollback.index("sha256sum --check --strict"),
            rollback.index('exec "$bundle/install"'),
        )
        self.assertIn("[[ $# -ge 2 ]]", rollback)

    def test_uninstall_warns_about_secret_material(self) -> None:
        uninstall = read("uninstall")
        self.assertIn("runtime.env (secret material)", uninstall)
        self.assertLess(
            uninstall.index("runtime.env (secret material)"),
            uninstall.index("rm -rf /etc/coop-gmail-vikunja"),
        )

    def test_release_manifest_matches_files_and_install_closure(self) -> None:
        manifest = DEPLOY / "expected-release.sha256"
        lines = [line for line in manifest.read_text().splitlines() if line.strip()]
        recorded: dict[str, str] = {}
        for line in lines:
            digest, name = line.split(maxsplit=1)
            recorded[name.strip()] = digest
        for name, digest in recorded.items():
            actual = hashlib.sha256((DEPLOY / name).read_bytes()).hexdigest()
            self.assertEqual(actual, digest, name)
        updater = read("update-release-manifest")
        listed = _bash_array(updater, "files")
        self.assertEqual(set(recorded), listed)
        self.assertNotIn("update-release-manifest", listed)
        updater_line = (DEPLOY / "expected-release-updater.sha256").read_text().strip()
        updater_digest, updater_name = updater_line.split(maxsplit=1)
        self.assertEqual(updater_name.strip(), "update-release-manifest")
        self.assertEqual(
            hashlib.sha256(
                (DEPLOY / "update-release-manifest").read_bytes()
            ).hexdigest(),
            updater_digest,
        )
        installer = read("install")
        installed = _bash_array(installer, "libexec_files")
        installed |= _bash_array(installer, "unit_files")
        installed |= {"README.md"}
        self.assertLessEqual(installed - {"update-release-manifest"}, listed)
        self.assertIn("install", installed)
        self.assertIn("verify-units", installed)
        self.assertIn("update-release-manifest", installed)
        # Every installed file must also be attested by the manifest check.
        self.assertIn('attest "$libexec_dir/$file"', installer)
        self.assertIn('attest "$unit_dir/$file"', installer)
        self.assertIn("expected-release-updater.sha256", installer)

    def test_readme_attestation_claim_matches_updater_source(self) -> None:
        """README two-stage claim must match the real files= array, not line numbers."""
        updater = read("update-release-manifest")
        updater_bytes = (DEPLOY / "update-release-manifest").read_bytes()
        assert_two_stage_attestation(
            self,
            updater_source=updater,
            updater_bytes=updater_bytes,
            updater_digest_line=(
                DEPLOY / "expected-release-updater.sha256"
            ).read_text(),
            payload_manifest=(DEPLOY / "expected-release.sha256").read_text(),
            readme=read("README.md"),
        )
        # A planted self-inclusion must fail this same check, not a nearby-string test.
        planted = updater.replace(
            "files=(\n  README.md\n",
            "files=(\n  update-release-manifest\n  README.md\n",
            1,
        )
        self.assertNotEqual(planted, updater)
        self.assertIn("update-release-manifest", _bash_array(planted, "files"))
        with self.assertRaises(AssertionError) as planted_failure:
            assert_two_stage_attestation(
                self,
                updater_source=planted,
                updater_bytes=planted.encode(),
                updater_digest_line=(
                    DEPLOY / "expected-release-updater.sha256"
                ).read_text(),
                payload_manifest=(DEPLOY / "expected-release.sha256").read_text(),
                readme=read("README.md"),
            )
        self.assertIn("update-release-manifest", str(planted_failure.exception))

    def test_deployment_path_has_no_gmail_calendar_or_discord_client(self) -> None:
        patterns = (
            "googleapis",
            "gmail.googleapis",
            "discord.com",
            "discordapp",
            "smtp",
            "GMAIL_CLIENT_SECRET",
            "GMAIL_REFRESH_TOKEN",
            "HTTPS_PROXY",
            "http_proxy",
        )
        for path in sorted(DEPLOY.iterdir()):
            if not path.is_file() or path.name == "README.md":
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for pattern in patterns:
                self.assertNotIn(pattern, text, f"{pattern} in {path.name}")
        health = (
            ROOT / "apps" / "api" / "app" / "gmail_vikunja_sync" / "health.py"
        ).read_text()
        for pattern in patterns:
            self.assertNotIn(pattern, health)

    def test_apply_firewall_emits_exact_rules(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "etc"
            config.mkdir()
            network = config / "network.env"
            network.write_text(
                "DB_IP=192.0.2.10\nDB_PORT=5432\nVIKUNJA_IP=192.0.2.11\nVIKUNJA_PORT=443\n"
            )
            network.chmod(0o600)
            binary = root / "bin"
            binary.mkdir()
            log = root / "iptables.log"
            stub = binary / "iptables"
            stub.write_text(
                "#!/usr/bin/env bash\n"
                f'printf "%s\\n" "$*" >> "{log}"\n'
                'for arg in "$@"; do [[ "$arg" == "-C" ]] && exit 1; done\n'
                "exit 0\n"
            )
            stub.chmod(0o755)
            environment = {
                "PATH": f"{binary}:{os.environ['PATH']}",
                "COOP_GMAIL_VIKUNJA_CONFIG": str(config),
            }
            result = subprocess.run(
                [str(DEPLOY / "install-egress-firewall")], env=environment, check=False
            )
            self.assertEqual(result.returncode, 0)
            calls = log.read_text()
            self.assertIn(
                "-w 5 -A COOP_GMAIL_VIKUNJA -s 172.30.66.0/29 -d 192.0.2.10 "
                "-p tcp --dport 5432 -j ACCEPT",
                calls,
            )
            self.assertIn(
                "-w 5 -A COOP_GMAIL_VIKUNJA -s 172.30.66.0/29 -d 192.0.2.11 "
                "-p tcp --dport 443 -j ACCEPT",
                calls,
            )
            self.assertIn("-w 5 -A COOP_GMAIL_VIKUNJA -s 172.30.66.0/29 -j DROP", calls)
            self.assertIn("-w 5 -I DOCKER-USER 1 -s 172.30.66.0/29", calls)
            self.assertNotIn("0.0.0.0/0", calls)

            network.write_text(
                "DB_IP=127.0.0.1\nDB_PORT=5432\nVIKUNJA_IP=192.0.2.11\nVIKUNJA_PORT=443\n"
            )
            network.chmod(0o600)
            log.write_text("")
            rejected = subprocess.run(
                [str(DEPLOY / "install-egress-firewall")], env=environment, check=False
            )
            self.assertNotEqual(rejected.returncode, 0)
            self.assertEqual(log.read_text(), "")

    @unittest.skipUnless(
        shutil.which("systemd-analyze"), "systemd-analyze not available"
    )
    def test_units_pass_systemd_analyze_verify(self) -> None:
        result = subprocess.run(
            [str(DEPLOY / "verify-units")], capture_output=True, text=True, check=False
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_firewall_unit_keeps_netfilter_address_families(self) -> None:
        # systemd-analyze verify accepts a unit that cannot open AF_INET.
        # Assert the effective directives the runtime actually needs.
        firewall = read("coop-gmail-vikunja-firewall.service")
        worker = read("coop-gmail-vikunja.service")
        self.assertIn(
            "RestrictAddressFamilies=AF_UNIX AF_NETLINK AF_INET AF_INET6",
            firewall,
        )
        self.assertRegex(firewall, r"(?m)^RestrictNamespaces=no$")
        self.assertNotRegex(firewall, r"(?m)^RestrictNamespaces=yes$")
        self.assertIn("CapabilityBoundingSet=CAP_NET_ADMIN", firewall)
        # The relaxation is firewall-unit only.
        self.assertIn("RestrictAddressFamilies=AF_UNIX AF_NETLINK\n", worker)
        self.assertRegex(worker, r"(?m)^RestrictNamespaces=yes$")
        self.assertNotIn("AF_INET", worker)


if __name__ == "__main__":
    unittest.main()
