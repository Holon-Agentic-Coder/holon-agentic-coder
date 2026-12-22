from __future__ import annotations

import argparse
import functools
import json
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest
from sandbox_executor.cli import build_parser
from sandbox_executor.cli.commands import watch_slots_cards
from sandbox_executor.cli.commands.watch_slots_card_mover import GhProjectCardMover
from sandbox_executor.cli.commands.watch_slots_cards import (
    card_seams,
    flow_state_dir,
    graphql_calls_remaining,
)
from sandbox_executor.cli.commands.watch_slots_stages import stage_seams
from sandbox_executor.orchestration.slot_card_launcher import CardFlowLauncher
from sandbox_executor.orchestration.slot_post_merge import PostMergeRunner
from sandbox_executor.orchestration.slot_readiness_check import HolonLaunchCheck
from sandbox_executor.orchestration.slot_stage_runner import SlotStageRunner

_CARD_OPTIONS = ("--card-project", "owner/2", "--card-repo", "owner/repo")


def _parse(tmp_path: Path, *options: str) -> argparse.Namespace:
    return build_parser().parse_args(
        ["watch-slots", "--slot-table", str(tmp_path / "slots.json"), "--target-worktree", str(tmp_path), *options]
    )


def _staged(tmp_path: Path, *options: str) -> argparse.Namespace:
    return _parse(tmp_path, "--job-command", "python w.py", "--intent-dir", str(tmp_path / "intents"), *options)


def test_the_parser_accepts_the_card_options(tmp_path: Path) -> None:
    args = _parse(tmp_path, *_CARD_OPTIONS, "--flow-state-dir", "flow")
    assert (args.card_project, args.card_repo, args.flow_state_dir) == ("owner/2", "owner/repo", "flow")


def test_the_card_options_default_to_unset(tmp_path: Path) -> None:
    args = _parse(tmp_path)
    assert (args.card_project, args.card_repo, args.flow_state_dir) == (None, None, None)


def test_the_flow_state_dir_defaults_under_the_target_worktree(tmp_path: Path) -> None:
    assert flow_state_dir(_parse(tmp_path)) == tmp_path.resolve() / ".holon" / "flow"
    assert flow_state_dir(_parse(tmp_path, "--flow-state-dir", str(tmp_path / "f"))) == tmp_path / "f"


def test_a_card_project_without_a_job_command_exits_with_one_line(tmp_path: Path) -> None:
    args = _parse(tmp_path, *_CARD_OPTIONS)
    with pytest.raises(SystemExit) as raised:
        card_seams(args, tmp_path, stage_seams(args, tmp_path))
    assert str(raised.value) == "watch-slots: --card-project requires --job-command"


def test_the_cli_run_refuses_a_card_project_without_a_job_command(tmp_path: Path) -> None:
    row = {"slot_id": "slot-1", "agent": "a", "model": "m", "runner_class": "local", "env_var_names": []}
    (tmp_path / "slots.json").write_text(json.dumps([row]), encoding="utf-8")
    args = _parse(tmp_path, *_CARD_OPTIONS, "--once")
    with pytest.raises(SystemExit) as raised:
        args._run(args)
    assert str(raised.value) == "watch-slots: --card-project requires --job-command"


def test_a_card_project_without_a_card_repo_exits_with_one_line(tmp_path: Path) -> None:
    args = _staged(tmp_path, "--card-project", "owner/2")
    with pytest.raises(SystemExit) as raised:
        card_seams(args, tmp_path, stage_seams(args, tmp_path))
    assert str(raised.value) == "watch-slots: --card-project requires --card-repo"


@pytest.mark.parametrize(
    ("option", "value"),
    [("--card-project", "owner/two"), ("--card-project", "owner/2/x"), ("--card-repo", "-x/repo")],
)
def test_a_malformed_card_option_exits(tmp_path: Path, option: str, value: str) -> None:
    options = {"--card-project": "owner/2", "--card-repo": "owner/repo", option: value}
    args = _staged(tmp_path, *(f"{name}={text}" for name, text in options.items()))
    with pytest.raises(SystemExit) as raised:
        card_seams(args, tmp_path, stage_seams(args, tmp_path))
    assert value in str(raised.value)


def test_a_card_project_merges_the_card_seams_over_the_stage_seams(tmp_path: Path) -> None:
    args = _staged(tmp_path, *_CARD_OPTIONS)
    stage = stage_seams(args, tmp_path / "state")
    seams = card_seams(args, tmp_path / "state", stage)
    assert seams is not None
    assert stage is not None
    assert isinstance(seams.stage_runner, SlotStageRunner)
    assert seams.stage_runner is stage.stage_runner
    assert isinstance(seams.readiness, HolonLaunchCheck)
    assert isinstance(seams.launcher, CardFlowLauncher)
    assert isinstance(seams.post_merge, PostMergeRunner)
    assert isinstance(seams.card_mover, GhProjectCardMover)
    assert seams.card_mover.project_number == 2
    assert seams.budget is not None
    assert seams.post_merge._card_moves.budget is seams.budget
    assert seams.flow_state_dir == tmp_path.resolve() / ".holon" / "flow"
    assert seams.read_finished_flows() == ()


def test_no_card_project_returns_the_stage_seams_unchanged(tmp_path: Path) -> None:
    args = _staged(tmp_path)
    stage = stage_seams(args, tmp_path)
    assert card_seams(args, tmp_path, stage) is stage
    assert card_seams(_parse(tmp_path), tmp_path, None) is None


def test_the_table_seams_without_card_options_are_the_stage_seams(tmp_path: Path) -> None:
    plain = _parse(tmp_path)
    assert card_seams(plain, tmp_path, stage_seams(plain, tmp_path)) is None
    staged = _staged(tmp_path)
    table = card_seams(staged, tmp_path, stage_seams(staged, tmp_path))
    assert table is not None
    assert isinstance(table.stage_runner, SlotStageRunner)
    assert (table.readiness, table.post_merge, table.flow_state_dir) == (None, None, None)


@pytest.mark.parametrize(("returncode", "stdout", "remaining"), [(0, "4321\n", 4321), (1, "", 0), (0, "null\n", 0)])
def test_the_card_budget_reads_the_graphql_quota_from_gh(returncode: int, stdout: str, remaining: int) -> None:
    calls: list[Sequence[str]] = []

    def gh(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(list(args), returncode, stdout=stdout, stderr="")

    assert graphql_calls_remaining(gh) == remaining
    assert calls == [["api", "rate_limit", "--jq", ".resources.graphql.remaining"]]


def test_the_parser_collects_repeated_card_options_and_defaults_to_none(tmp_path: Path) -> None:
    assert _parse(tmp_path).cards is None
    args = _parse(tmp_path, "--card", "12", "--card", "34")
    assert args.cards == [12, 34]


@pytest.mark.parametrize("raw_value", ["0", "-3", "x"])
def test_the_parser_rejects_non_positive_card_numbers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], raw_value: str
) -> None:
    with pytest.raises(SystemExit):
        _parse(tmp_path, "--card", raw_value)
    assert "must be a positive integer" in capsys.readouterr().err


def test_card_without_card_project_exits_with_one_line(tmp_path: Path) -> None:
    args = _staged(tmp_path, "--card", "12")
    with pytest.raises(SystemExit) as raised:
        card_seams(args, tmp_path, stage_seams(args, tmp_path))
    assert str(raised.value) == "watch-slots: --card requires --card-project"


def test_card_seams_with_card_filters_the_feed_and_reports_to_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    payload = {
        "items": [
            {
                "id": "item-10",
                "status": "Ready",
                "labels": [],
                "content": {"type": "Issue", "number": 10, "repository": "owner/repo", "body": ""},
            },
            {
                "id": "item-12",
                "status": "Ready",
                "labels": [],
                "content": {"type": "Issue", "number": 12, "repository": "owner/repo", "body": ""},
            },
            {
                "id": "item-15",
                "status": "Todo",
                "labels": [],
                "content": {"type": "Issue", "number": 15, "repository": "owner/repo", "body": ""},
            },
        ]
    }

    def stub_run_gh(args: Sequence[str], *, worktree: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(list(args), 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(
        watch_slots_cards, "worktree_runner", lambda tool, worktree: functools.partial(stub_run_gh, worktree=worktree)
    )
    args = _staged(tmp_path, *_CARD_OPTIONS, "--card", "12", "--card", "15")
    seams = card_seams(args, tmp_path / "state", stage_seams(args, tmp_path / "state"))
    assert seams is not None
    cards = seams.read_intent_cards()
    assert [card["entry_id"] for card in cards] == ["12"]
    assert capsys.readouterr().err.strip() == "watch-slots: --card 15 not picked: status is Todo, not Ready"
