from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from app.due_confirmation.core import (
    CaseEvidence,
    CaseMapping,
    DispatchPayload,
    DueObservation,
    StateStore,
    ThreadMessage,
    thread_evidence_digest,
)
from app.due_confirmation.worker import LiveWorker, ShadowWorker, load_mappings

pytestmark = pytest.mark.no_db


def mapping(
    *, case_id: str = "case-1", coop: int = 101, master: int | None = None, ha: int = 202
) -> CaseMapping:
    thread_id = f"thread-{case_id}"
    snapshot = [
        ThreadMessage(
            "inbound-id",
            thread_id,
            "partner@example.test",
            "creator@example.test",
            "Hallo Sascha",
            ("INBOX",),
            1,
            False,
            "de",
            f"<inbound-{case_id}@example.test>",
            "Video cooperation",
        )
    ]
    return CaseMapping(
        case_id=case_id,
        mapping_version="v2",
        topology="package_deliverable" if master is not None else "single",
        coop_task_id=coop,
        master_task_id=master,
        ha_video_task_id=ha,
        kind="dedicated",
        source_task_id=ha,
        gmail_thread_id=thread_id,
        account="creator@example.test",
        recipient="partner@example.test",
        language="de",
        template_version="due-confirmation-v1",
        signature="Viele Grüße\nSascha",
        due_date_semantics="partner_publication_date",
        provenance="sascha-approved:decision-42",
        authorized_vikunja_user_id=1,
        coop_project_id=10,
        coop_view_id=20,
        master_project_id=10 if master is not None else None,
        master_view_id=20 if master is not None else None,
        evidence_attestation_version="gmail-thread-evidence-v1",
        evidence_kind="none",
        evidence_message_id="inbound-id",
        evidence_date=None,
        evidence_latest_inbound_message_id="inbound-id",
        evidence_latest_inbound_timestamp=1,
        evidence_thread_digest=thread_evidence_digest(snapshot),
    )


def observation(
    case: CaseMapping, due: str | None = "2026-03-10", revision: str = "r1"
) -> DueObservation:
    return DueObservation(
        case.source_task_id,
        due,
        revision,
        "sascha",
        "human",
        case.coop_task_id,
        True,
        7,
        1,
        "approval-v1",
    )


class Source:
    def __init__(self, cases: list[CaseMapping]) -> None:
        self.evidence: dict[str, CaseEvidence] = {
            case.case_id: CaseEvidence(observation(case), muted=False, topology_valid=True)
            for case in cases
        }
        self.comments: list[tuple[int, str, str]] = []
        self.send_hook = None
        self.threads: dict[str, list[ThreadMessage]] = {
            case.gmail_thread_id: [
                ThreadMessage(
                    "inbound-id",
                    case.gmail_thread_id,
                    case.recipient,
                    case.account,
                    "Hallo Sascha",
                    ("INBOX",),
                    1,
                    False,
                    case.language,
                    f"<inbound-{case.case_id}@example.test>",
                    "Video cooperation",
                )
            ]
            for case in cases
        }

    def assert_bot_identity(self, mappings: list[CaseMapping]) -> None:
        assert all(item.authorized_vikunja_user_id == 1 for item in mappings)

    def case(self, mapping: CaseMapping) -> CaseEvidence:
        return self.evidence[mapping.case_id]

    def thread(self, thread_id: str) -> list[ThreadMessage]:
        return self.threads[thread_id]

    def append_comment(self, task_id: int, comment: str, event_key: str) -> None:
        self.comments.append((task_id, comment, event_key))


class Delivery:
    def __init__(self, source: Source, *, acknowledge: bool = True) -> None:
        self.source = source
        self.acknowledge = acknowledge
        self.calls: list[DispatchPayload] = []

    def send(self, payload: DispatchPayload) -> None:
        self.calls.append(payload)
        if self.source.send_hook is not None:
            self.source.send_hook()
        if self.acknowledge:
            self.source.threads[payload.thread_id].append(
                ThreadMessage(
                    f"sent-{len(self.calls)}",
                    payload.thread_id,
                    payload.account,
                    payload.recipient,
                    payload.body,
                    ("SENT",),
                    2,
                    False,
                    payload.language,
                    payload.rfc_message_id,
                    payload.reply_subject,
                )
            )
        else:
            raise RuntimeError("lost acknowledgement")


def set_evidence(
    source: Source,
    case: CaseMapping,
    *,
    due: str | None,
    revision: str,
    muted: bool,
    topology_valid: bool = True,
    reason: str = "",
) -> None:
    source.evidence[case.case_id] = CaseEvidence(
        observation(case, due, revision),
        muted=muted,
        topology_valid=topology_valid,
        review_reason=reason,
    )


def test_mapping_v2_models_single_and_package_without_master_allowlist(tmp_path: Path) -> None:
    cases = [
        mapping(case_id="single"),
        mapping(case_id="a", coop=301, master=300, ha=401),
        mapping(case_id="b", coop=302, master=300, ha=402),
    ]
    path = tmp_path / "mapping.json"
    path.write_text(json.dumps({"schema_version": 4, "cases": [case.__dict__ for case in cases]}))

    loaded = load_mappings(path)

    assert [case.master_task_id for case in loaded] == [None, 300, 300]
    assert {case.coop_task_id for case in loaded} == {101, 301, 302}


def test_mapping_rejects_master_as_ha_source(tmp_path: Path) -> None:
    case = mapping(master=300, ha=300)
    path = tmp_path / "mapping.json"
    path.write_text(json.dumps({"schema_version": 4, "cases": [case.__dict__]}))

    with pytest.raises(ValueError, match="mapping_contract_invalid"):
        load_mappings(path)


def test_topology_drift_and_master_direct_ha_relation_fail_closed(tmp_path: Path) -> None:
    case = mapping(master=300)
    source = Source([case])
    set_evidence(
        source,
        case,
        due="2026-03-10",
        revision="r1",
        muted=False,
        topology_valid=False,
        reason="topology_master_direct_ha",
    )

    report = ShadowWorker(StateStore(tmp_path / "state.sqlite3"), source).run([case])

    assert report[0]["state"] == "REVIEW_REQUIRED"
    assert report[0]["reason"] == "topology_master_direct_ha"


def test_master_mute_blocks_every_child_but_deliverable_mute_does_not_block_sibling(
    tmp_path: Path,
) -> None:
    first = mapping(case_id="a", coop=301, master=300, ha=401)
    second = mapping(case_id="b", coop=302, master=300, ha=402)
    source = Source([first, second])
    store = StateStore(tmp_path / "state.sqlite3")
    worker = ShadowWorker(store, source)
    worker.run([first, second])

    set_evidence(source, first, due="2026-03-11", revision="r2", muted=True)
    set_evidence(source, second, due="2026-03-11", revision="r2", muted=True)
    inherited = worker.run([first, second])
    assert [item["state"] for item in inherited] == ["MUTED_BASELINE", "MUTED_BASELINE"]
    assert store.count("transitions") == 0

    set_evidence(source, first, due="2026-03-12", revision="r3", muted=True)
    set_evidence(source, second, due="2026-03-12", revision="r3", muted=False)
    isolated = worker.run([first, second])
    assert isolated[0]["state"] == "MUTED_BASELINE"
    assert isolated[1]["state"] == "UNMUTED_REBASELINE"
    assert store.count("transitions") == 0

    set_evidence(source, second, due="2026-03-13", revision="r4", muted=False)
    eligible = worker.run([second])
    assert eligible[0]["state"] == "SEND_READY_INITIAL"


def test_changes_during_mute_and_first_unmute_poll_never_catch_up(tmp_path: Path) -> None:
    case = mapping()
    source = Source([case])
    store = StateStore(tmp_path / "state.sqlite3")
    worker = ShadowWorker(store, source)
    worker.run([case])

    for due, revision in (("2026-03-11", "r2"), ("2026-03-12", "r3")):
        set_evidence(source, case, due=due, revision=revision, muted=True)
        assert worker.run([case])[0]["state"] == "MUTED_BASELINE"
    set_evidence(source, case, due="2026-03-12", revision="r4", muted=False)
    assert worker.run([case])[0]["state"] == "UNMUTED_REBASELINE"
    assert store.count("transitions") == 0

    set_evidence(source, case, due="2026-03-13", revision="r5", muted=False)
    assert worker.run([case])[0]["state"] == "SEND_READY_INITIAL"
    assert store.count("transitions") == 1


def test_mute_before_candidate_and_before_intent_invalidates_old_action(tmp_path: Path) -> None:
    case = mapping()
    source = Source([case])
    store = StateStore(tmp_path / "state.sqlite3")
    shadow = ShadowWorker(store, source)
    shadow.run([case])
    set_evidence(source, case, due="2026-03-11", revision="r2", muted=False)
    assert shadow.run([case])[0]["state"] == "SEND_READY_INITIAL"

    set_evidence(source, case, due="2026-03-11", revision="r3", muted=True)
    delivery = Delivery(source)
    report = LiveWorker(store, source, delivery).run([case])

    assert report[0]["state"] == "MUTED_BASELINE"
    assert delivery.calls == []
    assert store.count_pending(case.case_id) == 0


def test_mute_immediately_before_dispatch_invalidates_intent(tmp_path: Path) -> None:
    case = mapping()
    source = Source([case])
    store = StateStore(tmp_path / "state.sqlite3")
    ShadowWorker(store, source).run([case])
    set_evidence(source, case, due="2026-03-11", revision="r2", muted=False)
    reads = 0
    original = source.case

    def case_read(current: CaseMapping) -> CaseEvidence:
        nonlocal reads
        reads += 1
        evidence = original(current)
        if reads >= 2:
            return replace(evidence, muted=True)
        return evidence

    source.case = case_read  # type: ignore[method-assign]
    delivery = Delivery(source)

    report = LiveWorker(store, source, delivery).run([case])

    assert report[0]["state"] == "MUTED_BASELINE"
    assert delivery.calls == []
    assert store.count_pending(case.case_id) == 0


def test_mute_after_possible_dispatch_only_reconciles_sent(tmp_path: Path) -> None:
    case = mapping()
    source = Source([case])
    store = StateStore(tmp_path / "state.sqlite3")
    ShadowWorker(store, source).run([case])
    set_evidence(source, case, due="2026-03-11", revision="r2", muted=False)
    lost = Delivery(source, acknowledge=False)
    first = LiveWorker(store, source, lost).run([case])
    assert first[0]["state"] == "SEND_UNCERTAIN"
    payload = lost.calls[0]

    set_evidence(source, case, due="2026-03-12", revision="r3", muted=True)
    source.threads[payload.thread_id].append(
        ThreadMessage(
            "sent-late",
            payload.thread_id,
            payload.account,
            payload.recipient,
            payload.body,
            ("SENT",),
            3,
            False,
            payload.language,
            payload.rfc_message_id,
            payload.reply_subject,
        )
    )
    delivery = Delivery(source)
    second = LiveWorker(store, source, delivery).run([case])

    assert second[0]["state"] == "SENT_VERIFIED"
    assert delivery.calls == []
    assert len(source.comments) == 1


def test_unreadable_or_ambiguous_mute_state_is_review_and_never_sends(tmp_path: Path) -> None:
    case = mapping()
    source = Source([case])
    source.evidence[case.case_id] = CaseEvidence(
        observation(case), muted=False, topology_valid=False, review_reason="mute_label_ambiguous"
    )
    delivery = Delivery(source)

    report = LiveWorker(StateStore(tmp_path / "state.sqlite3"), source, delivery).run([case])

    assert report[0] == {
        "case_hash": report[0]["case_hash"],
        "state": "REVIEW_REQUIRED",
        "reason": "mute_label_ambiguous",
    }
    assert delivery.calls == []
