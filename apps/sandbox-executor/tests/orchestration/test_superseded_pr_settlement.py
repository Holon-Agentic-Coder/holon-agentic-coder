from __future__ import annotations

import logging

import pytest
from sandbox_executor.orchestration.superseded_pr_settlement import (
    REPLACEMENT_CLOSED_UNMERGED,
    REPLACEMENT_MERGED,
    REPLACEMENT_OPEN,
    ClosingResult,
    ClosingSeams,
    SettleRequest,
    closed_by_marker,
    final_comment,
    settle_replacement,
    skip_superseded_entries,
    superseded_chain,
)
from sandbox_executor.orchestration.superseded_prs import (
    OpenPullRequest,
    SupersedeRecord,
    open_pr_files_excluding_superseded,
)
from sandbox_executor.orchestration.work_queue import EligibilityContext, WorkEntry, pick_ready

URL = "https://github.com/example/repo/pull/4"
MERGE_COMMIT = "abc1234"
CHAIN_RECORDS = (
    SupersedeRecord(card_id="card-a", superseded=1, replacement=3),
    SupersedeRecord(card_id="card-a", superseded=3, replacement=4),
)


class RecordingSeams:
    def __init__(self, failures: dict[str, tuple[object, BaseException]] | None = None) -> None:
        self.calls: list[tuple[str, tuple[object, ...]]] = []
        self.failures = failures or {}

    def record(self, seam: str, *args: object) -> None:
        self.calls.append((seam, args))
        failing_subject, error = self.failures.get(seam, (None, None))
        if error is not None and failing_subject in (args[0], "*"):
            raise error

    def seams(self) -> ClosingSeams:
        return ClosingSeams(
            comment_on=lambda number, text: self.record("comment_on", number, text),
            close=lambda number: self.record("close", number),
            prune=lambda number: self.record("prune", number),
            park_card=lambda card_id, cause: self.record("park_card", card_id, cause),
            notify=lambda message: self.record("notify", message),
        )

    def seam_order(self) -> list[tuple[str, object]]:
        return [(seam, args[0]) for seam, args in self.calls]


def settle_request(
    state: str,
    records: tuple[SupersedeRecord, ...] = CHAIN_RECORDS,
    existing_comments: dict[int, tuple[str, ...]] | None = None,
) -> SettleRequest:
    return SettleRequest(
        records=records,
        replacement=4,
        state=state,
        pull_request_url=URL,
        merge_commit=MERGE_COMMIT,
        existing_comments=existing_comments or {},
    )


def test_a_resume_entry_for_a_superseded_pull_request_is_dropped() -> None:
    entries = (WorkEntry(entry_id="resume:old", pick_class="resumable_halted"),)
    records = (SupersedeRecord(card_id="card-a", superseded=3, replacement=4),)

    assert skip_superseded_entries(entries, {"resume:old": 3}, records) == ()


def test_a_resume_entry_for_a_parked_or_unmapped_pull_request_is_kept_in_order() -> None:
    entries = (
        WorkEntry(entry_id="resume:c", pick_class="resumable_halted"),
        WorkEntry(entry_id="resume:a", pick_class="resumable_halted"),
        WorkEntry(entry_id="resume:b", pick_class="resumable_halted"),
    )
    records = (SupersedeRecord(card_id="card-c", superseded=3, replacement=4),)

    kept = skip_superseded_entries(entries, {"resume:c": 3, "resume:a": 9}, records)

    assert [entry.entry_id for entry in kept] == ["resume:a", "resume:b"]


def test_files_of_only_a_superseded_pull_request_do_not_block_a_card_through_pick_ready() -> None:
    pull_requests = [
        OpenPullRequest(number=3, card_id="card-3", comments=("<!-- holon-pr-superseded-by:#4 -->",), files=("x.py",)),
        OpenPullRequest(number=4, card_id="card-4", files=("other.py",)),
    ]
    context = EligibilityContext(open_pr_files=open_pr_files_excluding_superseded(pull_requests))

    result = pick_ready([WorkEntry(entry_id="card-x", pick_class="untouched", files=("x.py",))], context)

    assert result.entry is not None
    assert result.entry.entry_id == "card-x"


def test_files_of_a_parked_draft_still_block_a_card() -> None:
    pull_requests = [OpenPullRequest(number=5, card_id="card-5", files=("y.py",), is_draft=True)]
    context = EligibilityContext(open_pr_files=open_pr_files_excluding_superseded(pull_requests))

    result = pick_ready([WorkEntry(entry_id="card-y", pick_class="untouched", files=("y.py",))], context)

    assert result.entry is None
    assert [(skip.entry_id, skip.reason) for skip in result.skipped] == [("card-y", "overlap_open_pr")]


def test_chain_collects_every_transitively_superseded_pull_request() -> None:
    assert superseded_chain(CHAIN_RECORDS, 4) == (1, 3)


def test_chain_ignores_unrelated_records_and_survives_a_cycle() -> None:
    records = (
        SupersedeRecord(card_id="card-u", superseded=7, replacement=8),
        SupersedeRecord(card_id="card-c", superseded=5, replacement=6),
        SupersedeRecord(card_id="card-c", superseded=6, replacement=5),
        SupersedeRecord(card_id="card-c", superseded=9, replacement=5),
    )

    assert superseded_chain(records, 5) == (6, 9)
    assert superseded_chain(records, 8) == (7,)


def test_merged_replacement_comments_closes_then_prunes_each_chain_member_in_order() -> None:
    recorder = RecordingSeams()

    results = settle_replacement(settle_request(REPLACEMENT_MERGED), recorder.seams())

    assert recorder.seam_order() == [
        ("comment_on", 1),
        ("close", 1),
        ("prune", 1),
        ("comment_on", 3),
        ("close", 3),
        ("prune", 3),
    ]
    assert results == (ClosingResult(number=1, outcome="closed"), ClosingResult(number=3, outcome="closed"))


def test_final_comment_holds_the_marker_the_url_and_the_merge_commit() -> None:
    comment = final_comment(4, URL, MERGE_COMMIT)

    assert "<!-- holon-pr-closed-superseded-by:#4 -->" in comment
    assert closed_by_marker(4) in comment
    assert URL in comment
    assert MERGE_COMMIT in comment


def test_rerun_after_a_failed_close_posts_no_second_comment_and_closes_again() -> None:
    recorder = RecordingSeams()
    request = settle_request(REPLACEMENT_MERGED, existing_comments={1: ("hello", final_comment(4, URL, MERGE_COMMIT))})

    results = settle_replacement(request, recorder.seams())

    assert recorder.seam_order()[:2] == [("close", 1), ("prune", 1)]
    assert ("comment_on", 3) in recorder.seam_order()
    assert results[0] == ClosingResult(number=1, outcome="closed")


def test_closed_unmerged_replacement_closes_nothing_parks_each_card_once_and_notifies_once() -> None:
    records = (
        SupersedeRecord(card_id="card-a", superseded=1, replacement=4),
        SupersedeRecord(card_id="card-a", superseded=2, replacement=4),
        SupersedeRecord(card_id="card-b", superseded=3, replacement=4),
    )
    recorder = RecordingSeams()

    results = settle_replacement(settle_request(REPLACEMENT_CLOSED_UNMERGED, records), recorder.seams())

    seams_called = [seam for seam, _ in recorder.calls]
    assert seams_called == ["park_card", "park_card", "notify"]
    parked = [args for seam, args in recorder.calls if seam == "park_card"]
    assert [card_id for card_id, _ in parked] == ["card-a", "card-b"]
    assert all("#4" in str(cause) for _, cause in parked)
    assert "#4" in str(recorder.calls[-1][1][0])
    assert {result.outcome for result in results} == {"parked"}
    assert [result.number for result in results] == [1, 2, 3]


def test_open_replacement_calls_no_seam() -> None:
    recorder = RecordingSeams()

    results = settle_replacement(settle_request(REPLACEMENT_OPEN), recorder.seams())

    assert recorder.calls == []
    assert results == (ClosingResult(number=1, outcome="waiting"), ClosingResult(number=3, outcome="waiting"))


def test_comment_failure_leaves_that_pull_request_open_and_continues_with_the_next() -> None:
    recorder = RecordingSeams({"comment_on": (1, OSError("network down"))})

    results = settle_replacement(settle_request(REPLACEMENT_MERGED), recorder.seams())

    assert recorder.seam_order() == [("comment_on", 1), ("comment_on", 3), ("close", 3), ("prune", 3)]
    assert results == (ClosingResult(number=1, outcome="failed"), ClosingResult(number=3, outcome="closed"))


def test_close_failure_is_reported_failed_and_never_pruned() -> None:
    recorder = RecordingSeams({"close": (1, RuntimeError("gh failed"))})

    results = settle_replacement(settle_request(REPLACEMENT_MERGED), recorder.seams())

    assert ("prune", 1) not in recorder.seam_order()
    assert results[0] == ClosingResult(number=1, outcome="failed")
    assert results[1] == ClosingResult(number=3, outcome="closed")


def test_prune_failure_still_counts_the_pull_request_closed() -> None:
    recorder = RecordingSeams({"prune": (3, OSError("worktree busy"))})

    results = settle_replacement(settle_request(REPLACEMENT_MERGED), recorder.seams())

    assert results == (
        ClosingResult(number=1, outcome="closed"),
        ClosingResult(number=3, outcome="closed_prune_failed"),
    )


def test_a_pull_request_without_a_record_is_never_touched() -> None:
    recorder = RecordingSeams()
    request = settle_request(REPLACEMENT_MERGED, existing_comments={5: ("parked draft",)})

    results = settle_replacement(request, recorder.seams())

    assert all(args[0] != 5 for _, args in recorder.calls)
    assert [result.number for result in results] == [1, 3]


def test_park_and_notify_failures_are_logged_and_do_not_stop_the_pass(caplog: pytest.LogCaptureFixture) -> None:
    records = (
        SupersedeRecord(card_id="card-a", superseded=1, replacement=4),
        SupersedeRecord(card_id="card-b", superseded=3, replacement=4),
    )
    recorder = RecordingSeams(
        {"park_card": ("card-a", OSError("disk full")), "notify": ("*", RuntimeError("notifier down"))}
    )
    logger_name = "sandbox_executor.orchestration.superseded_pr_settlement"

    with caplog.at_level(logging.WARNING, logger=logger_name):
        results = settle_replacement(settle_request(REPLACEMENT_CLOSED_UNMERGED, records), recorder.seams())

    assert [args[0] for seam, args in recorder.calls if seam == "park_card"] == ["card-a", "card-b"]
    assert results == (ClosingResult(number=1, outcome="parked"), ClosingResult(number=3, outcome="parked"))
    warnings = [record.getMessage() for record in caplog.records if record.name == logger_name]
    assert any("park_card" in message and "disk full" in message for message in warnings)
    assert any("notify" in message and "notifier down" in message for message in warnings)
