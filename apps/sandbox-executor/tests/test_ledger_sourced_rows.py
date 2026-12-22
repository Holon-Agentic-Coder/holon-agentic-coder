from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow.ledger_in_flight_rows import InFlightLedgerRows, read_in_flight_ledger_rows
from sandbox_executor.ledger import format_query_results_table, query_ledger, read_merged_rows
from sandbox_executor.ledger.fragments import LEDGER_DIR_REL, LEDGER_NAMES, pending_rel_dir
from sandbox_executor.ledger.sourced_rows import (
    SOURCE_BRANCH_KEY,
    SOURCE_CANONICAL,
    SOURCE_IN_FLIGHT,
    SOURCE_KEY,
    SOURCE_PENDING,
    SourcedRow,
    format_sourced_rows_table,
    query_sourced_rows,
    read_sourced_rows,
    sourced_rows_json,
    worktree_ledger_name,
)

from tests.flow.helpers import OTHER_HEAD, FakeGh
from tests.shallow_wrapper_helpers import write_json_lines

Row = dict[str, Any]
SourceLabel = tuple[str, str]

CHECKED_OUT_BRANCH = "main"
OWN_ROOT = "I-100-own"
OWN_PLAN_ID = "P-101-own"
OWN_PLAN_BRANCH = f"{OWN_ROOT}/{OWN_PLAN_ID}/_"
OTHER_ROOT = "I-200-other"
OTHER_REF = f"refs/remotes/origin/{OTHER_HEAD}"
UNFETCHED_HEAD = "I-300-unfetched/P-301-plan/E-302-execution/_"
EXECUTIONS = "executions.jsonl"
PLANS = "plans.jsonl"
HEAD_ONLY_NEEDLE = "needle"
OTHER_PULL_REQUEST = {"number": 7, "headRefName": OTHER_HEAD, "baseRefName": "main"}


def action_row(action_id: str, minute: int, **fields: Any) -> Row:
    return {
        "entry_type": "action",
        "action_id": action_id,
        "action": f"work on {action_id}",
        "category": "code",
        "outcome": "success",
        "plan_branch": OWN_PLAN_BRANCH,
        "created_at": f"2026-12-01T00:{minute:02d}:00.000000Z",
        **fields,
    }


def calibration_row(action_id: str, minute: int) -> Row:
    return action_row(
        action_id,
        minute,
        category="doc",
        labels=["calibration"],
        action_origin="calibration",
        predicted_metrics={"p_success": 0.8, "entropy": 2.0, "impact": 50.0, "cost": 5.0, "learning_value": 2.0},
        actual_metrics={"ev": 30.0 + minute},
    )


def plan_row(revision: int) -> Row:
    return {
        "plan_id": OWN_PLAN_ID,
        "intent_branch": f"{OWN_ROOT}/_",
        "ledger_revision": revision,
        "created_at": f"2026-12-01T01:{revision:02d}:00.000000Z",
        "p_success": 0.8,
        "entropy": 2.0,
        "impact": 40.0 + 10.0 * revision,
        "cost": 5.0,
        "learning_value": 2.0,
        "ev": 20.0 + revision,
        "touch_set": [{"path": f"src/revision_{revision}.py"}],
    }


def fragment_rel_path(ledger_name: str, root: str) -> str:
    return f"{pending_rel_dir(ledger_name)}/{root}.jsonl"


class FakeGitTree:
    def __init__(self, branch: str = CHECKED_OUT_BRANCH) -> None:
        self.branch = branch
        self.files_by_ref: dict[str, dict[str, str]] = {}
        self.undecodable_refs: set[str] = set()
        self.calls: list[tuple[list[str], str]] = []

    def __call__(self, args: list[str], cwd: str = "", check: bool = False) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(args), cwd))
        returncode, stdout = self._answer(list(args))
        return subprocess.CompletedProcess(["git", *args], returncode, stdout, "")

    def _answer(self, args: list[str]) -> tuple[int, str]:
        match args:
            case ["symbolic-ref", "--short", "-q", "HEAD"]:
                return (0, f"{self.branch}\n") if self.branch else (1, "")
            case ["rev-parse", "--verify", "--quiet", commit]:
                return (0, "0" * 40 + "\n") if commit.removesuffix("^{commit}") in self.files_by_ref else (1, "")
            case ["ls-tree", "-r", "--name-only", ref, "--", directory]:
                paths = sorted(path for path in self.files_by_ref.get(ref, {}) if path.startswith(directory))
                return 0, "".join(f"{path}\n" for path in paths)
            case ["show", ref_and_path]:
                ref, _, path = ref_and_path.partition(":")
                if ref in self.undecodable_refs:
                    raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
                text = self.files_by_ref.get(ref, {}).get(path)
                return (128, "") if text is None else (0, text)
        raise AssertionError(f"git command is not a read of an already fetched ref: {args}")

    def commands(self) -> set[str]:
        return {args[0] for args, _cwd in self.calls}


class UndecodableDiffGh(FakeGh):
    def __call__(self, args: list[str], cwd: str) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["pr", "diff"]:
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        return super().__call__(args, cwd)


IN_ALL_THREE = action_row("A-in-all-three", 2)
PENDING_AND_HEAD = action_row("A-pending-and-head", 5)
PROMOTABLE_ROW = action_row("A-head-promotable", 8)
CANONICAL_EXECUTION_ROWS = [
    action_row("A-canonical-only", 1),
    IN_ALL_THREE,
    calibration_row("A-calibration-canonical", 3),
]
PENDING_EXECUTION_ROWS = [
    IN_ALL_THREE,
    action_row("A-pending-only", 4, outcome="failure", target="src/pending.py"),
    PENDING_AND_HEAD,
    calibration_row("A-calibration-pending", 6),
]
HEAD_EXECUTION_ROWS = [
    IN_ALL_THREE,
    PENDING_AND_HEAD,
    action_row("A-head-only", 7, action=f"{HEAD_ONLY_NEEDLE} on the other head"),
    PROMOTABLE_ROW,
    calibration_row("A-calibration-head", 9),
]
_ON_CHECKED_OUT_BRANCH = {
    SOURCE_CANONICAL: ("A-canonical-only", "A-in-all-three", "A-calibration-canonical"),
    SOURCE_PENDING: ("A-pending-only", "A-pending-and-head", "A-calibration-pending"),
}
EXPECTED_LABELS: dict[str, SourceLabel] = {
    **{
        action_id: (source, CHECKED_OUT_BRANCH)
        for source, action_ids in _ON_CHECKED_OUT_BRANCH.items()
        for action_id in action_ids
    },
    **dict.fromkeys(("A-head-only", "A-head-promotable", "A-calibration-head"), (SOURCE_IN_FLIGHT, OTHER_HEAD)),
}


@dataclass(frozen=True)
class ThreeSourceLedgers:
    worktree: Path
    git: FakeGitTree
    gh: FakeGh
    expected_labels: dict[str, SourceLabel]
    ledger_paths: dict[str, str]

    def in_flight(
        self, ledger_name: str = EXECUTIONS, *, discover: bool = True, gh: FakeGh | None = None
    ) -> InFlightLedgerRows:
        runners = {"run_gh": gh or self.gh, "git": self.git}
        return read_in_flight_ledger_rows(str(self.worktree), ledger_name, discover=discover, **runners)

    def promote_to_canonical(self, row: Row) -> None:
        with open(self.ledger_paths[EXECUTIONS], "a", encoding="utf-8") as canonical:
            canonical.write(json.dumps(row) + "\n")


def build_three_source_ledgers(tmp_path: Path) -> ThreeSourceLedgers:
    worktree = tmp_path / "worktree"
    write_json_lines(worktree / LEDGER_DIR_REL / EXECUTIONS, CANONICAL_EXECUTION_ROWS)
    write_json_lines(worktree / fragment_rel_path(EXECUTIONS, OWN_ROOT), PENDING_EXECUTION_ROWS)
    write_json_lines(worktree / LEDGER_DIR_REL / PLANS, [plan_row(1)])
    write_json_lines(worktree / fragment_rel_path(PLANS, OWN_ROOT), [plan_row(2)])
    git = FakeGitTree()
    git.files_by_ref[OTHER_REF] = {
        fragment_rel_path(EXECUTIONS, OTHER_ROOT): "".join(json.dumps(row) + "\n" for row in HEAD_EXECUTION_ROWS),
        fragment_rel_path(PLANS, OTHER_ROOT): json.dumps(plan_row(3)) + "\n",
    }
    ledger_paths = {name: str(worktree / LEDGER_DIR_REL / name) for name in LEDGER_NAMES}
    gh = FakeGh([OTHER_PULL_REQUEST], {7: []})
    return ThreeSourceLedgers(worktree, git, gh, dict(EXPECTED_LABELS), ledger_paths)


ledgers = pytest.fixture(build_three_source_ledgers)


def labels_by_action_id(rows: list[SourcedRow]) -> dict[str, SourceLabel]:
    return {sourced.row["action_id"]: (sourced.source, sourced.branch) for sourced in rows}


def stored_rows(rows: list[SourcedRow]) -> list[Row]:
    return [sourced.row for sourced in rows]


def test_each_row_is_shown_once_under_its_first_source(ledgers: ThreeSourceLedgers) -> None:
    rows = read_sourced_rows(ledgers.ledger_paths[EXECUTIONS], CHECKED_OUT_BRANCH, {OTHER_HEAD: HEAD_EXECUTION_ROWS})
    assert labels_by_action_id(rows) == ledgers.expected_labels
    assert len(rows) == len(ledgers.expected_labels)


_EARLY, _MIDDLE, _LATE = action_row("A-early", 1), action_row("A-middle", 2), action_row("A-late", 3)
MERGE_LAYOUTS: dict[str, tuple[str, list[Row] | None, list[Row] | None]] = {
    "canonical-only": (LEDGER_DIR_REL, [_EARLY, _MIDDLE], None),
    "fragment-only": (LEDGER_DIR_REL, None, [_MIDDLE, _LATE]),
    "canonical-and-fragment": (LEDGER_DIR_REL, [_EARLY, _LATE], [_MIDDLE, _EARLY]),
    "outside-a-ledger-directory": ("copies", [_EARLY, _MIDDLE], [_LATE]),
}


@pytest.mark.parametrize("layout", MERGE_LAYOUTS.values(), ids=MERGE_LAYOUTS.keys())
def test_without_in_flight_rows_the_sequence_is_the_merged_readers(
    tmp_path: Path, layout: tuple[str, list[Row] | None, list[Row] | None]
) -> None:
    ledger_dir_rel, canonical_rows, fragment_rows = layout
    ledger_path = tmp_path / ledger_dir_rel / EXECUTIONS
    if canonical_rows is not None:
        write_json_lines(ledger_path, canonical_rows)
    if fragment_rows is not None:
        write_json_lines(ledger_path.parent / "pending" / "executions" / f"{OWN_ROOT}.jsonl", fragment_rows)
    rows = read_sourced_rows(str(ledger_path), CHECKED_OUT_BRANCH, {})
    assert stored_rows(rows) == read_merged_rows(str(ledger_path))
    assert rows and {sourced.source for sourced in rows} <= {SOURCE_CANONICAL, SOURCE_PENDING}


def test_dropping_in_flight_rows_leaves_the_merged_readers_sequence(ledgers: ThreeSourceLedgers) -> None:
    on_checked_out_branch = [
        sourced
        for sourced in read_sourced_rows(
            ledgers.ledger_paths[EXECUTIONS], CHECKED_OUT_BRANCH, {OTHER_HEAD: HEAD_EXECUTION_ROWS}
        )
        if sourced.source != SOURCE_IN_FLIGHT
    ]
    assert stored_rows(on_checked_out_branch) == read_merged_rows(ledgers.ledger_paths[EXECUTIONS])


def test_a_promoted_row_is_shown_once_as_canonical(ledgers: ThreeSourceLedgers) -> None:
    ledgers.promote_to_canonical(PROMOTABLE_ROW)
    rows = read_sourced_rows(ledgers.ledger_paths[EXECUTIONS], CHECKED_OUT_BRANCH, {OTHER_HEAD: HEAD_EXECUTION_ROWS})
    promoted = {PROMOTABLE_ROW["action_id"]: (SOURCE_CANONICAL, CHECKED_OUT_BRANCH)}
    assert labels_by_action_id(rows) == {**ledgers.expected_labels, **promoted}
    assert len(rows) == len(ledgers.expected_labels)


def test_a_row_on_two_heads_belongs_to_the_first_head_in_mapping_order(tmp_path: Path) -> None:
    ledger_path = tmp_path / LEDGER_DIR_REL / EXECUTIONS
    write_json_lines(ledger_path, [_EARLY])
    in_flight = {"head/first": [_MIDDLE], "head/second": [_MIDDLE, _LATE]}
    assert labels_by_action_id(read_sourced_rows(str(ledger_path), CHECKED_OUT_BRANCH, in_flight)) == {
        "A-early": (SOURCE_CANONICAL, CHECKED_OUT_BRANCH),
        "A-middle": (SOURCE_IN_FLIGHT, "head/first"),
        "A-late": (SOURCE_IN_FLIGHT, "head/second"),
    }


QUERY_FILTERS: dict[str, dict[str, Any]] = {
    "no-filter": {},
    "entry-type": {"entry_type": "action"},
    "category": {"category": "doc"},
    "labels": {"labels": "calibration"},
    "target": {"target": "src/pending"},
    "outcome": {"outcome": "failure"},
    "origin": {"origin": "calibration"},
    "text-query": {"query": "calibration"},
    "limit-2": {"limit": 2},
    "limit-0": {"limit": 0},
    "combined": {"entry_type": "action", "origin": "calibration", "limit": 1},
}


@pytest.mark.parametrize("filters", QUERY_FILTERS.values(), ids=QUERY_FILTERS.keys())
def test_query_without_in_flight_rows_returns_what_query_ledger_returns(
    ledgers: ThreeSourceLedgers, filters: dict[str, Any]
) -> None:
    rows = query_sourced_rows(ledgers.ledger_paths[EXECUTIONS], CHECKED_OUT_BRANCH, {}, **filters)
    assert stored_rows(rows) == query_ledger(ledgers.ledger_paths[EXECUTIONS], **filters)
    assert rows


def test_a_misspelt_filter_raises_type_error(ledgers: ThreeSourceLedgers) -> None:
    with pytest.raises(TypeError):
        query_sourced_rows(ledgers.ledger_paths[EXECUTIONS], CHECKED_OUT_BRANCH, {}, catgory="code")


def test_filters_and_limit_apply_to_rows_of_every_source(ledgers: ThreeSourceLedgers) -> None:
    path, in_flight = ledgers.ledger_paths[EXECUTIONS], {OTHER_HEAD: HEAD_EXECUTION_ROWS}
    matching = query_sourced_rows(path, CHECKED_OUT_BRANCH, in_flight, query=HEAD_ONLY_NEEDLE)
    assert labels_by_action_id(matching) == {"A-head-only": (SOURCE_IN_FLIGHT, OTHER_HEAD)}
    calibrations = query_sourced_rows(path, CHECKED_OUT_BRANCH, in_flight, origin="calibration")
    assert [sourced.source for sourced in calibrations] == [SOURCE_CANONICAL, SOURCE_PENDING, SOURCE_IN_FLIGHT]
    every_row = read_sourced_rows(path, CHECKED_OUT_BRANCH, in_flight)
    assert every_row[-1].source == SOURCE_IN_FLIGHT
    assert query_sourced_rows(path, CHECKED_OUT_BRANCH, in_flight, limit=len(every_row) - 1) == every_row[:-1]


def test_json_objects_keep_the_stored_row_and_append_the_two_labels() -> None:
    stored = {"branch": "I-1-stored/_", "intent_id": "I-1-stored", "entry_type": "summary"}
    (labelled,) = sourced_rows_json([SourcedRow(stored, SOURCE_IN_FLIGHT, OTHER_HEAD)])
    assert (SOURCE_KEY, SOURCE_BRANCH_KEY) == ("source", "source_branch")
    assert list(labelled) == [*stored, SOURCE_KEY, SOURCE_BRANCH_KEY]
    assert labelled == {**stored, SOURCE_KEY: SOURCE_IN_FLIGHT, SOURCE_BRANCH_KEY: OTHER_HEAD}
    assert labelled["branch"] == "I-1-stored/_" and SOURCE_KEY not in stored


def _cells(table_line: str) -> list[str]:
    return [cell.strip() for cell in table_line.strip("|").split("|")]


def test_table_appends_source_and_branch_to_the_existing_cells(ledgers: ThreeSourceLedgers) -> None:
    assert format_sourced_rows_table([]) == format_query_results_table([]) == "No matching ledger records found."
    rows = read_sourced_rows(ledgers.ledger_paths[EXECUTIONS], "", {OTHER_HEAD: HEAD_EXECUTION_ROWS})
    lines = format_sourced_rows_table(rows).splitlines()
    existing_lines = format_query_results_table(stored_rows(rows)).splitlines()
    assert _cells(lines[0])[-2:] == ["Source", "Branch"]
    assert [_cells(line)[:-2] for line in lines] == [_cells(line) for line in existing_lines]
    assert [tuple(_cells(line)[-2:]) for line in lines[2:]] == [
        (sourced.source, OTHER_HEAD if sourced.source == SOURCE_IN_FLIGHT else "-") for sourced in rows
    ]
    assert len({len(line) for line in lines}) == 1 and all(line.startswith("| ") for line in lines[:1] + lines[2:])


def test_only_the_worktrees_own_ledgers_have_a_worktree_ledger_name(
    ledgers: ThreeSourceLedgers, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = str(ledgers.worktree)
    assert [worktree_ledger_name(ledgers.ledger_paths[name], worktree) for name in LEDGER_NAMES] == list(LEDGER_NAMES)
    assert worktree_ledger_name(str(tmp_path / "copy" / EXECUTIONS), worktree) is None
    assert worktree_ledger_name(str(tmp_path / "other-worktree" / LEDGER_DIR_REL / EXECUTIONS), worktree) is None
    assert worktree_ledger_name(str(ledgers.worktree / LEDGER_DIR_REL / "notes.jsonl"), worktree) is None
    monkeypatch.chdir(ledgers.worktree)
    assert worktree_ledger_name(os.path.join(".", LEDGER_DIR_REL, PLANS), ".") == PLANS


def test_in_flight_reader_issues_only_read_only_git_commands(ledgers: ThreeSourceLedgers) -> None:
    worktree, gh_working_dirs = str(ledgers.worktree), []

    def recording_gh(args: list[str], cwd: str) -> subprocess.CompletedProcess[str]:
        gh_working_dirs.append(cwd)
        return ledgers.gh(args, cwd)

    in_flight = read_in_flight_ledger_rows(worktree, EXECUTIONS, run_gh=recording_gh, git=ledgers.git)
    assert in_flight == InFlightLedgerRows(CHECKED_OUT_BRANCH, {OTHER_HEAD: HEAD_EXECUTION_ROWS}, ())
    assert ledgers.git.calls == [
        (["symbolic-ref", "--short", "-q", "HEAD"], worktree),
        (["rev-parse", "--verify", "--quiet", f"{OTHER_REF}^{{commit}}"], worktree),
        (["show", f"{OTHER_REF}:{fragment_rel_path(EXECUTIONS, OTHER_ROOT)}"], worktree),
    ]
    assert [args[:2] for args in ledgers.gh.calls] == [["pr", "list"], ["pr", "diff"]]
    assert gh_working_dirs == [worktree, worktree]


def test_a_head_known_only_as_a_local_branch_is_read_from_refs_heads(ledgers: ThreeSourceLedgers) -> None:
    local_ref = f"refs/heads/{OTHER_HEAD}"
    ledgers.git.files_by_ref[local_ref] = ledgers.git.files_by_ref.pop(OTHER_REF)
    assert ledgers.in_flight().rows_by_branch == {OTHER_HEAD: HEAD_EXECUTION_ROWS}
    assert [args for args, _cwd in ledgers.git.calls][1:] == [
        ["rev-parse", "--verify", "--quiet", f"{OTHER_REF}^{{commit}}"],
        ["rev-parse", "--verify", "--quiet", f"{local_ref}^{{commit}}"],
        ["show", f"{local_ref}:{fragment_rel_path(EXECUTIONS, OTHER_ROOT)}"],
    ]


def test_a_pull_request_of_the_checked_out_root_intent_is_not_in_flight(ledgers: ThreeSourceLedgers) -> None:
    ledgers.git.branch = OTHER_HEAD
    assert ledgers.in_flight() == InFlightLedgerRows(OTHER_HEAD, {}, ())


def test_a_head_contributes_only_its_own_root_fragment(ledgers: ThreeSourceLedgers) -> None:
    inherited = json.dumps(action_row("A-inherited-from-target", 20)) + "\n"
    ledgers.git.files_by_ref[OTHER_REF][fragment_rel_path(EXECUTIONS, OWN_ROOT)] = inherited
    assert ledgers.in_flight().rows_by_branch == {OTHER_HEAD: HEAD_EXECUTION_ROWS}


def test_a_head_without_its_fragment_contributes_nothing_and_no_warning(ledgers: ThreeSourceLedgers) -> None:
    del ledgers.git.files_by_ref[OTHER_REF][fragment_rel_path(EXECUTIONS, OTHER_ROOT)]
    assert ledgers.in_flight() == InFlightLedgerRows(CHECKED_OUT_BRANCH, {}, ())


def test_failed_discovery_returns_one_warning_and_no_rows(ledgers: ThreeSourceLedgers) -> None:
    in_flight = ledgers.in_flight(gh=FakeGh([], {}, fail=True))
    assert (in_flight.current_branch, in_flight.rows_by_branch) == (CHECKED_OUT_BRANCH, {})
    (warning,) = in_flight.warnings
    assert "HTTP 502" in warning and "only canonical and pending rows are shown" in warning
    assert ledgers.git.commands() == {"symbolic-ref"}


def test_an_unfetched_head_is_named_in_one_warning(ledgers: ThreeSourceLedgers) -> None:
    unfetched_pull_request = {"number": 9, "headRefName": UNFETCHED_HEAD, "baseRefName": "main"}
    gh = FakeGh([unfetched_pull_request, OTHER_PULL_REQUEST], {7: [], 9: []})
    in_flight = ledgers.in_flight(gh=gh)
    assert in_flight.rows_by_branch == {OTHER_HEAD: HEAD_EXECUTION_ROWS}
    (warning,) = in_flight.warnings
    assert UNFETCHED_HEAD in warning and OTHER_HEAD not in warning and "git fetch" in warning


def test_a_head_whose_fragment_is_not_utf8_is_named_in_one_warning(ledgers: ThreeSourceLedgers) -> None:
    ledgers.git.undecodable_refs.add(OTHER_REF)
    in_flight = ledgers.in_flight()
    assert (in_flight.current_branch, in_flight.rows_by_branch) == (CHECKED_OUT_BRANCH, {})
    (warning,) = in_flight.warnings
    assert OTHER_HEAD in warning and "not UTF-8 text" in warning


def test_a_pull_request_diff_that_is_not_utf8_is_failed_discovery(ledgers: ThreeSourceLedgers) -> None:
    gh = UndecodableDiffGh([OTHER_PULL_REQUEST], {})
    in_flight = ledgers.in_flight(gh=gh)
    assert (in_flight.current_branch, in_flight.rows_by_branch) == (CHECKED_OUT_BRANCH, {})
    (warning,) = in_flight.warnings
    assert "not UTF-8 text" in warning and "only canonical and pending rows are shown" in warning
    assert ledgers.git.commands() == {"symbolic-ref"}


def test_without_discovery_only_the_checked_out_branch_is_resolved(ledgers: ThreeSourceLedgers) -> None:
    assert ledgers.in_flight(discover=False) == InFlightLedgerRows(CHECKED_OUT_BRANCH, {}, ())
    assert ledgers.gh.calls == [] and ledgers.git.commands() == {"symbolic-ref"}


def test_a_detached_head_has_no_branch_and_still_discovers(ledgers: ThreeSourceLedgers) -> None:
    ledgers.git.branch = ""
    assert ledgers.in_flight() == InFlightLedgerRows("", {OTHER_HEAD: HEAD_EXECUTION_ROWS}, ())


def test_a_row_on_another_open_pull_request_is_queried_without_a_checkout(ledgers: ThreeSourceLedgers) -> None:
    in_flight = ledgers.in_flight()
    rows = query_sourced_rows(
        ledgers.ledger_paths[EXECUTIONS], in_flight.current_branch, in_flight.rows_by_branch, query=HEAD_ONLY_NEEDLE
    )
    assert labels_by_action_id(rows) == {"A-head-only": (SOURCE_IN_FLIGHT, OTHER_HEAD)}
    assert ledgers.git.commands() == {"symbolic-ref", "rev-parse", "show"}
