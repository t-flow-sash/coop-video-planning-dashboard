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
            "TimeoutStartSec=30min",
        ):
            self.assertIn(required, service)
        self.assertNotIn("SuccessExitStatus=2", service)

    def test_service_receives_protected_state_as_credentials(self) -> None:
        service = read("coop-gmail-vikunja.service")
        runner = read("run")
        for name in ("runtime.env", "image.env", "activation", "armed"):
            self.assertIn(f"LoadCredential={name}:/etc/coop-gmail-vikunja/{name}", service)
        self.assertIn(
            "ExecStartPre=!/usr/local/libexec/coop-gmail-vikunja/validate-runtime-env "
            "/etc/coop-gmail-vikunja/runtime.env",
            service,
        )
        self.assertIn('--env-file "$env_file"', runner)
        self.assertIn('"$libexec/validate-runtime-env" "${validator_args[@]}" "$env_file"', runner)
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
            env.write_text("".join(f"{key}={value}\n" for key, value in allowed.items()))
            env.chmod(0o600)
            self.assertEqual(subprocess.run([str(validator), str(env)], check=False).returncode, 0)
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
                    "".join(f"{key}={value}\n" for key, value in allowed.items()) + invalid + "\n"
                )
                self.assertNotEqual(
                    subprocess.run([str(validator), str(env)], check=False).returncode,
                    0,
                    invalid,
                )
            env.write_text("".join(f"{key}={value}\n" for key, value in allowed.items()))
            env.chmod(0o644)
            self.assertNotEqual(
                subprocess.run([str(validator), str(env)], check=False).returncode, 0
            )
            env.chmod(0o400)
            self.assertEqual(
                subprocess.run([str(validator), "--credential", str(env)], check=False).returncode,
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
        quarantine = restore.index("coop-gmail-vikunja/quarantine set")
        first_kubectl_write = restore.index("kubectl -n flux-system patch")
        self.assertLess(quarantine, first_kubectl_write)
        self.assertIn("coop-gmail-vikunja/verify disarmed", restore)

    def test_firewall_service_reapplies_least_privilege_rules_before_worker(self) -> None:
        service = read("coop-gmail-vikunja.service")
        firewall_unit = read("coop-gmail-vikunja-firewall.service")
        firewall = read("install-egress-firewall")
        self.assertIn("Requires=docker.service coop-gmail-vikunja-firewall.service", service)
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
                "DB_IP=127.0.0.1\nDB_PORT=5432\nVIKUNJA_IP=192.0.2.10\nVIKUNJA_PORT=443\n"
            )
            runtime.write_text(
                "DATABASE_URL=postgresql+psycopg://user:secret@127.0.0.1:5432/coop\n"
                "VIKUNJA_URL=https://192.0.2.10:443\n"
            )
            self.assertEqual(
                subprocess.run(
                    [str(validator), str(runtime), str(network)], check=False
                ).returncode,
                0,
            )
            runtime.write_text(
                "DATABASE_URL=postgresql+psycopg://user:secret@db.internal:5432/coop\n"
                "VIKUNJA_URL=https://192.0.2.10:443\n"
            )
            self.assertNotEqual(
                subprocess.run(
                    [str(validator), str(runtime), str(network)], check=False
                ).returncode,
                0,
            )
            runtime.write_text(
                "DATABASE_URL=postgresql+psycopg://user:secret@127.0.0.1:5432/coop\n"
                "VIKUNJA_URL=https://192.0.2.11:443\n"
            )
            self.assertNotEqual(
                subprocess.run(
                    [str(validator), str(runtime), str(network)], check=False
                ).returncode,
                0,
            )

    def test_install_provisions_service_user_and_protected_state(self) -> None:
        installer = read("install")
        for required in (
            "umask 0077",
            "getent group docker",
            'groupadd --system "$runtime_user"',
            "useradd --system",
            "--shell /usr/sbin/nologin",
            'usermod -aG docker "$runtime_user"',
            'install -o 0 -g 0 -m 0600 "$runtime_env" /etc/coop-gmail-vikunja/runtime.env',
            "chmod 0600 /etc/coop-gmail-vikunja/{image.env,activation,restore-quarantine}",
            "coop-gmail-vikunja-egress",
            "172.30.66.0/29",
            "validate-network-bindings",
            "systemd-analyze verify",
        ):
            self.assertIn(required, installer)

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
        updater_match = re.search(r"files=\((.*?)\)", updater, re.S)
        self.assertIsNotNone(updater_match)
        assert updater_match is not None
        listed = set(updater_match.group(1).split())
        self.assertEqual(set(recorded), listed)
        installer = read("install")
        installer_match = re.search(r"for file in (.*?); do install", installer)
        self.assertIsNotNone(installer_match)
        assert installer_match is not None
        installed = set(installer_match.group(1).split())
        self.assertLessEqual(installed, listed)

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
        health = (ROOT / "apps" / "api" / "app" / "gmail_vikunja_sync" / "health.py").read_text()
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
            result = subprocess.run([str(DEPLOY / "install-egress-firewall")], env=environment, check=False)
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

    @unittest.skipUnless(shutil.which("systemd-analyze"), "systemd-analyze not available")
    def test_units_pass_systemd_analyze_verify(self) -> None:
        result = subprocess.run(
            [str(DEPLOY / "verify-units")], capture_output=True, text=True, check=False
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
