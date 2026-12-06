"""CLI for baseline/shadow and exact-SHA-gated live execution."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from app.due_confirmation.core import (
    CaseEvidence,
    CaseMapping,
    DueObservation,
    StateStore,
    ThreadMessage,
)
from app.due_confirmation.worker import BaselineWorker, ShadowWorker, load_mappings

SAFE_ERROR_CODES = {
    "fixture_forbidden_in_live",
    "fixture_invalid",
    "mapping_contract_invalid",
    "mapping_duplicate_case",
    "mapping_duplicate_ledger",
    "mapping_fields_invalid",
    "mapping_invalid",
    "mapping_version_invalid",
}


class FixtureSource:
    """Offline shadow evidence source used only for tests/operator rehearsal."""

    def __init__(self, path: Path) -> None:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or set(raw) != {"tasks", "threads"}:
            raise ValueError("fixture_invalid")
        self._tasks: dict[str, Any] = raw["tasks"]
        self._threads: dict[str, Any] = raw["threads"]

    def assert_bot_identity(self, mappings: list[CaseMapping]) -> None:
        del mappings

    def task(self, task_id: int) -> DueObservation:
        raw = self._tasks[str(task_id)]
        return DueObservation(**raw)

    def case(self, mapping: CaseMapping) -> CaseEvidence:
        return CaseEvidence(self.task(mapping.source_task_id), muted=False, topology_valid=True)

    def thread(self, thread_id: str) -> list[ThreadMessage]:
        return [ThreadMessage(**item) for item in self._threads[thread_id]]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.due_confirmation.cli")
    parser.add_argument("command", choices=("baseline", "shadow", "live"))
    parser.add_argument("--mapping", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--fixture", type=Path)
    arguments = parser.parse_args(argv)
    try:
        if arguments.fixture and arguments.command != "shadow":
            raise ValueError("fixture_forbidden_in_live")
        mappings = load_mappings(arguments.mapping)
        store = StateStore(arguments.state)
        if arguments.command in {"baseline", "shadow"}:
            if arguments.fixture:
                source: Any = FixtureSource(arguments.fixture)
            else:
                from app.due_confirmation.adapters import LiveReadSource

                source = LiveReadSource()
            worker = (
                BaselineWorker(store, source)
                if arguments.command == "baseline"
                else ShadowWorker(store, source)
            )
            report = worker.run(mappings)
        else:
            from app.due_confirmation.adapters import LiveCommentSource
            from app.due_confirmation.delivery import GmailDelivery
            from app.due_confirmation.worker import LiveWorker

            source = LiveCommentSource()
            report = LiveWorker(store, source, GmailDelivery()).run(mappings)
    except Exception as error:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": str(error) if str(error) in SAFE_ERROR_CODES else "worker_failed",
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        return 1
    print(json.dumps({"ok": True, "cases": report}, sort_keys=True, separators=(",", ":")))
    states = [item["state"] for item in report]
    if states and all(state == "REVIEW_REQUIRED" for state in states):
        return 2
    if any(state in {"SEND_UNCERTAIN", "REVIEW_REQUIRED"} for state in states):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
