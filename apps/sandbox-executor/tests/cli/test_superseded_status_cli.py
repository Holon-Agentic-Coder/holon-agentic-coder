from __future__ import annotations

import functools
import json
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import cli
from sandbox_executor.cli.commands import superseded_status as superseded_status_command
from sandbox_executor.orchestration.superseded_pr_settlement import REPLACEMENT_OPEN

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
        superseded_status_command, "worktree_runner", lambda tool, worktree: functools.partial(gh, worktree=worktree)
    )
    return gh


def _run(tmp_path: Path, *argv: str) -> int:
    args = cli.build_parser().parse_args(["superseded-status", "--target-worktree", str(tmp_path), *argv])
    return args._run(args)


def test_a_superseded_pull_request_is_listed_with_its_open_replacement(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _install(monkeypatch, ScriptedGh([_SUPERSEDED_ROW, _PLAIN_ROW], {11: _view("OPEN")}))

    assert _run(tmp_path) == superseded_status_command.EXIT_OK
    assert capsys.readouterr() == ("pull request #10 is superseded by #11, which is open\n", "")


def test_a_merged_and_a_closed_replacement_are_described(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    second = {**_SUPERSEDED_ROW, "number": 9, "comments": [{"body": "<!-- holon-pr-superseded-by:#13 -->"}]}
    _install(monkeypatch, ScriptedGh([_SUPERSEDED_ROW, second], {11: _view("MERGED"), 13: _view("CLOSED")}))

    assert _run(tmp_path) == superseded_status_command.EXIT_OK
    assert capsys.readouterr().out == (
        "pull request #9 is superseded by #13, which is closed without merging\n"
        "pull request #10 is superseded by #11, which is merged\n"
    )


def test_json_output_lists_the_rows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _install(monkeypatch, ScriptedGh([_SUPERSEDED_ROW], {11: _view("OPEN")}))

    assert _run(tmp_path, "--json") == superseded_status_command.EXIT_OK
    assert json.loads(capsys.readouterr().out) == {
        "superseded": [{"card_id": "1730", "superseded": 10, "replacement": 11, "replacement_state": REPLACEMENT_OPEN}]
    }


def test_nothing_superseded_prints_nothing_and_returns_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = _install(monkeypatch, ScriptedGh([_PLAIN_ROW], {}))

    assert _run(tmp_path) == superseded_status_command.EXIT_OK
    assert capsys.readouterr() == ("", "")
    assert [args[:2] for args, _ in gh.calls] == [("pr", "list")]


def test_an_unreadable_listing_exits_with_the_message(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _install(monkeypatch, ScriptedGh(None, {}))

    with pytest.raises(SystemExit, match=r"^superseded-status: cannot list open pull requests$"):
        _run(tmp_path)


def test_the_command_never_comments_closes_or_prunes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    gh = _install(monkeypatch, ScriptedGh([_SUPERSEDED_ROW, _PLAIN_ROW], {11: _view("MERGED")}))

    _run(tmp_path)

    assert [args[:2] for args, _ in gh.calls] == [("pr", "list"), ("pr", "view")]
    assert {worktree for _, worktree in gh.calls} == {tmp_path}
