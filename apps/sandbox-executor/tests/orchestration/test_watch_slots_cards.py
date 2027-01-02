from __future__ import annotations

import argparse
import json
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest
from sandbox_executor.cli import build_parser
from sandbox_executor.cli.commands import _flow_registry_launch, watch_slots_cards
from sandbox_executor.cli.commands._flow_terminal import state_file_path
from sandbox_executor.cli.commands.watch_slots_card_mover import GhProjectCardMover
from sandbox_executor.cli.commands.watch_slots_cards import (
    card_seams,
    flow_state_dir,
    graphql_calls_remaining,
    launched_state_path,
)
from sandbox_executor.cli.commands.watch_slots_stages import stage_seams
from sandbox_executor.git_flow_worktrees import derive_worktree_layout
from sandbox_executor.orchestration.github_budget import BACKOFF_CAUSE, DEFAULT_RESERVE_CALLS
from sandbox_executor.orchestration.slot_card_launcher import CardFlowLauncher
from sandbox_executor.orchestration.slot_lifecycle import PromotionState
from sandbox_executor.orchestration.slot_post_merge import PostMergeRunner
from sandbox_executor.orchestration.slot_readiness_check import HolonLaunchCheck
from sandbox_executor.orchestration.slot_resume import resume_argv
from sandbox_executor.orchestration.slot_stage_runner import SlotStageRunner
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.work_queue import WorkEntry
from tests.process_helpers import checked_git
from tests.worktree_repo_templates import build_checkout_behind_origin, copy_of

_CARD_OPTIONS = ("--card-project", "owner/2", "--card-repo", "owner/repo")
_LAUNCHED_INTENT = {"slug": "slot-1-c42"}


def _parse(tmp_path: Path, *options: str, staged: bool = False) -> argparse.Namespace:
    row = {"slot_id": "slot-1", "agent": "a", "model": "m", "runner_class": "local", "env_var_names": []}
    table = tmp_path / "slots.json"
    table.write_text(json.dumps([row]), encoding="utf-8")
    stage_options = ("--job-command", "python w.py", "--intent-dir", str(tmp_path / "intents")) if staged else ()
    return build_parser().parse_args(
        ["watch-slots", "--slot-table", str(table), "--target-worktree", str(tmp_path), *stage_options, *options]
    )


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
    args = _parse(tmp_path, *_CARD_OPTIONS, "--once")
    with pytest.raises(SystemExit) as raised:
        args._run(args)
    assert str(raised.value) == "watch-slots: --card-project requires --job-command"


def test_a_card_project_without_a_card_repo_exits_with_one_line(tmp_path: Path) -> None:
    args = _parse(tmp_path, "--card-project", "owner/2", staged=True)
    with pytest.raises(SystemExit) as raised:
        card_seams(args, tmp_path, stage_seams(args, tmp_path))
    assert str(raised.value) == "watch-slots: --card-project requires --card-repo"


@pytest.mark.parametrize(
    ("option", "value"),
    [("--card-project", "owner/two"), ("--card-project", "owner/2/x"), ("--card-repo", "-x/repo")],
)
def test_a_malformed_card_option_exits(tmp_path: Path, option: str, value: str) -> None:
    options = {"--card-project": "owner/2", "--card-repo": "owner/repo", option: value}
    args = _parse(tmp_path, *(f"{name}={text}" for name, text in options.items()), staged=True)
    with pytest.raises(SystemExit) as raised:
        card_seams(args, tmp_path, stage_seams(args, tmp_path))
    assert value in str(raised.value)


def test_a_card_project_merges_the_card_seams_over_the_stage_seams(tmp_path: Path) -> None:
    args = _parse(tmp_path, *_CARD_OPTIONS, staged=True)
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


def test_card_launch_and_card_resume_pass_the_flow_registry_as_lease_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spawned: list[list[str]] = []
    monkeypatch.setattr(_flow_registry_launch.subprocess, "Popen", lambda argv, **_kwargs: spawned.append(list(argv)))
    registry = tmp_path / "flow-leases"
    args = _parse(tmp_path, *_CARD_OPTIONS, "--flow-lease-dir", str(registry), staged=True)
    seams = card_seams(args, tmp_path / "state", stage_seams(args, tmp_path / "state"))
    assert seams is not None
    assert isinstance(seams.launcher, CardFlowLauncher)
    row = SlotRow("slot-1", "a", "m", "local", (), True)
    launch = seams.launcher.flow_argv(row, WorkEntry("42", "launch_ready"), tmp_path / "copy.json", "coverage.json")
    resume = resume_argv(row, tmp_path / "copy.json", tmp_path / "checkpoint.json", tmp_path)
    for argv in (launch, resume):
        seams.launcher._spawn(argv, env={}, stderr=None)
    assert spawned == [[*launch, "--lease-dir", str(registry)], [*resume, "--lease-dir", str(registry)]]


def test_no_card_project_returns_the_stage_seams_unchanged(tmp_path: Path) -> None:
    args = _parse(tmp_path, staged=True)
    stage = stage_seams(args, tmp_path)
    assert card_seams(args, tmp_path, stage) is stage
    assert card_seams(_parse(tmp_path), tmp_path, None) is None


def test_the_table_seams_without_card_options_are_the_stage_seams(tmp_path: Path) -> None:
    plain = _parse(tmp_path)
    assert card_seams(plain, tmp_path, stage_seams(plain, tmp_path)) is None
    staged = _parse(tmp_path, staged=True)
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
    args = _parse(tmp_path, "--card", "12", staged=True)
    with pytest.raises(SystemExit) as raised:
        card_seams(args, tmp_path, stage_seams(args, tmp_path))
    assert str(raised.value) == "watch-slots: --card requires --card-project"


def test_card_seams_with_card_filters_the_feed_and_reports_to_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fields_payload = json.dumps([{"id": 77, "name": "Status"}])
    items_payload = json.dumps(
        [
            {
                "id": 10,
                "content_type": "Issue",
                "content": {
                    "number": 10,
                    "state": "open",
                    "repository": {"full_name": "owner/repo"},
                    "body": "",
                    "labels": [],
                },
                "fields": [{"id": 77, "name": "Status", "value": {"name": {"raw": "Ready"}}}],
            },
            {
                "id": 12,
                "content_type": "Issue",
                "content": {
                    "number": 12,
                    "state": "open",
                    "repository": {"full_name": "owner/repo"},
                    "body": "",
                    "labels": [],
                },
                "fields": [{"id": 77, "name": "Status", "value": {"name": {"raw": "Ready"}}}],
            },
            {
                "id": 15,
                "content_type": "Issue",
                "content": {
                    "number": 15,
                    "state": "open",
                    "repository": {"full_name": "owner/repo"},
                    "body": "",
                    "labels": [],
                },
                "fields": [{"id": 77, "name": "Status", "value": {"name": {"raw": "Todo"}}}],
            },
        ]
    )

    def gh(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        recorded = list(args)
        if recorded == ["api", "/orgs/owner/projectsV2/2/fields"]:
            stdout = fields_payload
        elif recorded[:2] == ["api", "--paginate"]:
            stdout = items_payload
        else:
            stdout = "5000\n"
        return subprocess.CompletedProcess(recorded, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(watch_slots_cards, "worktree_runner", lambda tool, worktree: gh)
    args = _parse(tmp_path, *_CARD_OPTIONS, "--card", "12", "--card", "15", staged=True)
    seams = card_seams(args, tmp_path / "state", stage_seams(args, tmp_path / "state"))
    assert seams is not None
    cards = seams.read_intent_cards()
    assert [card["entry_id"] for card in cards] == ["12"]
    assert capsys.readouterr().err.strip() == "watch-slots: --card 15 not picked: status is Todo, not Ready"


def test_the_card_seams_report_the_quota_cause_of_a_card_read_skipped_for_a_low_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def gh(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        stdout = f"{DEFAULT_RESERVE_CALLS - 1}\n" if list(args[:2]) == ["api", "rate_limit"] else '{"items": []}'
        return subprocess.CompletedProcess(list(args), 0, stdout=stdout, stderr="")

    monkeypatch.setattr(watch_slots_cards, "worktree_runner", lambda tool, worktree: gh)
    args = _parse(tmp_path, *_CARD_OPTIONS, staged=True)
    seams = card_seams(args, tmp_path / "state", stage_seams(args, tmp_path / "state"))
    assert seams is not None
    assert seams.card_read_idle_cause() is None
    assert seams.read_intent_cards() == ()
    assert seams.card_read_idle_cause() == BACKOFF_CAUSE


@pytest.fixture
def default_branch_checkout(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = copy_of(tmp_path_factory, tmp_path / "git", "default-branch-checkout", build_checkout_behind_origin)
    return root / "checkout"


def test_a_default_branch_target_expects_the_state_file_in_the_flow_worktree(
    tmp_path: Path, default_branch_checkout: Path
) -> None:
    flow_worktree, _ = derive_worktree_layout(str(default_branch_checkout), "slot-1-c42")
    args = _parse(tmp_path, "--target-worktree", str(default_branch_checkout))
    assert launched_state_path(args, _LAUNCHED_INTENT) == Path(state_file_path(flow_worktree, "slot-1-c42"))


def test_a_target_on_another_branch_expects_the_state_file_in_the_target(
    tmp_path: Path, default_branch_checkout: Path
) -> None:
    checked_git(default_branch_checkout, "switch", "-q", "-c", "work")
    args = _parse(tmp_path, "--target-worktree", str(default_branch_checkout))
    in_place = Path(state_file_path(str(default_branch_checkout.resolve()), "slot-1-c42"))
    assert launched_state_path(args, _LAUNCHED_INTENT) == in_place
    assert launched_state_path(args, {**_LAUNCHED_INTENT, "target_branch": "work"}) != in_place


def test_a_target_without_git_expects_the_state_file_in_the_target(tmp_path: Path) -> None:
    assert launched_state_path(_parse(tmp_path), _LAUNCHED_INTENT) == Path(
        state_file_path(str(tmp_path.resolve()), "slot-1-c42")
    )


def test_the_flow_state_dir_option_holds_the_launched_state_file_for_every_target(
    tmp_path: Path, default_branch_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    args = _parse(tmp_path, "--target-worktree", str(default_branch_checkout), "--flow-state-dir", "flow")
    assert launched_state_path(args, _LAUNCHED_INTENT) == tmp_path.resolve() / "flow" / "state-slot-1-c42.json"


def test_card_seams_wires_live_promotion_state_reader_onto_stage_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []

    def gh(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        recorded = list(args)
        calls.append(recorded)
        if recorded[:2] == ["pr", "list"]:
            payload: object = [
                {
                    "number": 77,
                    "state": "OPEN",
                    "isDraft": False,
                    "headRefOid": "abc1234",
                    "title": "Fix #42",
                    "body": "Closes #42",
                    "closingIssuesReferences": [{"number": 42}],
                }
            ]
        elif recorded[:2] == ["pr", "view"]:
            payload = {
                "isDraft": False,
                "headRefOid": "abc1234",
                "comments": [{"body": "**Ready to merge**\n\nhead `abc1234`"}],
            }
        elif recorded[:2] == ["api", "graphql"]:
            payload = {
                "data": {
                    "repository": {
                        "issue": {
                            "projectItems": {
                                "nodes": [
                                    {"project": {"number": 2}, "fieldValueByName": {"name": "In review"}},
                                ]
                            }
                        }
                    }
                }
            }
        else:
            return subprocess.CompletedProcess(recorded, 1, stdout="", stderr="unexpected")
        return subprocess.CompletedProcess(recorded, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(watch_slots_cards, "worktree_runner", lambda tool, worktree: gh)
    args = _parse(tmp_path, *_CARD_OPTIONS, staged=True)
    seams = card_seams(args, tmp_path / "state", stage_seams(args, tmp_path / "state"))
    assert seams is not None and seams.stage_runner is not None
    state = seams.stage_runner.lifecycle.actions.promotion_state(WorkEntry("42", "ready"))
    assert state == PromotionState(
        is_draft=False,
        head_sha="abc1234",
        comments=("**Ready to merge**\n\nhead `abc1234`",),
        card_column="In review",
    )
    (pr_list_call,) = [argv for argv in calls if argv[:2] == ["pr", "list"]]
    assert "--limit" in pr_list_call
    (gql_call,) = [argv for argv in calls if argv[:2] == ["api", "graphql"]]
    assert "number=42" in gql_call
    assert gql_call[gql_call.index("number=42") - 1] == "-F"


def test_card_seams_promotion_state_reader_fails_closed_when_gh_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def gh(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(list(args), 1, stdout="", stderr="boom")

    monkeypatch.setattr(watch_slots_cards, "worktree_runner", lambda tool, worktree: gh)
    args = _parse(tmp_path, *_CARD_OPTIONS, staged=True)
    seams = card_seams(args, tmp_path / "state", stage_seams(args, tmp_path / "state"))
    assert seams is not None and seams.stage_runner is not None
    assert seams.stage_runner.lifecycle.actions.promotion_state(WorkEntry("42", "ready")) is None
