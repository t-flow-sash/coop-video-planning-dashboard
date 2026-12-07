from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class BridgeMode(StrEnum):
    BASELINE = "baseline"
    SHADOW = "shadow"
    REPLY_ONLY = "reply-only"
    INTERNAL_ACTIONS = "internal-actions"


@dataclass(frozen=True)
class BaselineDecision:
    store_as_seen: bool
    enqueue: bool
    reason: str


@dataclass(frozen=True)
class RebaselinePlan:
    generation: int
    baseline_comment_id: int
    invalidate_pending_runs: bool = True
    invalidate_outbox: bool = True
    invalidate_approvals: bool = True


def effective_mute(*, task_muted: bool, inherited_master_muted: bool, topology_known: bool) -> bool:
    if not topology_known:
        raise ValueError("mute_topology_unknown")
    return task_muted or inherited_master_muted


def plan_unmute_rebaseline(*, current_generation: int, latest_comment_id: int) -> RebaselinePlan:
    if current_generation < 1 or latest_comment_id < 0:
        raise ValueError("invalid_rebaseline_input")
    return RebaselinePlan(current_generation + 1, latest_comment_id)


def decide_baseline(
    *, mode: BridgeMode, comment_id: int, watermark: int | None, muted: bool
) -> BaselineDecision:
    """Classify a discovered comment without ever catching up old work."""
    if muted:
        return BaselineDecision(True, False, "muted")
    if watermark is not None and comment_id <= watermark:
        return BaselineDecision(True, False, "already_baselined")
    if mode is BridgeMode.BASELINE:
        return BaselineDecision(True, False, "baseline_no_catch_up")
    if mode is BridgeMode.SHADOW:
        return BaselineDecision(True, False, "shadow_no_execution")
    return BaselineDecision(True, True, "new_human_turn")
