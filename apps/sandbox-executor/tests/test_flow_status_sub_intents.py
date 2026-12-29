from __future__ import annotations

import json
from pathlib import Path

import pytest
from sandbox_executor.cli import main
from sandbox_executor.flow import sub_intent_records

from tests.flow.conftest import _flow_repos_template, flow_repos
from tests.flow.decomposition_fakes import child_branch, publish_child, publish_intent_row
from tests.flow.helpers import _git

__all__ = ["_flow_repos_template", "flow_repos"]

ROOT = "I-1-root/_"
PLAN = "I-1-root/P-2-CLA-CO5.5/_"
CHILD = child_branch(PLAN, 3)
OLD_CHILD = "I-1-root/P-2-CLA-CO5.5--1-lexer/_"
EXECUTION = "I-1-root/P-2-CLA-CO5.5/E-4-CLA-CO5.5/_"
NO_RUNS = "no flow runs recorded."


@pytest.fixture
def host(flow_repos: tuple[Path, Path]) -> Path:
    work, _origin = flow_repos
    publish_intent_row(work, ROOT, "main", slug="root", goal="Change the application")
    return work


def _status(capsys: pytest.CaptureFixture[str], worktree: Path, *args: str) -> list[str]:
    with pytest.raises(SystemExit) as exit_info:
        main(["flow-status", "--target-worktree", str(worktree), *args])
    assert exit_info.value.code == 0
    return capsys.readouterr().out.splitlines()


def test_every_plan_or_execution_node_with_a_record_is_shown_with_its_slug(host, capsys):
    publish_child(host, PLAN, ROOT, "whole-change", "The whole change works")
    publish_child(host, CHILD, PLAN, "parser", "The parser reads both forms")
    publish_child(host, EXECUTION, PLAN, "repair", "The build is green")

    assert _status(capsys, host) == [
        NO_RUNS,
        f'{EXECUTION}  sub_intent="repair"',
        f'{CHILD}  sub_intent="parser"',
        f'{PLAN}  sub_intent="whole-change"',
    ]


def test_a_branch_is_labelled_only_by_its_own_record(host, capsys):
    publish_child(host, PLAN, ROOT, "whole-change", "The whole change works")
    publish_intent_row(host, CHILD, PLAN, slug="parser", goal="The parser reads both forms")
    publish_intent_row(host, OLD_CHILD, PLAN, slug="lexer", goal="The lexer reads tokens")
    _git(host, "push", "-q", "origin", f"{CHILD}:refs/heads/{EXECUTION}")

    assert _status(capsys, host) == [NO_RUNS, f'{PLAN}  sub_intent="whole-change"']


def test_only_the_ledgers_of_matching_branches_are_read(host, capsys, monkeypatch):
    publish_intent_row(host, PLAN, ROOT, slug="parser", goal="The parser reads both forms")
    publish_child(host, CHILD, PLAN, "parser", "The parser reads both forms")
    read: list[str] = []
    read_rows = sub_intent_records.read_merged_rows_at_ref

    def recording_read(repo_dir: str, ref: str, ledger: str) -> list[dict]:
        read.append(ref)
        return read_rows(repo_dir, ref, ledger)

    monkeypatch.setattr(sub_intent_records, "read_merged_rows_at_ref", recording_read)

    assert _status(capsys, host / "src")[1:] == [f'{CHILD}  sub_intent="parser"']
    assert read == [f"refs/remotes/origin/{CHILD}"]


def test_a_record_in_a_pending_ledger_fragment_is_found(host, capsys):
    row = {"branch": CHILD.removesuffix("/_"), "sub_intent": {"slug": "parser", "acceptance": "done"}}
    fragment = host / "holon-knowledge/ledger/pending/intents/flow.jsonl"
    _git(host, "checkout", "-q", "-b", CHILD, f"origin/{ROOT}")
    fragment.parent.mkdir(parents=True)
    fragment.write_text(json.dumps(row) + "\n", encoding="utf-8")
    _git(host, "add", "-A")
    _git(host, "commit", "-q", "-m", "intent: parser")
    _git(host, "push", "-q", "origin", CHILD)

    assert _status(capsys, host)[1:] == [f'{CHILD}  sub_intent="parser"']


def test_control_characters_in_a_recorded_slug_are_escaped(host, capsys):
    publish_child(host, CHILD, ROOT, "\x1b[2Jparser", "The parser reads both forms")

    assert _status(capsys, host)[1:] == [f'{CHILD}  sub_intent="\\u001b[2Jparser"']


def test_the_output_without_records_is_unchanged(host, tmp_path, capsys):
    publish_intent_row(host, PLAN, ROOT, slug="parser", goal="The parser reads both forms")
    outside = tmp_path / "outside"
    outside.mkdir()

    assert _status(capsys, host) == [NO_RUNS]
    assert _status(capsys, outside) == [NO_RUNS]
    assert _status(capsys, outside, "--tail", "3") == [NO_RUNS]


def test_a_worktree_that_does_not_exist_still_lists_the_runs(tmp_path, capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["--flow-log-dir", str(tmp_path), "flow-status", "--target-worktree", str(tmp_path / "missing")])

    printed = capsys.readouterr()
    assert exit_info.value.code == 0
    assert printed.out.splitlines() == [NO_RUNS]
    assert "could not list the sub-intent branches" in printed.err
