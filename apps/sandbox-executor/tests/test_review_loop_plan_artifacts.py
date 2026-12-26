from __future__ import annotations

import logging
import subprocess
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import plan_artifact_format
from sandbox_executor.entrypoint import review_loop, review_markdown_gate
from sandbox_executor.entrypoint.review_loop import CommitOptions, _commit_resolution, _touch_set_commit_refusal
from sandbox_executor.entrypoint.review_markdown_gate import MarkdownGateOutcome
from sandbox_executor.prettier_config_guard import NO_CONFIG_FLAG, NO_EDITORCONFIG_FLAG
from sandbox_executor.review_report import FindingDisposition

from tests.flow.review.test_resolver_touch_set import (
    _applied_disposition,
    _git,
    _init_repo_with_unformatted_plan_artifacts,
)
from tests.review_flow_repo import assert_head_commit_paths
from tests.test_plan_artifact_format import (
    FLOW_BRANCH,
    OTHER_INTENT_PLAN,
    OVERLONG_STATEMENT,
    OWN_PLAN,
    OWN_REPORT,
    UNFORMATTED_ARTIFACT,
    passes_ruff_format_check,
)

LINT_COMMAND = ["uv", "run", "task", "lint"]
TEST_COMMAND = ["uv", "run", "task", "test"]
TOUCH_SET = ("allowed.py",)
PASSING_VERIFICATION = (True, True, None)
INSTALLED_PRETTIER = Path("/opt/fake/prettier")
CommitResult = tuple[tuple[FindingDisposition, ...], str, bool, bool, str | None]


def _is_markdown_gate_prettier(cmd: list[str]) -> bool:
    if cmd[:1] != [str(INSTALLED_PRETTIER)] or "--" not in cmd:
        return False
    return cmd[cmd.index("--") - 1] in ("--check", "--write")


@pytest.fixture
def flow_repo(tmp_path: Path) -> tuple[Path, str]:
    repo, initial_head = _init_repo_with_unformatted_plan_artifacts(tmp_path)
    (repo / "allowed.py").write_text("VALUE = 2\n", encoding="utf-8")
    return repo, initial_head


def _commit_applied_resolution(repo: Path, initial_head: str, **commit_options: Any) -> CommitResult:
    options = CommitOptions(pre_resolver_head=initial_head, touch_set=TOUCH_SET, **commit_options)
    return _commit_resolution(str(repo), FLOW_BRANCH, 1, _applied_disposition(), options)


def _commit_with_lint_that_checks_own_plan_fences(
    repo: Path,
    initial_head: str,
    monkeypatch: pytest.MonkeyPatch,
) -> CommitResult:
    real_run_cmd = review_loop.run_cmd

    def run_cmd_with_fence_lint(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd == LINT_COMMAND:
            unformatted = [
                artifact for artifact in (OWN_PLAN, OWN_REPORT) if not passes_ruff_format_check(artifact, repo)
            ]
            stderr = "".join(f"Would reformat: {artifact}\n" for artifact in unformatted)
            return subprocess.CompletedProcess(cmd, 1 if unformatted else 0, stdout="", stderr=stderr)
        if cmd == TEST_COMMAND:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return real_run_cmd(cmd, *args, **kwargs)

    monkeypatch.setattr(review_loop, "check_lockfile", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(review_loop, "run_markdown_gate", lambda *_args, **_kwargs: MarkdownGateOutcome())
    monkeypatch.setattr(review_loop, "run_cmd", run_cmd_with_fence_lint)
    return _commit_applied_resolution(repo, initial_head)


def test_own_plan_fence_is_formatted_before_the_pre_push_lint(
    flow_repo: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, initial_head = flow_repo

    updated, head_sha, lint_ok, tests_ok, err = _commit_with_lint_that_checks_own_plan_fences(
        repo, initial_head, monkeypatch
    )

    assert err is None
    assert (lint_ok, tests_ok) == (True, True)
    assert head_sha == _git(repo, "rev-parse", "HEAD") != initial_head
    assert updated[0].commit_sha == head_sha
    assert_head_commit_paths(repo, {"allowed.py", OWN_PLAN, OWN_REPORT})
    assert _git(repo, "status", "--porcelain") == ""
    assert passes_ruff_format_check(OWN_PLAN, repo)
    assert passes_ruff_format_check(OWN_REPORT, repo)


def test_lint_stand_in_fails_without_the_formatting_step(
    flow_repo: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, initial_head = flow_repo

    monkeypatch.setattr(review_loop, "format_own_plan_artifacts", lambda *_args, **_kwargs: ())
    _, head_sha, lint_ok, tests_ok, err = _commit_with_lint_that_checks_own_plan_fences(repo, initial_head, monkeypatch)

    assert (lint_ok, tests_ok) == (False, False)
    assert err is not None
    assert "lint failed" in err
    assert OWN_PLAN in err
    assert head_sha == _git(repo, "rev-parse", "HEAD") == initial_head


def test_markdown_gate_checks_the_formatted_own_artifacts_and_they_are_committed(
    flow_repo: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, initial_head = flow_repo
    real_run_cmd = review_loop.run_cmd
    prettier_commands: list[list[str]] = []
    fences_were_formatted_at_the_gate: list[bool] = []

    def run_cmd_with_prettier_stand_in(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        is_prettier = _is_markdown_gate_prettier(cmd)
        if is_prettier:
            prettier_commands.append(cmd)
            fences_were_formatted_at_the_gate.extend(
                passes_ruff_format_check(artifact, repo) for artifact in (OWN_PLAN, OWN_REPORT)
            )
        if is_prettier or cmd in (LINT_COMMAND, TEST_COMMAND):
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return real_run_cmd(cmd, *args, **kwargs)

    monkeypatch.setattr(review_loop, "check_lockfile", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(review_loop, "run_cmd", run_cmd_with_prettier_stand_in)
    monkeypatch.setattr(review_markdown_gate, "resolve_installed_prettier", lambda _repo_dir: INSTALLED_PRETTIER)
    _, head_sha, lint_ok, tests_ok, err = _commit_applied_resolution(repo, initial_head)

    assert err is None
    assert (lint_ok, tests_ok) == (True, True)
    assert prettier_commands == [
        [str(INSTALLED_PRETTIER), NO_CONFIG_FLAG, NO_EDITORCONFIG_FLAG, "--check", "--", OWN_PLAN, OWN_REPORT]
    ]
    assert fences_were_formatted_at_the_gate == [True, True]
    assert head_sha == _git(repo, "rev-parse", "HEAD") != initial_head
    assert_head_commit_paths(repo, {"allowed.py", OWN_PLAN, OWN_REPORT})
    assert _git(repo, "status", "--porcelain") == ""


def test_formatting_only_change_to_own_artifacts_is_not_refused(
    flow_repo: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, initial_head = flow_repo
    plan_artifact_format.format_own_plan_artifacts(str(repo), FLOW_BRANCH)
    assert OVERLONG_STATEMENT not in (repo / OWN_PLAN).read_text(encoding="utf-8")
    assert OVERLONG_STATEMENT not in (repo / OWN_REPORT).read_text(encoding="utf-8")

    assert _touch_set_commit_refusal(str(repo), TOUCH_SET) is None
    monkeypatch.setattr(review_loop, "_verify_before_push", lambda *_args, **_kwargs: PASSING_VERIFICATION)
    _, head_sha, _, _, err = _commit_applied_resolution(repo, initial_head)

    assert err is None
    assert head_sha != initial_head
    assert_head_commit_paths(repo, {"allowed.py", OWN_PLAN, OWN_REPORT})


def test_other_out_of_set_path_is_still_refused_next_to_an_own_plan_change(
    flow_repo: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, initial_head = flow_repo
    (repo / "outside.py").write_text("OTHER = 2\n", encoding="utf-8")
    edited_unformatted_plan = UNFORMATTED_ARTIFACT + "\nA note the resolver added.\n"
    (repo / OWN_PLAN).write_text(edited_unformatted_plan, encoding="utf-8")
    verify_calls: list[tuple[object, ...]] = []

    def record_verify(*args: Any, **_kwargs: Any):
        verify_calls.append(args)
        return PASSING_VERIFICATION

    monkeypatch.setattr(review_loop, "_verify_before_push", record_verify)
    _, head_sha, lint_ok, tests_ok, err = _commit_applied_resolution(repo, initial_head)

    assert err is not None
    assert err.startswith("touch_set_violation")
    assert "outside.py" in err
    assert OWN_PLAN not in err
    assert verify_calls == []
    assert (lint_ok, tests_ok) == (False, False)
    assert head_sha == _git(repo, "rev-parse", "HEAD") == initial_head
    assert (repo / OWN_PLAN).read_text(encoding="utf-8") == edited_unformatted_plan
    assert (repo / OWN_REPORT).read_text(encoding="utf-8") == UNFORMATTED_ARTIFACT


def _ruff_exits_non_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    failed_run = plan_artifact_format._RuffRun(succeeded=False, error_text="ruff exited 2: error: Failed to format")
    monkeypatch.setattr(plan_artifact_format, "_run_ruff_format", lambda *_args, **_kwargs: failed_run)


@pytest.mark.parametrize(
    "break_ruff",
    [
        pytest.param(
            lambda monkeypatch: monkeypatch.setattr(plan_artifact_format, "_ruff_command_prefix", lambda: ()),
            id="_no_ruff_found",
        ),
        _ruff_exits_non_zero,
    ],
)
def test_ruff_failure_on_own_artifacts_is_not_a_halt(
    flow_repo: tuple[Path, str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, break_ruff: Any
) -> None:
    repo, initial_head = flow_repo
    break_ruff(monkeypatch)
    verify_calls: list[tuple[object, ...]] = []

    def record_verify(*args: Any, **_kwargs: Any):
        verify_calls.append(args)
        return PASSING_VERIFICATION

    monkeypatch.setattr(review_loop, "_verify_before_push", record_verify)
    with caplog.at_level(logging.WARNING, logger=plan_artifact_format.__name__):
        updated, head_sha, lint_ok, tests_ok, err = _commit_applied_resolution(repo, initial_head)

    assert err is None
    assert (lint_ok, tests_ok) == (True, True)
    assert len(verify_calls) == 1
    assert head_sha == _git(repo, "rev-parse", "HEAD") != initial_head
    assert updated[0].commit_sha == head_sha
    assert_head_commit_paths(repo, {"allowed.py"})
    warnings = [record.getMessage() for record in caplog.records if record.name == plan_artifact_format.__name__]
    assert len(warnings) == 2
    assert f"skipped for {OWN_PLAN}:" in warnings[0]
    assert f"skipped for {OWN_REPORT}:" in warnings[1]


def test_other_plan_files_are_left_alone_by_the_resolver(
    flow_repo: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, initial_head = flow_repo

    monkeypatch.setattr(review_loop, "_verify_before_push", lambda *_args, **_kwargs: PASSING_VERIFICATION)
    _, head_sha, _, _, err = _commit_applied_resolution(repo, initial_head)

    assert err is None
    assert head_sha != initial_head
    assert OVERLONG_STATEMENT not in (repo / OWN_PLAN).read_text(encoding="utf-8")
    assert (repo / OTHER_INTENT_PLAN).read_text(encoding="utf-8") == UNFORMATTED_ARTIFACT
    assert_head_commit_paths(repo, forbidden=(OTHER_INTENT_PLAN,))


def _no_applied_disposition(repo: Path, initial_head: str) -> CommitResult:
    open_dispositions = tuple(
        FindingDisposition(
            id=d.id, severity=d.severity, path=d.path, line=d.line, summary=d.summary, disposition="open"
        )
        for d in _applied_disposition()
    )
    options = CommitOptions(pre_resolver_head=initial_head, touch_set=TOUCH_SET)
    return _commit_resolution(str(repo), FLOW_BRANCH, 1, open_dispositions, options)


@pytest.mark.parametrize(
    "commit_without_effect",
    [pytest.param(partial(_commit_applied_resolution, dry_run=True), id="_dry_run"), _no_applied_disposition],
)
def test_nothing_is_formatted_when_no_commit_will_be_made(
    flow_repo: tuple[Path, str],
    commit_without_effect: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, initial_head = flow_repo
    verify_calls: list[tuple[object, ...]] = []

    def record_verify(*args: Any, **_kwargs: Any):
        verify_calls.append(args)
        return PASSING_VERIFICATION

    monkeypatch.setattr(review_loop, "_verify_before_push", record_verify)
    _, head_sha, _, _, err = commit_without_effect(repo, initial_head)

    assert err is None
    assert verify_calls == []
    assert head_sha == _git(repo, "rev-parse", "HEAD") == initial_head
    assert (repo / OWN_PLAN).read_text(encoding="utf-8") == UNFORMATTED_ARTIFACT
    assert (repo / OWN_REPORT).read_text(encoding="utf-8") == UNFORMATTED_ARTIFACT
