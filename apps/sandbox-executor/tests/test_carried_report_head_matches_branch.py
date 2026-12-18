from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.cli.commands._flow_terminal_gate import GateSeams, TerminalVerdict, evaluate_terminal_gate
from sandbox_executor.flow.github.adapter import GitHubAdapter

from tests.calibrate_scenarios import (
    CAL_REPORT_REL,
    SYNC_EXEC,
    build_clean_merge_repos,
    build_predicate_repo,
    commit_calibration,
    commit_sync_file,
    ledger_row,
    own_copy,
    own_path_copy,
    run_guarded_template,
    run_sync_git,
)
from tests.cli.test_flow_terminal_gate import FakeGh, _view_payload
from tests.repo_templates import shared_template

STALE = "calibration_report_stale"
READ_BEFORE_CI = ["pr view", "pr diff"]
READ_THROUGH_CI = ["pr view", "pr diff", "pr checks"]


@pytest.fixture(scope="session")
def predicate_repo_template(tmp_path_factory: pytest.TempPathFactory, hermetic_git_config: str) -> Path:
    root, _ = shared_template(tmp_path_factory, "calibrate-predicate-repo", build_predicate_repo)
    return root


@pytest.fixture
def execution_repo(predicate_repo_template: Path, tmp_path: Path) -> Path:
    repo = own_path_copy(predicate_repo_template, tmp_path, "predicate")
    run_sync_git(repo, "update-ref", "refs/remotes/origin/main", "refs/heads/main")
    run_sync_git(repo, "checkout", "-qb", SYNC_EXEC)
    return repo


@pytest.fixture
def merged_target_repos(
    tmp_path_factory: pytest.TempPathFactory,
    tmp_path: Path,
    hermetic_git_config: str,
    gh_write_guard: list[str],
    network_guard_fixture: list[str],
) -> SimpleNamespace:
    guards = (gh_write_guard, network_guard_fixture)
    root, built = run_guarded_template(tmp_path_factory, "calibrate-clean-merge-repos", build_clean_merge_repos, guards)
    own = own_copy(SimpleNamespace(root=root, repos=built.repos), tmp_path)
    own.evaluated = built.evaluated
    return own


def report_recording(evaluated_sha: str) -> str:
    return f"# Calibration Report for P-2-y\n\n- **Evaluated Commit SHA:** {evaluated_sha}\n"


def branch_head(repo: Path) -> str:
    return run_sync_git(repo, "rev-parse", "HEAD")


def pull_request_at_branch_head(repo: Path, **view_overrides: str) -> FakeGh:
    view = _view_payload(headRefOid=branch_head(repo), **view_overrides)
    return FakeGh(view=(0, view), diff=(0, f"src/feature.py\n{CAL_REPORT_REL}\n"))


def gate_with_production_seams(repo: Path, gh: FakeGh) -> TerminalVerdict:
    return evaluate_terminal_gate(GateSeams(adapter=GitHubAdapter(str(repo), run=gh)), SYNC_EXEC, None)


def test_a_carried_report_recording_an_earlier_head_is_refused(execution_repo: Path) -> None:
    evaluated = commit_sync_file(execution_repo, "feature.py", "x = 1\n")
    commit_sync_file(execution_repo, "feature.py", "x = 2\n")
    head = commit_calibration(execution_repo, text=report_recording(evaluated))
    gh = pull_request_at_branch_head(execution_repo)

    verdict = gate_with_production_seams(execution_repo, gh)

    assert not verdict.ready
    assert verdict.reason == STALE
    assert verdict.cause.startswith(f"{CAL_REPORT_REL}: ")
    assert evaluated[:7] in verdict.cause and head[:7] in verdict.cause
    assert "changed the pull request's own change" in verdict.cause
    assert gh.subcommands() == READ_BEFORE_CI


def test_only_bookkeeping_commits_after_the_recorded_head_are_ready(execution_repo: Path) -> None:
    evaluated = commit_sync_file(execution_repo, "feature.py", "x = 1\n")
    commit_calibration(execution_repo, text=report_recording(evaluated))
    ledger_row(execution_repo, "E-review")
    gh = pull_request_at_branch_head(execution_repo)

    verdict = gate_with_production_seams(execution_repo, gh)

    assert verdict.ready
    assert verdict.head_sha != evaluated
    assert gh.subcommands() == READ_THROUGH_CI


def test_a_report_recording_the_branch_head_itself_is_ready(execution_repo: Path) -> None:
    head = commit_sync_file(execution_repo, "feature.py", "x = 1\n")
    gh = pull_request_at_branch_head(execution_repo)
    # why: a commit cannot contain its own SHA, so a report recording the head it sits on only exists through the seam
    seams = GateSeams(
        adapter=GitHubAdapter(str(execution_repo), run=gh),
        read_carried_report=lambda _repo_dir, _head_sha, _report_path: report_recording(head),
    )

    verdict = evaluate_terminal_gate(seams, SYNC_EXEC, None)

    assert verdict.ready
    assert verdict.head_sha == head


def test_a_report_named_in_the_diff_but_not_committed_at_the_head_is_refused(execution_repo: Path) -> None:
    head = commit_sync_file(execution_repo, "feature.py", "x = 1\n")
    (execution_repo / CAL_REPORT_REL).parent.mkdir(parents=True)
    (execution_repo / CAL_REPORT_REL).write_text(report_recording(head), encoding="utf-8")
    gh = pull_request_at_branch_head(execution_repo)

    verdict = gate_with_production_seams(execution_repo, gh)

    assert not verdict.ready
    assert verdict.reason == STALE
    assert "could not be read at head" in verdict.cause and head[:7] in verdict.cause
    assert gh.subcommands() == READ_BEFORE_CI


@pytest.mark.parametrize(
    ("base_branch", "ready", "reason"),
    [pytest.param("main", True, "", id="base-known"), pytest.param("", False, STALE, id="base-unknown")],
)
def test_an_unchanged_own_change_after_a_target_merge_is_ready_only_against_the_base_branch(
    merged_target_repos: SimpleNamespace, base_branch: str, ready: bool, reason: str
) -> None:
    worktree = merged_target_repos.other
    gh = pull_request_at_branch_head(worktree, baseRefName=base_branch)
    seams = GateSeams(
        adapter=GitHubAdapter(str(worktree), run=gh),
        read_carried_report=lambda _repo_dir, _head_sha, _report_path: report_recording(merged_target_repos.evaluated),
    )

    verdict = evaluate_terminal_gate(seams, SYNC_EXEC, None)

    assert (verdict.ready, verdict.reason) == (ready, reason)
