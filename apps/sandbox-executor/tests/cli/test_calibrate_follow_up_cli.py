from __future__ import annotations

from typing import Any

import pytest
from sandbox_executor.calibration_follow_up import FollowUpGate, FollowUpRequest, FollowUpResult, MergedPr
from sandbox_executor.cli.commands import calibrate_follow_up as command
from sandbox_executor.cli.commands import discover
from sandbox_executor.cli.main import build_parser

EXECUTION_BRANCH = "I-1/P-2/E-3/_"
FOLLOW_UP_BRANCH = "I-1/P-2/E-3/follow-up"
PARSER = build_parser()


def landed_result(**overrides: Any) -> FollowUpResult:
    values: dict[str, Any] = {
        "follow_up_branch": FOLLOW_UP_BRANCH,
        "exit_code": 0,
        "merged_pr": MergedPr(598, "a" * 40, "main"),
        "calibrated_branch": "I-1/P-2/E-3/calibrated",
        "report_path": "plans/I-1/P-2_calibration.md",
        "merged_head": "a" * 40,
        "rows_appended": {"holon-knowledge/ledger/executions.jsonl": 2},
        "follow_up_sha": "b" * 40,
        "pr_number": 701,
        "pr_url": "https://github.com/o/r/pull/701",
        "gate": FollowUpGate({"all_passed": True, "checks": []}, "MERGEABLE"),
    }
    return FollowUpResult(**{**values, **overrides})


@pytest.fixture
def allowed_worktree(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    guarded: list[str] = []

    def allow(target_worktree: str | None, name: str) -> bool:
        guarded.append(name)
        return True

    monkeypatch.setattr(command, "default_branch_worktree_allowed", allow)
    monkeypatch.setattr(command, "default_seams", lambda target_worktree: object())
    return guarded


def stub_follow_up(monkeypatch: pytest.MonkeyPatch, outcome: FollowUpResult | Exception) -> list[FollowUpRequest]:
    requests: list[FollowUpRequest] = []

    def follow_up(request: FollowUpRequest, seams: object) -> FollowUpResult:
        requests.append(request)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(command, "calibrate_follow_up", follow_up)
    return requests


def test_command_is_registered_by_discovery_after_calibrate() -> None:
    names = [module.__name__.rsplit(".", 1)[-1] for module in discover()]

    assert "calibrate_follow_up" in names
    assert names.index("calibrate_follow_up") == names.index("calibrate") + 1


def test_parser_has_the_branch_worktree_base_and_dry_run_options() -> None:
    args = PARSER.parse_args(["calibrate-follow-up", EXECUTION_BRANCH])

    assert (args.execution_branch, args.target_worktree, args.base, args.dry_run) == (
        EXECUTION_BRANCH,
        ".",
        "main",
        False,
    )
    assert args._run is command.run
    custom = PARSER.parse_args(
        ["calibrate-follow-up", EXECUTION_BRANCH, "--target-worktree", "/w", "--base", "develop", "--dry-run"]
    )
    assert (custom.target_worktree, custom.base, custom.dry_run) == ("/w", "develop", True)


def test_default_branch_worktree_is_refused_before_the_follow_up_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(command, "default_branch_worktree_allowed", lambda target_worktree, name: False)
    requests = stub_follow_up(monkeypatch, landed_result())

    assert command.run(PARSER.parse_args(["calibrate-follow-up", EXECUTION_BRANCH])) == 1
    assert requests == []


def test_run_prints_the_summary_and_returns_the_follow_up_exit_code(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], allowed_worktree: list[str]
) -> None:
    requests = stub_follow_up(monkeypatch, landed_result())

    assert command.run(PARSER.parse_args(["calibrate-follow-up", EXECUTION_BRANCH, "--base", "develop"])) == 0

    out = capsys.readouterr().out
    for expected in (
        "merged PR #598",
        f"merge commit: {'a' * 40}",
        f"stage 5 merged head: {'a' * 40}",
        "calibrated branch: I-1/P-2/E-3/calibrated",
        f"follow-up branch: {FOLLOW_UP_BRANCH}",
        "report: plans/I-1/P-2_calibration.md",
        "holon-knowledge/ledger/executions.jsonl: 2",
        "follow-up PR: https://github.com/o/r/pull/701",
        "gate: passed",
    ):
        assert expected in out
    assert requests == [FollowUpRequest(EXECUTION_BRANCH, ".", "develop", False)]
    assert allowed_worktree == ["holon calibrate-follow-up"]


def test_dry_run_summary_names_what_would_be_pushed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], allowed_worktree: list[str]
) -> None:
    stub_follow_up(monkeypatch, landed_result(dry_run=True, pr_number=None, pr_url="", gate=None))

    assert command.run(PARSER.parse_args(["calibrate-follow-up", EXECUTION_BRANCH, "--dry-run"])) == 0

    assert f"dry-run: would push {FOLLOW_UP_BRANCH} at {'b' * 40}" in capsys.readouterr().out


def test_refusal_goes_to_stderr_and_returns_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], allowed_worktree: list[str]
) -> None:
    refused = FollowUpResult(follow_up_branch=FOLLOW_UP_BRANCH, refusal="PR #598 for x is OPEN, not MERGED")
    stub_follow_up(monkeypatch, refused)

    assert command.run(PARSER.parse_args(["calibrate-follow-up", EXECUTION_BRANCH])) == 1

    captured = capsys.readouterr()
    assert "Error: PR #598 for x is OPEN, not MERGED" in captured.err
    assert captured.out == ""


def test_gate_failure_prints_the_summary_and_the_unready_checks(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], allowed_worktree: list[str]
) -> None:
    gate = FollowUpGate({"all_passed": False, "checks": [{"name": "lint", "bucket": "fail"}]}, "MERGEABLE")
    refusal = f"follow-up PR #701 is not ready: {gate.describe()}"
    stub_follow_up(monkeypatch, landed_result(exit_code=1, gate=gate, refusal=refusal))

    assert command.run(PARSER.parse_args(["calibrate-follow-up", EXECUTION_BRANCH])) == 1

    captured = capsys.readouterr()
    assert "failed checks: lint" in captured.err
    assert "gate: not ready" in captured.out


def test_unexpected_error_is_redacted_and_returns_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], allowed_worktree: list[str]
) -> None:
    secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    stub_follow_up(monkeypatch, RuntimeError(f"push failed with token {secret}"))

    assert command.run(PARSER.parse_args(["calibrate-follow-up", EXECUTION_BRANCH])) == 1

    err = capsys.readouterr().err
    assert "Error during calibration follow-up" in err
    assert secret not in err
