"""Exact process-exit contract for due-confirmation reports."""

from __future__ import annotations

import json
import sys
from typing import Any


def report_exit_code(report: list[dict[str, Any]]) -> int:
    """Reserve exit 2 for a non-empty all-review, send-free report."""
    states = [item["state"] for item in report]
    if states and all(state == "REVIEW_REQUIRED" for state in states):
        return 2
    if any(state in {"SEND_UNCERTAIN", "REVIEW_REQUIRED"} for state in states):
        return 1
    return 0


def _main(argv: list[str]) -> int:
    if len(argv) != 1:
        return 64
    try:
        report = json.loads(argv[0])
    except json.JSONDecodeError:
        return 1
    if not isinstance(report, list) or not all(isinstance(item, dict) for item in report):
        return 1
    return report_exit_code(report)


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
