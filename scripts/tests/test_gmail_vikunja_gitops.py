from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


class GmailVikunjaGitOpsTests(unittest.TestCase):
    def rendered(self) -> list[dict[str, object]]:
        output = subprocess.run(
            ["kubectl", "kustomize", str(ROOT / "infrastructure/gmail-vikunja")],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=True,
        ).stdout
        return [item for item in yaml.safe_load_all(output) if item]

    def test_writer_is_dormant_unarmed_and_has_no_outbound_credentials(self) -> None:
        objects = {
            (item["kind"], item["metadata"]["name"]): item for item in self.rendered()
        }
        cronjob = objects[("CronJob", "gmail-vikunja-writer")]
        self.assertIs(cronjob["spec"]["suspend"], True)
        pod = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        self.assertFalse(pod["automountServiceAccountToken"])
        container = pod["containers"][0]
        self.assertEqual(container["command"], ["/bin/sh", "-ec"])
        self.assertIn("/app/image-source-revision", container["args"][0])
        self.assertIn("app.gmail_vikunja_sync.worker", container["args"][0])
        env = {item["name"]: item for item in container["env"]}
        self.assertEqual(env["GMAIL_VIKUNJA_MODE"]["value"], "shadow")
        self.assertEqual(env["GMAIL_VIKUNJA_ARMED"]["value"], "false")
        self.assertEqual(
            env["GMAIL_VIKUNJA_APPROVED_SOURCE_REVISION"]["value"], "0" * 40
        )
        self.assertEqual(
            env["DATABASE_URL"]["valueFrom"]["secretKeyRef"],
            {"name": "gmail-vikunja-db", "key": "DATABASE_URL"},
        )
        self.assertEqual(
            env["VIKUNJA_TOKEN"]["valueFrom"]["secretKeyRef"],
            {"name": "vikunja-coop-bot", "key": "TOKEN"},
        )
        rendered = yaml.safe_dump(cronjob).casefold()
        for forbidden in (
            "gmail_client_secret",
            "gmail_refresh_token",
            "calendar",
            "discord",
            "smtp",
            "hermes",
        ):
            self.assertNotIn(forbidden, rendered)
        self.assertRegex(
            container["image"],
            r"^127\.0\.0\.1:5000/coop-api:git-[0-9a-f]{12}@sha256:[0-9a-f]{64}$",
        )

    def test_network_policy_has_no_general_internet_or_gmail_egress(self) -> None:
        policies = [item for item in self.rendered() if item["kind"] == "NetworkPolicy"]
        self.assertEqual(len(policies), 1)
        policy = policies[0]
        self.assertEqual(policy["spec"]["policyTypes"], ["Egress"])
        rendered = yaml.safe_dump(policy)
        self.assertNotIn("0.0.0.0/0", rendered)
        self.assertNotIn("gmail-egress-proxy", rendered)
        ports = {
            item["port"]
            for rule in policy["spec"]["egress"]
            for item in rule.get("ports", [])
        }
        self.assertEqual(ports, {53, 5432})

    def test_database_activation_is_a_separately_suspended_job(self) -> None:
        objects = {
            (item["kind"], item["metadata"]["name"]): item for item in self.rendered()
        }
        job = objects[("CronJob", "gmail-vikunja-database-activate")]
        self.assertIs(job["spec"]["suspend"], True)
        self.assertEqual(
            job["spec"]["jobTemplate"]["metadata"]["labels"][
                "coop.example.com/postgres-client"
            ],
            "true",
        )
        pod = job["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        self.assertFalse(pod["automountServiceAccountToken"])
        container = pod["containers"][0]
        self.assertIn("app.gmail_vikunja_database_access provision", container["args"][0])
        self.assertIn("app.gmail_vikunja_database_access reconcile", container["args"][0])
        env = {item["name"]: item for item in container["env"]}
        self.assertEqual(
            env["GMAIL_VIKUNJA_DATABASE_URL"]["valueFrom"]["secretKeyRef"],
            {"name": "gmail-vikunja-db", "key": "DATABASE_URL"},
        )
        self.assertEqual(
            env["DATABASE_URL"]["valueFrom"]["secretKeyRef"],
            {"name": "coop-runtime", "key": "DATABASE_URL"},
        )

    def test_flux_restore_ci_and_promotion_inventory_the_writer(self) -> None:
        flux = (ROOT / "clusters/production/flux-kustomizations.yaml").read_text()
        self.assertIn("name: coop-gmail-vikunja", flux)
        self.assertIn("path: ./infrastructure/gmail-vikunja", flux)
        block = flux[flux.index("name: coop-gmail-vikunja") :]
        self.assertRegex(block, r"(?s)suspend: true.*?dependsOn:.*?coop-semantic")
        restore = (ROOT / "scripts/restore-postgres.sh").read_text()
        self.assertIn("kustomization/coop-gmail-vikunja", restore)
        self.assertIn("gmail-vikunja-writer", restore)
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        render_loop = re.search(r"for dir in ([^;]+); do", workflow)
        self.assertIsNotNone(render_loop)
        assert render_loop is not None
        self.assertIn("infrastructure/gmail-vikunja", render_loop.group(1))
        promotion = (ROOT / "scripts/build-and-push-images.sh").read_text()
        self.assertIn("infrastructure/gmail-vikunja/writer-cronjob.yaml", promotion)
        self.assertIn("GMAIL_VIKUNJA_APPROVED_SOURCE_REVISION", promotion)
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        self.assertIn("assert len(jobs) == 2", workflow)


if __name__ == "__main__":
    unittest.main()
