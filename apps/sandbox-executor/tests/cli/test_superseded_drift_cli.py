from __future__ import annotations

import functools
import json
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import cli
from sandbox_executor.cli.commands import discover
from sandbox_executor.cli.commands import superseded_drift as superseded_drift_command
from sandbox_executor.orchestration.superseded_pr_settlement import REPLACEMENT_MERGED

_SUPERSEDED_ROW = {
    "number": 10,
    "headRefName": "I-1730/P-1/E-1/_",
    "body": "Closes #1730",
    "comments": [{"body": "<!-- holon-pr-superseded-by:#11 -->"}],
    "files": [{"path": "apps/sandbox-executor/src/example.py"}],
    "isDraft": False,
    "isCrossRepository": False,
}
_PLAIN_ROW = {**_SUPERSEDED_ROW, "number": 12, "comments": []}


class ScriptedGh:
    def __init__(self, open_rows: list[dict[str, Any]] | None, views: Mapping[int, dict[str, Any] | None]) -> None:
        self.open_rows = open_rows
        self.views = views
        self.calls: list[tuple[tuple[str, ...], Path]] = []

    def __call__(self, args: Sequence[str], worktree: Path) -> subprocess.CompletedProcess[str]:
        self.calls.append((tuple(args), worktree))
        payload = self.open_rows if args[1] == "list" else self.views.get(int(args[2]))
        if payload is None:
            return subprocess.CompletedProcess(["gh", *args], 1, "", "gh failed")
        return subprocess.CompletedProcess(["gh", *args], 0, json.dumps(payload), "")


def _view(state: str) -> dict[str, Any]:
    return {"state": state, "url": "https://example.test/pull/11", "mergeCommit": {"oid": "abc"}, "comments": []}


def _install(monkeypatch: pytest.MonkeyPatch, gh: ScriptedGh) -> ScriptedGh:
    monkeypatch.setattr(
        superseded_drift_command, "worktree_runner", lambda tool, worktree: functools.partial(gh, worktree=worktree)
    )
    return gh


def _run(tmp_path: Path, *argv: str) -> int:
    args = cli.build_parser().parse_args(["superseded-drift", "--target-worktree", str(tmp_path), *argv])
    return args._run(args)


def test_a_clean_list_returns_zero_and_prints_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _install(monkeypatch, ScriptedGh([_PLAIN_ROW], {}))

    assert _run(tmp_path) == superseded_drift_command.EXIT_CLEAN
    assert capsys.readouterr() == ("", "")


def test_a_merged_replacement_returns_one_and_prints_the_drift(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _install(monkeypatch, ScriptedGh([_SUPERSEDED_ROW], {11: _view("MERGED")}))

    assert _run(tmp_path) == superseded_drift_command.EXIT_DRIFT
    assert capsys.readouterr().out == "pull request #10 is superseded by #11, which is merged\n"


def test_a_closed_unmerged_replacement_returns_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _install(monkeypatch, ScriptedGh([_SUPERSEDED_ROW], {11: _view("CLOSED")}))

    assert _run(tmp_path) == superseded_drift_command.EXIT_DRIFT
    assert capsys.readouterr().out == "pull request #10 is superseded by #11, which is closed without merging\n"


def test_an_open_replacement_returns_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _install(monkeypatch, ScriptedGh([_SUPERSEDED_ROW], {11: _view("OPEN")}))

    assert _run(tmp_path) == superseded_drift_command.EXIT_CLEAN
    assert capsys.readouterr() == ("", "")


def test_an_unreadable_replacement_returns_two_and_reports_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _install(monkeypatch, ScriptedGh([_SUPERSEDED_ROW], {11: None}))

    assert _run(tmp_path) == superseded_drift_command.EXIT_UNREADABLE
    assert capsys.readouterr() == ("", "superseded-drift: cannot read the state of #11\n")


def test_a_failed_listing_raises_system_exit_with_the_message(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _install(monkeypatch, ScriptedGh(None, {}))

    with pytest.raises(SystemExit) as raised:
        _run(tmp_path)

    assert raised.value.code == "superseded-drift: cannot list open pull requests"


def test_json_prints_the_drift_payload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _install(monkeypatch, ScriptedGh([_SUPERSEDED_ROW], {11: _view("MERGED")}))

    assert _run(tmp_path, "--json") == superseded_drift_command.EXIT_DRIFT
    assert json.loads(capsys.readouterr().out) == {
        "drift": [{"card_id": "1730", "superseded": 10, "replacement": 11, "replacement_state": REPLACEMENT_MERGED}],
        "unreadable": [],
    }


def test_only_pull_request_list_and_view_reads_reach_gh_in_the_target_worktree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gh = _install(monkeypatch, ScriptedGh([_SUPERSEDED_ROW, _PLAIN_ROW], {11: _view("MERGED")}))

    _run(tmp_path)

    assert [args[:2] for args, _ in gh.calls] == [("pr", "list"), ("pr", "view")]
    assert {worktree for _, worktree in gh.calls} == {tmp_path}


def test_the_command_is_discovered_and_wired_into_the_parser() -> None:
    names = [module.__name__.rsplit(".", 1)[-1] for module in discover()]
    args = cli.build_parser().parse_args(["superseded-drift"])

    assert "superseded_drift" in names
    assert args.target_worktree == "."
    assert args._run is superseded_drift_command.run
