from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


class DueConfirmationGitOpsTests(unittest.TestCase):
    def test_mapping_is_empty_v4_allowlist(self) -> None:
        mapping = json.loads(
            (ROOT / "infrastructure/due-confirmation/case-mapping.json").read_text()
        )
        self.assertEqual(mapping, {"schema_version": 4, "cases": []})

    def test_ci_and_promotion_embed_and_verify_source_revision(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        promotion = (ROOT / "scripts/build-and-push-images.sh").read_text()
        self.assertIn('--build-arg SOURCE_REVISION="$source_revision"', workflow)
        self.assertIn("/app/image-source-revision", workflow)
        self.assertIn('--build-arg "SOURCE_REVISION=${git_sha}"', promotion)

    def test_scheduler_is_dormant_shadow_with_persistent_state(self) -> None:
        rendered = subprocess.run(
            ["kubectl", "kustomize", "infrastructure/due-confirmation"],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        documents = [item for item in yaml.safe_load_all(rendered) if item]
        jobs = [item for item in documents if item.get("kind") == "CronJob"]
        claims = [item for item in documents if item.get("kind") == "PersistentVolumeClaim"]
        self.assertEqual(len(jobs), 1)
        self.assertEqual(len(claims), 1)
        job = jobs[0]
        self.assertIs(job["spec"]["suspend"], True)
        self.assertEqual(job["spec"]["concurrencyPolicy"], "Forbid")
        container = job["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(container["args"][0], "shadow")
        environment = {entry["name"]: entry.get("value") for entry in container["env"]}
        self.assertEqual(environment["DUE_CONFIRMATION_ARMED"], "false")
        self.assertEqual(environment["DUE_CONFIRMATION_KILL_SWITCH"], "true")
        self.assertNotIn("DUE_CONFIRMATION_APPROVED_SHA", environment)
        secret_environment = {
            entry["name"]: entry.get("valueFrom", {}).get("secretKeyRef", {}).get("key")
            for entry in container["env"]
        }
        self.assertEqual(secret_environment["VIKUNJA_URL_SHA256"], "VIKUNJA_URL_SHA256")
        self.assertEqual(secret_environment["VIKUNJA_BOT_USER_ID"], "VIKUNJA_BOT_USER_ID")
        self.assertEqual(
            secret_environment["VIKUNJA_BOT_USERNAME_SHA256"],
            "VIKUNJA_BOT_USERNAME_SHA256",
        )
        self.assertEqual(claims[0]["spec"]["accessModes"], ["ReadWriteOnce"])

    def test_secret_example_pins_dedicated_bot_identity_without_real_secret(self) -> None:
        secret = yaml.safe_load(
            (ROOT / "infrastructure/due-confirmation/due-confirmation-read.secret.example.yaml").read_text()
        )["stringData"]
        self.assertEqual(secret["VIKUNJA_BOT_USER_ID"], "2")
        self.assertIn("VIKUNJA_BOT_USERNAME_SHA256", secret)
        self.assertIn("VIKUNJA_URL_SHA256", secret)
        self.assertNotEqual(secret["VIKUNJA_BOT_USERNAME_SHA256"], "")

    def test_slice_is_not_in_production_flux_root(self) -> None:
        production = (ROOT / "clusters/production/flux-kustomizations.yaml").read_text()
        self.assertNotIn("due-confirmation", production)


if __name__ == "__main__":
    unittest.main()
