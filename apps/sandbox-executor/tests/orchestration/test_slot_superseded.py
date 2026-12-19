from __future__ import annotations

from pathlib import Path

import pytest
from sandbox_executor.orchestration import GitHubRequestBudget, LaunchLedger
from sandbox_executor.orchestration.card_moves import COLUMN_READY
from sandbox_executor.orchestration.launch_ledger import NOTIFY_ROW
from sandbox_executor.orchestration.slot_card_moves import SlotCardMoves
from sandbox_executor.orchestration.slot_superseded import (
    SupersededSettlement,
    root_replacements,
    settle_superseded_pass,
    superseded_sources,
)
from sandbox_executor.orchestration.superseded_pr_settlement import (
    CLOSED,
    CLOSED_PRUNE_FAILED,
    PARKED,
    WAITING,
    ClosingResult,
    closed_by_marker,
)
from sandbox_executor.orchestration.superseded_prs import SupersedeRecord
from tests.orchestration.test_superseded_pr_gh import ScriptedRunner, porcelain


class RecordingMover:
    def __init__(self) -> None:
        self.moves: list[tuple[str, str]] = []

    def move(self, card_id: str, column: str) -> None:
        self.moves.append((card_id, column))


def superseded_by(replacement: int) -> str:
    return f"<!-- holon-pr-superseded-by:#{replacement} -->"


def open_row(
    number: int, branch: str, body: str = "", comments: tuple[str, ...] = (), cross_repository: bool = False
) -> dict[str, object]:
    return {
        "number": number,
        "headRefName": branch,
        "body": body,
        "comments": [{"body": text} for text in comments],
        "files": [],
        "isDraft": False,
        "isCrossRepository": cross_repository,
    }


def view(state: str, number: int, oid: str = "", comments: tuple[str, ...] = ()) -> dict[str, object]:
    return {
        "state": state,
        "url": f"https://github.test/pull/{number}",
        "mergeCommit": {"oid": oid} if oid else None,
        "comments": [{"body": text} for text in comments],
    }


@pytest.fixture
def ledger(tmp_path: Path) -> LaunchLedger:
    return LaunchLedger(tmp_path / "launch-ledger.jsonl")


@pytest.fixture
def mover() -> RecordingMover:
    return RecordingMover()


@pytest.fixture
def card_moves(ledger: LaunchLedger, mover: RecordingMover) -> SlotCardMoves:
    budget = GitHubRequestBudget(read_json=lambda key: None, remaining_calls=lambda: 10_000)
    return SlotCardMoves(mover=mover, budget=budget, ledger=ledger)


@pytest.fixture
def git() -> ScriptedRunner:
    runner = ScriptedRunner()
    runner.respond(
        ["worktree", "list"],
        porcelain(("/repo", "main"), ("/wt/one", "feature/one"), ("/wt/three", "feature/three")),
    )
    return runner


def notify_rows(ledger: LaunchLedger) -> list[dict[str, object]]:
    return [row for row in ledger.rows() if row.get("kind") == NOTIFY_ROW]


def touched_numbers(gh: ScriptedRunner) -> set[str]:
    return {call[2] for call in gh.calls if call[:2] in (["pr", "comment"], ["pr", "close"])}


def chain_gh(comments_one: tuple[str, ...], comments_three: tuple[str, ...]) -> ScriptedRunner:
    gh = ScriptedRunner()
    gh.respond_json(
        ["pr", "list"],
        [
            open_row(1, "feature/one", "Closes #11", comments_one),
            open_row(3, "feature/three", "Closes #11", comments_three),
            open_row(8, "feature/eight", "Closes #18", ("unrelated",)),
        ],
    )
    gh.respond_json(["pr", "view", "4"], view("MERGED", 4, "c0ffee"))
    return gh


def test_root_replacements_skip_replacements_that_are_superseded_themselves() -> None:
    records = (
        SupersedeRecord(card_id="11", superseded=1, replacement=3),
        SupersedeRecord(card_id="11", superseded=3, replacement=4),
        SupersedeRecord(card_id="20", superseded=20, replacement=21),
    )
    assert root_replacements(records) == (4, 21)


def test_a_merged_replacement_closes_its_whole_chain_once(
    ledger: LaunchLedger, card_moves: SlotCardMoves, git: ScriptedRunner
) -> None:
    gh = chain_gh((superseded_by(3),), (superseded_by(4),))
    results = settle_superseded_pass(superseded_sources(gh, git), ledger, card_moves, 100.0)
    assert results == (ClosingResult(number=1, outcome=CLOSED), ClosingResult(number=3, outcome=CLOSED))
    comments = gh.calls_starting_with("pr", "comment")
    assert [call[2] for call in comments] == ["1", "3"]
    assert all(closed_by_marker(4) in call[4] and "c0ffee" in call[4] for call in comments)
    assert gh.calls_starting_with("pr", "close") == [["pr", "close", "1"], ["pr", "close", "3"]]
    assert gh.calls_starting_with("pr", "view") == [["pr", "view", "4", "--json", "state,url,mergeCommit,comments"]]
    assert git.calls_starting_with("push") == [
        ["push", "origin", "--delete", "feature/one"],
        ["push", "origin", "--delete", "feature/three"],
    ]
    assert git.calls_starting_with("worktree", "remove") == [
        ["worktree", "remove", "/wt/one"],
        ["worktree", "remove", "/wt/three"],
    ]
    assert "8" not in touched_numbers(gh)
    assert notify_rows(ledger) == []


def test_a_failed_close_is_settled_against_the_merged_replacement_on_the_next_pass(
    ledger: LaunchLedger, card_moves: SlotCardMoves, mover: RecordingMover, git: ScriptedRunner
) -> None:
    gh = chain_gh((superseded_by(3),), (superseded_by(4),))
    gh.respond(["pr", "close", "1"], returncode=1, stderr="transient")
    settle_superseded_pass(superseded_sources(gh, git), ledger, card_moves, 100.0)
    rerun = ScriptedRunner()
    rerun.respond_json(
        ["pr", "list"], [open_row(1, "feature/one", "Closes #11", (superseded_by(3), closed_by_marker(4)))]
    )
    rerun.respond_json(["pr", "view", "3"], view("CLOSED", 3, comments=(closed_by_marker(4),)))
    rerun.respond_json(["pr", "view", "4"], view("MERGED", 4, "c0ffee"))
    results = settle_superseded_pass(superseded_sources(rerun, git), ledger, card_moves, 200.0)
    assert results == (ClosingResult(number=1, outcome=CLOSED),)
    assert rerun.calls_starting_with("pr", "comment") == []
    assert rerun.calls_starting_with("pr", "close") == [["pr", "close", "1"]]
    assert notify_rows(ledger) == []
    assert mover.moves == []


def test_two_roots_ending_at_one_replacement_settle_it_once(
    ledger: LaunchLedger, card_moves: SlotCardMoves, git: ScriptedRunner
) -> None:
    gh = ScriptedRunner()
    gh.respond_json(
        ["pr", "list"],
        [
            open_row(1, "feature/one", "Closes #11", (superseded_by(3),)),
            open_row(5, "feature/five", "Closes #11", (superseded_by(4),)),
        ],
    )
    gh.respond_json(["pr", "view", "3"], view("CLOSED", 3, comments=(closed_by_marker(4),)))
    gh.respond_json(["pr", "view", "4"], view("MERGED", 4, "c0ffee"))
    results = settle_superseded_pass(superseded_sources(gh, git), ledger, card_moves, 100.0)
    assert sorted(result.number for result in results) == [1, 5]
    assert sorted(call[2] for call in gh.calls_starting_with("pr", "comment")) == ["1", "5"]
    assert sorted(gh.calls_starting_with("pr", "close")) == [["pr", "close", "1"], ["pr", "close", "5"]]
    assert sorted(git.calls_starting_with("push")) == [
        ["push", "origin", "--delete", "feature/five"],
        ["push", "origin", "--delete", "feature/one"],
    ]


def test_a_cross_repository_pull_request_never_deletes_an_origin_branch(
    ledger: LaunchLedger, card_moves: SlotCardMoves, git: ScriptedRunner
) -> None:
    gh = ScriptedRunner()
    gh.respond_json(["pr", "list"], [open_row(1, "main", "Closes #77", (superseded_by(2),), cross_repository=True)])
    gh.respond_json(["pr", "view", "2"], view("MERGED", 2, "c0ffee"))
    results = settle_superseded_pass(superseded_sources(gh, git), ledger, card_moves, 100.0)
    assert results == (ClosingResult(number=1, outcome=CLOSED_PRUNE_FAILED),)
    assert gh.calls_starting_with("pr", "close") == [["pr", "close", "1"]]
    assert git.calls == []


def test_a_rerun_after_the_final_comment_posts_no_second_comment(
    ledger: LaunchLedger, card_moves: SlotCardMoves, git: ScriptedRunner
) -> None:
    gh = chain_gh((superseded_by(3), closed_by_marker(4)), (superseded_by(4), closed_by_marker(4)))
    settle_superseded_pass(superseded_sources(gh, git), ledger, card_moves, 100.0)
    assert gh.calls_starting_with("pr", "comment") == []


def test_a_pull_request_without_a_structured_record_is_never_touched(
    ledger: LaunchLedger, card_moves: SlotCardMoves, git: ScriptedRunner
) -> None:
    gh = ScriptedRunner()
    gh.respond_json(["pr", "list"], [open_row(8, "feature/eight", "Superseded by #9 in prose", ("see #9",))])
    assert settle_superseded_pass(superseded_sources(gh, git), ledger, card_moves, 100.0) == ()
    assert gh.calls_starting_with("pr", "view") == []
    assert touched_numbers(gh) == set()
    assert git.calls == []


def closed_unmerged_gh() -> ScriptedRunner:
    gh = ScriptedRunner()
    gh.respond_json(["pr", "list"], [open_row(1, "feature/one", "Closes #77", (superseded_by(2),))])
    gh.respond_json(["pr", "view", "2"], view("CLOSED", 2))
    return gh


def test_a_closed_unmerged_replacement_parks_once_and_notifies_once(
    ledger: LaunchLedger, card_moves: SlotCardMoves, mover: RecordingMover, git: ScriptedRunner
) -> None:
    gh = closed_unmerged_gh()
    sources = superseded_sources(gh, git)
    assert settle_superseded_pass(sources, ledger, card_moves, 100.0) == (ClosingResult(number=1, outcome=PARKED),)
    assert settle_superseded_pass(sources, ledger, card_moves, 200.0) == ()
    assert mover.moves == [("77", COLUMN_READY)]
    assert notify_rows(ledger) == [
        {"kind": NOTIFY_ROW, "slot_id": "superseded:2", "entry_id": "superseded:2", "timestamp": 100.0}
    ]
    assert gh.calls_starting_with("pr", "close") == []
    assert git.calls == []


def test_a_new_settlement_on_the_same_ledger_writes_no_second_notification(
    tmp_path: Path, card_moves: SlotCardMoves, mover: RecordingMover, git: ScriptedRunner
) -> None:
    sources = superseded_sources(closed_unmerged_gh(), git)
    ledger_path = tmp_path / "launch-ledger.jsonl"
    SupersededSettlement(sources, LaunchLedger(ledger_path), card_moves).run(100.0)
    second_ledger = LaunchLedger(ledger_path)
    assert SupersededSettlement(sources, second_ledger, card_moves).run(200.0) == ()
    assert len(notify_rows(second_ledger)) == 1
    assert mover.moves == [("77", COLUMN_READY)]


def test_an_open_replacement_touches_nothing(
    ledger: LaunchLedger, card_moves: SlotCardMoves, mover: RecordingMover, git: ScriptedRunner
) -> None:
    gh = ScriptedRunner()
    gh.respond_json(["pr", "list"], [open_row(1, "feature/one", "Closes #77", (superseded_by(2),))])
    gh.respond_json(["pr", "view", "2"], view("OPEN", 2))
    results = settle_superseded_pass(superseded_sources(gh, git), ledger, card_moves, 100.0)
    assert results == (ClosingResult(number=1, outcome=WAITING),)
    assert touched_numbers(gh) == set()
    assert git.calls == []
    assert mover.moves == []
    assert ledger.rows() == []


def test_a_failed_listing_returns_nothing_and_touches_nothing(
    ledger: LaunchLedger, card_moves: SlotCardMoves, git: ScriptedRunner
) -> None:
    gh = ScriptedRunner()
    gh.respond(["pr", "list"], returncode=1, stderr="api down")
    assert settle_superseded_pass(superseded_sources(gh, git), ledger, card_moves, 100.0) == ()
    assert len(gh.calls) == 1
    assert gh.calls[0][:2] == ["pr", "list"]
    assert git.calls == []
    assert ledger.rows() == []


def test_an_unreadable_replacement_is_skipped(
    ledger: LaunchLedger, card_moves: SlotCardMoves, git: ScriptedRunner
) -> None:
    gh = closed_unmerged_gh()
    gh.respond(["pr", "view", "2"], returncode=1)
    assert settle_superseded_pass(superseded_sources(gh, git), ledger, card_moves, 100.0) == ()
    assert ledger.rows() == []
