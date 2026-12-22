from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import execution_notes_format
from sandbox_executor.entrypoint import review_loop, review_markdown_gate
from sandbox_executor.entrypoint.review_loop import CommitOptions, _commit_resolution
from sandbox_executor.review_report import FindingDisposition

from tests.flow.review.test_resolver_touch_set import _applied_disposition, _git
from tests.review_flow_repo import assert_head_commit_paths
from tests.test_execution_notes_format import (
    FOREIGN_NOTES,
    MISALIGNED_NOTES,
    OWN_NOTES,
    UNCHANGED_FENCES,
    RepositoryPrettierStandIn,
    passes_repository_prettier_check,
)

FLOW_BRANCH = "I-1-x/P-1-y/E-1-z/_"
PLAN_BRANCH = "I-1-x/P-1-y/_"
LINT_COMMAND = ["uv", "run", "task", "lint"]
TEST_COMMAND = ["uv", "run", "task", "test"]
TOUCH_SET = ("allowed.py",)
ITERATION = 3
INSTALLED_PRETTIER = Path("/opt/fake/prettier")
CommitResult = tuple[tuple[FindingDisposition, ...], str, bool, bool, str | None]


def _is_markdown_gate_prettier(cmd: list[str]) -> bool:
    if cmd[:1] != [str(INSTALLED_PRETTIER)] or "--" not in cmd:
        return False
    return cmd[cmd.index("--") - 1] in ("--check", "--write")


def _init_flow_repo(tmp_path: Path, branch: str) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-b", branch, str(repo)], capture_output=True, check=True)
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "allowed.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "outside.py").write_text("OTHER = 1\n", encoding="utf-8")
    (repo / "executions").mkdir()
    for notes_rel in (OWN_NOTES, FOREIGN_NOTES):
        (repo / notes_rel).write_text(MISALIGNED_NOTES, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "flow with unformatted execution notes")
    return repo, _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def flow_repo(tmp_path: Path) -> tuple[Path, str]:
    return _init_flow_repo(tmp_path, FLOW_BRANCH)


@pytest.fixture
def repository_prettier(monkeypatch: pytest.MonkeyPatch) -> RepositoryPrettierStandIn:
    stand_in = RepositoryPrettierStandIn()
    monkeypatch.setattr(execution_notes_format, "_repository_prettier", stand_in)
    monkeypatch.setattr(execution_notes_format, "resolve_prettier_command", lambda _repo_dir: ("/usr/bin/prettier",))
    monkeypatch.setattr(execution_notes_format, "format_plan_artifact", lambda *_args: UNCHANGED_FENCES)
    return stand_in


class _VerificationStandIns:
    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.real_run_cmd = review_loop.run_cmd
        self.markdown_checked: list[str] = []

    def __call__(self, cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd in (LINT_COMMAND, TEST_COMMAND):
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if _is_markdown_gate_prettier(cmd):
            return self._prettier_check(cmd)
        return self.real_run_cmd(cmd, *args, **kwargs)

    def _prettier_check(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        files = cmd[cmd.index("--") + 1 :]
        self.markdown_checked.extend(files)
        unformatted = [f for f in files if not passes_repository_prettier_check((self.repo / f).read_text())]
        stderr = "".join(f"[warn] {f}\n" for f in unformatted)
        return subprocess.CompletedProcess(cmd, 1 if unformatted else 0, stdout="", stderr=stderr)


def _open_dispositions() -> tuple[FindingDisposition, ...]:
    return tuple(
        FindingDisposition(
            id=d.id, severity=d.severity, path=d.path, line=d.line, summary=d.summary, disposition="open"
        )
        for d in _applied_disposition()
    )


def _commit(
    monkeypatch: pytest.MonkeyPatch,
    repo: Path,
    initial_head: str,
    branch: str = FLOW_BRANCH,
    **commit_options: Any,
) -> tuple[CommitResult, _VerificationStandIns]:
    verification = _VerificationStandIns(repo)
    options = CommitOptions(pre_resolver_head=initial_head, touch_set=TOUCH_SET, **commit_options)
    with monkeypatch.context() as patcher:
        patcher.setattr(review_loop, "check_lockfile", lambda *_args, **_kwargs: None)
        patcher.setattr(review_loop, "run_cmd", verification)
        patcher.setattr(review_markdown_gate, "resolve_installed_prettier", lambda _repo_dir: INSTALLED_PRETTIER)
        result = _commit_resolution(str(repo), branch, ITERATION, _open_dispositions(), options)
    return result, verification


@pytest.mark.usefixtures("repository_prettier")
def test_unformatted_own_notes_alone_get_a_formatting_only_resolver_commit(
    flow_repo: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, initial_head = flow_repo

    (updated, head_sha, lint_ok, tests_ok, err), verification = _commit(monkeypatch, repo, initial_head)

    assert err is None
    assert (lint_ok, tests_ok) == (True, True)
    assert head_sha == _git(repo, "rev-parse", "HEAD") != initial_head
    assert_head_commit_paths(repo, {OWN_NOTES})
    assert f"ITER-{ITERATION}" in _git(repo, "log", "-1", "--format=%s")
    assert passes_repository_prettier_check(_git(repo, "show", f"HEAD:{OWN_NOTES}") + "\n")
    assert verification.markdown_checked == [OWN_NOTES]
    assert all(d.commit_sha is None for d in updated)


@pytest.mark.usefixtures("repository_prettier")
def test_another_flows_notes_are_never_formatted_or_committed(
    flow_repo: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, initial_head = flow_repo

    (_, _, _, _, err), _ = _commit(monkeypatch, repo, initial_head)

    assert err is None
    assert (repo / FOREIGN_NOTES).read_text(encoding="utf-8") == MISALIGNED_NOTES
    assert_head_commit_paths(repo, forbidden=(FOREIGN_NOTES,))
    assert _git(repo, "status", "--porcelain") == ""


@pytest.mark.usefixtures("repository_prettier")
def test_out_of_set_code_next_to_an_own_notes_change_is_still_refused(
    flow_repo: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, initial_head = flow_repo
    (repo / "outside.py").write_text("OTHER = 2\n", encoding="utf-8")

    verify_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(review_loop, "_verify_before_push", lambda *a, **kw: verify_calls.append((a, kw)))
    (_, head_sha, lint_ok, tests_ok, err), _ = _commit(monkeypatch, repo, initial_head)

    assert err is not None
    assert err.startswith("touch_set_violation")
    assert "outside.py" in err
    assert OWN_NOTES not in err
    assert verify_calls == []
    assert (lint_ok, tests_ok) == (False, False)
    assert head_sha == _git(repo, "rev-parse", "HEAD") == initial_head


def test_plan_branch_formats_no_notes_and_returns_early(
    tmp_path: Path, repository_prettier: RepositoryPrettierStandIn, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, initial_head = _init_flow_repo(tmp_path, PLAN_BRANCH)

    (_, head_sha, _, _, err), _ = _commit(monkeypatch, repo, initial_head, branch=PLAN_BRANCH)

    assert err is None
    assert repository_prettier.calls == []
    assert head_sha == _git(repo, "rev-parse", "HEAD") == initial_head
    assert (repo / OWN_NOTES).read_text(encoding="utf-8") == MISALIGNED_NOTES


def test_dry_run_formats_nothing(
    flow_repo: tuple[Path, str], repository_prettier: RepositoryPrettierStandIn, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, initial_head = flow_repo

    (_, head_sha, _, _, err), _ = _commit(monkeypatch, repo, initial_head, dry_run=True)

    assert err is None
    assert repository_prettier.calls == []
    assert head_sha == initial_head
    assert (repo / OWN_NOTES).read_text(encoding="utf-8") == MISALIGNED_NOTES


@pytest.mark.usefixtures("repository_prettier")
def test_missing_npx_warns_once_and_is_not_a_halt(
    flow_repo: tuple[Path, str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    repo, initial_head = flow_repo
    monkeypatch.setattr(execution_notes_format, "resolve_prettier_command", lambda _repo_dir: None)

    with caplog.at_level(logging.WARNING, logger=execution_notes_format.logger.name):
        (_, head_sha, _, _, err), _ = _commit(monkeypatch, repo, initial_head)

    assert err is None
    assert head_sha == _git(repo, "rev-parse", "HEAD") == initial_head
    warnings = [r.getMessage() for r in caplog.records if r.name == execution_notes_format.logger.name]
    assert len(warnings) == 1
    assert OWN_NOTES in warnings[0]
