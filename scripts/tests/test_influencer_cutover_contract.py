"""Static source contract for the dormant legacy influencer/Vikunja pipeline.

This is not a live Gmail/Calendar or Kubernetes acceptance test.
"""

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class GmailFirstCutoverContract(unittest.TestCase):
    def test_legacy_vikunja_schedules_remain_suspended_and_unarmed(self):
        writer = (ROOT / "infrastructure/gmail-vikunja/writer-cronjob.yaml").read_text()
        activation = (
            ROOT / "infrastructure/gmail-vikunja/database-activation-cronjob.yaml"
        ).read_text()
        dialog_timer = (
            ROOT / "infrastructure/vikunja-dialog-systemd/coop-vikunja-dialog.timer"
        ).read_text()
        for manifest in (writer, activation):
            self.assertIn("suspend: true", manifest)
        self.assertIn('GMAIL_VIKUNJA_ARMED, value: "false"', writer)
        self.assertIn('GMAIL_VIKUNJA_MODE, value: "shadow"', writer)
        self.assertIn(
            "ConditionPathExists=/etc/coop-vikunja-dialog/armed", dialog_timer
        )
        self.assertIn(
            "ConditionPathExists=!/etc/coop-vikunja-dialog/restore-quarantine",
            dialog_timer,
        )
        self.assertIn("Persistent=false", dialog_timer)

    def test_gmail_evidence_jobs_are_not_disabled_by_cutover(self):
        collector = (
            ROOT / "infrastructure/import/gmail-recurring-cronjobs.yaml"
        ).read_text()
        semantic = (ROOT / "infrastructure/semantic/semantic-cronjob.yaml").read_text()
        self.assertIn("name: gmail-import-delta", collector)
        self.assertIn("name: gmail-semantic-worker", semantic)
        self.assertIn("suspend: false", semantic)
        self.assertIn("suspend: false", collector)

    def test_new_contract_requires_independent_mailbox_and_calendar_evidence(self):
        contract = (ROOT / "docs/influencer-gmail-first-cutover.md").read_text()
        for invariant in (
            "Gmail-first",
            "IN/SENT",
            "`SENT`",
            "`DRAFT`",
            "Calendar",
            "Doppel-/Konfliktfall",
            "neuer IN-Beleg",
            "keine Laufzeitabhängigkeit",
            "Keine internen IDs",
            "menschliche Freigabe",
            "Bader",
            "Deutsch/Englisch",
            "nicht** löschen",
            "HA-Themenradar",
        ):
            with self.subTest(invariant=invariant):
                self.assertIn(invariant, contract)
        self.assertIn(
            "influencer-gmail-first-cutover.md", (ROOT / "README.md").read_text()
        )


if __name__ == "__main__":
    unittest.main()
