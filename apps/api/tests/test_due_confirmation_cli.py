from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from app.due_confirmation.cli import main
from app.due_confirmation.exit_contract import report_exit_code

pytestmark = pytest.mark.no_db


def _mapping(path: Path) -> Path:
    path.write_text(
        json.dumps(
            {
                "schema_version": 4,
                "cases": [
                    {
                        "case_id": "case-1",
                        "mapping_version": "v1",
                        "topology": "single",
                        "coop_task_id": 101,
                        "master_task_id": None,
                        "ha_video_task_id": 202,
                        "kind": "dedicated",
                        "source_task_id": 202,
                        "gmail_thread_id": "thread-1",
                        "account": "creator@example.test",
                        "recipient": "partner@example.test",
                        "language": "de",
                        "template_version": "due-confirmation-v1",
                        "signature": "Regards",
                        "due_date_semantics": "partner_publication_date",
                        "provenance": "sascha-approved:decision-42",
                        "authorized_vikunja_user_id": 1,
                        "coop_project_id": 10,
                        "coop_view_id": 20,
                        "master_project_id": None,
                        "master_view_id": None,
                        "evidence_attestation_version": "gmail-thread-evidence-v1",
                        "evidence_kind": "none",
                        "evidence_message_id": "inbound-id",
                        "evidence_date": None,
                        "evidence_latest_inbound_message_id": "inbound-id",
                        "evidence_latest_inbound_timestamp": 1,
                        "evidence_thread_digest": "a" * 64,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return path


def _forged_fixture(path: Path) -> Path:
    path.write_text(
        json.dumps(
            {
                "tasks": {
                    "202": {
                        "task_id": 202,
                        "due_at": "2099-12-31",
                        "revision": "offline-forged-r1",
                        "actor": "",
                        "actor_kind": "unknown",
                        "related_coop_task_id": 101,
                        "due_decision_proof": False,
                    }
                },
                "threads": {},
            }
        ),
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize("command", ["baseline", "live"])
def test_fixture_is_forbidden_before_state_creation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    state = tmp_path / f"{command}.sqlite3"

    exit_code = main(
        [
            command,
            "--mapping",
            str(_mapping(tmp_path / f"{command}-mapping.json")),
            "--state",
            str(state),
            "--fixture",
            str(_forged_fixture(tmp_path / f"{command}-fixture.json")),
        ]
    )

    assert exit_code == 1
    assert capsys.readouterr().out == '{"error":"fixture_forbidden_in_live","ok":false}\n'
    assert not state.exists()
    assert list(tmp_path.glob(f"{state.name}*")) == []


def test_fixture_remains_available_for_shadow(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "shadow.sqlite3"

    exit_code = main(
        [
            "shadow",
            "--mapping",
            str(_mapping(tmp_path / "shadow-mapping.json")),
            "--state",
            str(state),
            "--fixture",
            str(_forged_fixture(tmp_path / "shadow-fixture.json")),
        ]
    )

    assert exit_code == 2
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    assert report["cases"][0]["state"] == "REVIEW_REQUIRED"
    assert report["cases"][0]["reason"] == "approval_actor_invalid"
    with sqlite3.connect(state) as connection:
        watermark_count = connection.execute("SELECT COUNT(*) FROM observations").fetchone()
    assert watermark_count == (0,)


@pytest.mark.parametrize(
    ("report", "expected"),
    [
        ([{"state": "REVIEW_REQUIRED", "reason": "fail_closed"}], 2),
        ([{"state": "SEND_UNCERTAIN", "reason": "delivery_unknown"}], 1),
        (
            [
                {"state": "REVIEW_REQUIRED", "reason": "fail_closed"},
                {"state": "NOOP", "reason": "unchanged"},
            ],
            1,
        ),
        ([], 0),
    ],
)
def test_exit_two_is_reserved_for_exact_review_required_no_send(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    report: list[dict[str, str]],
    expected: int,
) -> None:
    monkeypatch.setattr("app.due_confirmation.cli.ShadowWorker.run", lambda *_: report)

    exit_code = main(
        [
            "shadow",
            "--mapping",
            str(_mapping(tmp_path / "mapping.json")),
            "--state",
            str(tmp_path / "state.sqlite3"),
            "--fixture",
            str(_forged_fixture(tmp_path / "fixture.json")),
        ]
    )

    assert exit_code == expected
    assert report_exit_code(report) == expected
    assert json.loads(capsys.readouterr().out) == {"ok": True, "cases": report}
