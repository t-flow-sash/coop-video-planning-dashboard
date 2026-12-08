from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "infrastructure" / "gmail-vikunja-systemd"
SHA = "1" * 40
IMAGE_ID = "sha256:" + "2" * 64


class GmailVikunjaSystemdContractTests(unittest.TestCase):
    def test_service_is_marker_gated_and_hardened(self) -> None:
        service = (DEPLOY / "coop-gmail-vikunja.service").read_text()
        for required in (
            "ConditionPathExists=/etc/coop-gmail-vikunja/armed",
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
            "RestrictAddressFamilies=AF_UNIX AF_NETLINK",
            "SystemCallFilter=@system-service",
            "ReadOnlyPaths=/etc/coop-gmail-vikunja",
            "TimeoutStartSec=30min",
        ):
            self.assertIn(required, service)
        self.assertNotIn("SuccessExitStatus=2", service)

    def test_timer_never_catches_up_and_installer_leaves_it_dormant(self) -> None:
        timer = (DEPLOY / "coop-gmail-vikunja.timer").read_text()
        installer = (DEPLOY / "install").read_text()
        self.assertIn("Persistent=false", timer)
        self.assertIn("OnUnitActiveSec=15min", timer)
        self.assertNotIn("enable --now coop-gmail-vikunja.timer", installer)
        self.assertNotIn("start coop-gmail-vikunja.timer", installer)
        self.assertIn("disable --now coop-gmail-vikunja.timer", installer)
        self.assertIn("restore-quarantine", installer)

    def test_runner_uses_exact_image_and_container_guards(self) -> None:
        runner = (DEPLOY / "run").read_text()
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
            "module=app.gmail_vikunja_sync.worker",
            'python -m "$module"',
            "GMAIL_VIKUNJA_MODE=",
            "GMAIL_VIKUNJA_ARMED=$armed",
        ):
            self.assertIn(required, runner)
        for forbidden in (
            "--network host",
            "--env-file",
            "GMAIL_CLIENT_SECRET",
            "GMAIL_REFRESH_TOKEN",
            "DISCORD_TOKEN",
            "CALENDAR",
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
                env.write_text("".join(f"{key}={value}\n" for key, value in allowed.items()) + invalid + "\n")
                self.assertNotEqual(
                    subprocess.run([str(validator), str(env)], check=False).returncode,
                    0,
                    invalid,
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

    def test_restore_requires_host_quarantine_before_kubernetes_restore(self) -> None:
        restore = (ROOT / "scripts" / "restore-postgres.sh").read_text()
        quarantine = restore.index("coop-gmail-vikunja/quarantine set")
        first_kubectl_write = restore.index('kubectl -n flux-system patch')
        self.assertLess(quarantine, first_kubectl_write)
        self.assertIn("coop-gmail-vikunja/verify disarmed", restore)

    def test_firewall_service_reapplies_least_privilege_rules_before_worker(self) -> None:
        service = (DEPLOY / "coop-gmail-vikunja.service").read_text()
        firewall_unit = (DEPLOY / "coop-gmail-vikunja-firewall.service").read_text()
        firewall = (DEPLOY / "apply-firewall").read_text()
        self.assertIn("Requires=docker.service coop-gmail-vikunja-firewall.service", service)
        self.assertIn("Before=coop-gmail-vikunja.service", firewall_unit)
        self.assertIn("CapabilityBoundingSet=CAP_NET_ADMIN", firewall_unit)
        self.assertIn("iptables -F COOP_GMAIL_VIKUNJA", firewall)
        self.assertIn("-j DROP", firewall)
        self.assertNotIn("0.0.0.0/0 -j ACCEPT", firewall)

    def test_network_binding_validator_rejects_hostname_and_tuple_drift(self) -> None:
        validator = DEPLOY / "validate-network-bindings"
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory) / "runtime.env"
            network = Path(directory) / "network.env"
            network.write_text(
                "DB_IP=127.0.0.1\nDB_PORT=5432\n"
                "VIKUNJA_IP=192.0.2.10\nVIKUNJA_PORT=443\n"
            )
            runtime.write_text(
                "DATABASE_URL=postgresql+psycopg://user:secret@127.0.0.1:5432/coop\n"
                "VIKUNJA_URL=https://192.0.2.10:443\n"
            )
            self.assertEqual(
                subprocess.run([str(validator), str(runtime), str(network)], check=False).returncode,
                0,
            )
            runtime.write_text(
                "DATABASE_URL=postgresql+psycopg://user:secret@db.internal:5432/coop\n"
                "VIKUNJA_URL=https://192.0.2.10:443\n"
            )
            self.assertNotEqual(
                subprocess.run([str(validator), str(runtime), str(network)], check=False).returncode,
                0,
            )
            runtime.write_text(
                "DATABASE_URL=postgresql+psycopg://user:secret@127.0.0.1:5432/coop\n"
                "VIKUNJA_URL=https://192.0.2.11:443\n"
            )
            self.assertNotEqual(
                subprocess.run([str(validator), str(runtime), str(network)], check=False).returncode,
                0,
            )

    def test_install_firewall_is_exact_and_outbound_clients_are_absent(self) -> None:
        installer = (DEPLOY / "install").read_text()
        firewall = (DEPLOY / "apply-firewall").read_text()
        self.assertIn("coop-gmail-vikunja-egress", installer)
        self.assertIn("172.30.66.0/29", installer)
        self.assertIn("validate-network-bindings", installer)
        self.assertIn("DOCKER-USER", firewall)
        self.assertIn("--dport", firewall)
        self.assertIn("-j DROP", firewall)
        self.assertNotIn("0.0.0.0/0 -j ACCEPT", firewall)
        runbook = (DEPLOY / "README.md").read_text()
        self.assertIn("no-catch-up", runbook)
        self.assertIn("zwei identische Shadows", runbook)
        self.assertIn("kein Gmail-, Calendar- oder Discord-Outbound", runbook)
        self.assertIn("Restore-Quarantäne", runbook)
        self.assertIn("Rollback", runbook)


if __name__ == "__main__":
    unittest.main()
