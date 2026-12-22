from __future__ import annotations

import functools
import json
import shutil
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.cli import main as cli_main
from sandbox_executor.cli.commands import ledger as ledger_command
from sandbox_executor.flow.ledger_in_flight_rows import read_in_flight_ledger_rows
from sandbox_executor.ledger import query_ledger
from sandbox_executor.ledger.sourced_rows import SOURCE_CANONICAL, SOURCE_IN_FLIGHT

from tests.flow.helpers import OTHER_HEAD, FakeGh
from tests.test_ledger_sourced_rows import (
    CHECKED_OUT_BRANCH,
    EXECUTIONS,
    HEAD_ONLY_NEEDLE,
    OTHER_PULL_REQUEST,
    OTHER_REF,
    PROMOTABLE_ROW,
    UNFETCHED_HEAD,
    SourceLabel,
    ThreeSourceLedgers,
    UndecodableDiffGh,
    build_three_source_ledgers,
)

Row = dict[str, Any]
LABEL_KEYS = ("source", "source_branch")


@dataclass(frozen=True)
class QueryRun:
    exit_code: int
    stdout: str
    stderr: str
    rows: list[Row]

    def labels(self) -> dict[str, SourceLabel]:
        return {row["action_id"]: (row["source"], row["source_branch"]) for row in self.rows}

    def stored_rows(self) -> list[Row]:
        return [{key: value for key, value in row.items() if key not in LABEL_KEYS} for row in self.rows]

    def warning_lines(self) -> list[str]:
        lines = self.stderr.splitlines()
        assert all(line.startswith("Warning: ") for line in lines), lines
        return lines


def run_query(capsys: pytest.CaptureFixture[str], worktree: Path | None, *options: str) -> QueryRun:
    target_worktree = [] if worktree is None else ["--target-worktree", str(worktree)]
    with pytest.raises(SystemExit) as exit_info:
        cli_main(["ledger", "query", *target_worktree, *options])
    captured = capsys.readouterr()
    exit_code = int(exit_info.value.code or 0)
    rows = json.loads(captured.out) if "--json" in options and exit_code == 0 else []
    return QueryRun(exit_code, captured.out, captured.err, rows)


def read_with_fake_runners(monkeypatch: pytest.MonkeyPatch, ledgers: ThreeSourceLedgers) -> None:
    reader = functools.partial(read_in_flight_ledger_rows, run_gh=ledgers.gh, git=ledgers.git)
    monkeypatch.setattr(ledger_command, "read_in_flight_ledger_rows", reader)


def on_checked_out_branch(labels: dict[str, SourceLabel]) -> dict[str, SourceLabel]:
    return {action_id: label for action_id, label in labels.items() if label[0] != SOURCE_IN_FLIGHT}


@pytest.fixture
def ledgers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ThreeSourceLedgers:
    built = build_three_source_ledgers(tmp_path)
    read_with_fake_runners(monkeypatch, built)
    return built


def test_json_labels_every_row_with_its_source_and_branch(
    ledgers: ThreeSourceLedgers, capsys: pytest.CaptureFixture[str]
) -> None:
    run = run_query(capsys, ledgers.worktree, "--json")
    assert (run.exit_code, run.stderr) == (0, "")
    assert run.labels() == ledgers.expected_labels
    assert len(run.rows) == len(ledgers.expected_labels)
    assert all(tuple(row)[-2:] == LABEL_KEYS for row in run.rows)
    assert ledgers.git.commands() == {"symbolic-ref", "rev-parse", "show"}


def test_table_shows_the_source_and_branch_columns(
    ledgers: ThreeSourceLedgers, capsys: pytest.CaptureFixture[str]
) -> None:
    run = run_query(capsys, ledgers.worktree)
    header, _separator, *lines = run.stdout.splitlines()
    assert (run.exit_code, run.stderr) == (0, "")
    assert header.rstrip(" |").endswith("| Source    | Branch")
    assert len(lines) == len(ledgers.expected_labels)
    assert [OTHER_HEAD in line for line in lines].count(True) == 3
    assert all(f"| {SOURCE_IN_FLIGHT} | {OTHER_HEAD} |" in line for line in lines if OTHER_HEAD in line)


def test_a_promoted_row_is_printed_once_as_canonical(
    ledgers: ThreeSourceLedgers, capsys: pytest.CaptureFixture[str]
) -> None:
    ledgers.promote_to_canonical(PROMOTABLE_ROW)
    run = run_query(capsys, ledgers.worktree, "--json")
    promoted = {PROMOTABLE_ROW["action_id"]: (SOURCE_CANONICAL, CHECKED_OUT_BRANCH)}
    assert run.labels() == {**ledgers.expected_labels, **promoted}
    assert len(run.rows) == len(ledgers.expected_labels)


def test_no_in_flight_prints_the_previous_rows_and_makes_no_gh_call(
    ledgers: ThreeSourceLedgers, capsys: pytest.CaptureFixture[str]
) -> None:
    run = run_query(capsys, ledgers.worktree, "--json", "--no-in-flight")
    assert (run.exit_code, run.stderr) == (0, "")
    assert ledgers.gh.calls == []
    assert run.labels() == on_checked_out_branch(ledgers.expected_labels)
    assert run.stored_rows() == query_ledger(ledgers.ledger_paths[EXECUTIONS])


def test_failed_discovery_still_prints_canonical_and_pending_rows(
    ledgers: ThreeSourceLedgers, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    read_with_fake_runners(monkeypatch, replace(ledgers, gh=FakeGh([], {}, fail=True)))
    run = run_query(capsys, ledgers.worktree, "--json")
    assert run.exit_code == 0
    assert run.labels() == on_checked_out_branch(ledgers.expected_labels)
    (warning,) = run.warning_lines()
    assert "HTTP 502" in warning


def test_an_unfetched_head_is_reported_and_the_fetched_rows_are_printed(
    ledgers: ThreeSourceLedgers, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    unfetched_pull_request = {"number": 9, "headRefName": UNFETCHED_HEAD, "baseRefName": "main"}
    gh = FakeGh([OTHER_PULL_REQUEST, unfetched_pull_request], {7: [], 9: []})
    read_with_fake_runners(monkeypatch, replace(ledgers, gh=gh))
    run = run_query(capsys, ledgers.worktree, "--json")
    assert run.exit_code == 0
    assert run.labels() == ledgers.expected_labels
    (warning,) = run.warning_lines()
    assert UNFETCHED_HEAD in warning and "git fetch" in warning


def test_a_non_utf8_head_fragment_is_reported_and_canonical_and_pending_rows_are_printed(
    ledgers: ThreeSourceLedgers, capsys: pytest.CaptureFixture[str]
) -> None:
    ledgers.git.undecodable_refs.add(OTHER_REF)
    run = run_query(capsys, ledgers.worktree, "--json")
    assert run.exit_code == 0
    assert run.labels() == on_checked_out_branch(ledgers.expected_labels)
    (warning,) = run.warning_lines()
    assert OTHER_HEAD in warning and "not UTF-8 text" in warning


def test_a_non_utf8_pull_request_diff_is_reported_and_canonical_and_pending_rows_are_printed(
    ledgers: ThreeSourceLedgers, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    read_with_fake_runners(monkeypatch, replace(ledgers, gh=UndecodableDiffGh([OTHER_PULL_REQUEST], {})))
    run = run_query(capsys, ledgers.worktree, "--json")
    assert run.exit_code == 0
    assert run.labels() == on_checked_out_branch(ledgers.expected_labels)
    (warning,) = run.warning_lines()
    assert "not UTF-8 text" in warning and "only canonical and pending rows are shown" in warning


def test_filters_and_limit_reach_in_flight_rows(
    ledgers: ThreeSourceLedgers, capsys: pytest.CaptureFixture[str]
) -> None:
    run = run_query(capsys, ledgers.worktree, "--json", "--query", HEAD_ONLY_NEEDLE)
    assert run.labels() == {"A-head-only": (SOURCE_IN_FLIGHT, OTHER_HEAD)}
    assert len(run_query(capsys, ledgers.worktree, "--json", "--limit", "1").rows) == 1
    calibrations = run_query(capsys, ledgers.worktree, "--json", "--origin", "calibration", "--in-flight")
    assert [row["source"] for row in calibrations.rows] == ["canonical", "pending", "in-flight"]


@pytest.fixture
def ledger_copy(ledgers: ThreeSourceLedgers, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    def unreachable_reader(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a ledger file outside the target worktree's ledger directory has no in-flight rows")

    monkeypatch.setattr(ledger_command, "read_in_flight_ledger_rows", unreachable_reader)
    copies = tmp_path / "copies"
    copies.mkdir()
    return str(shutil.copyfile(ledgers.ledger_paths[EXECUTIONS], copies / "executions.jsonl"))


@pytest.mark.parametrize("names_the_fixture_worktree", [False, True], ids=["default-worktree", "fixture-worktree"])
def test_a_ledger_copy_outside_the_worktree_is_read_as_canonical_only(
    ledgers: ThreeSourceLedgers, ledger_copy: str, capsys: pytest.CaptureFixture[str], names_the_fixture_worktree: bool
) -> None:
    worktree = ledgers.worktree if names_the_fixture_worktree else None
    run = run_query(capsys, worktree, "--json", "--ledger-file", ledger_copy)
    assert (run.exit_code, run.stderr) == (0, "")
    assert {(row["source"], row["source_branch"]) for row in run.rows} == {(SOURCE_CANONICAL, "")}
    assert run.stored_rows() == query_ledger(ledger_copy)
    assert ledgers.gh.calls == [] and ledgers.git.calls == []


def test_explicit_in_flight_on_a_ledger_copy_warns_once(
    ledgers: ThreeSourceLedgers, ledger_copy: str, capsys: pytest.CaptureFixture[str]
) -> None:
    run = run_query(capsys, None, "--json", "--in-flight", "--ledger-file", ledger_copy)
    assert run.exit_code == 0
    assert run.stored_rows() == query_ledger(ledger_copy)
    (warning,) = run.warning_lines()
    assert "--in-flight has no effect" in warning
