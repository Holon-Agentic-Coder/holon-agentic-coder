from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from functools import partial
from pathlib import Path

import pytest
from sandbox_executor import calibration_format, flow_markdown_repair
from sandbox_executor.flow_markdown_repair import REPAIR_COMMIT_MESSAGE, repair_flow_markdown
from sandbox_executor.prettier_config_guard import NO_CONFIG_FLAG, NO_EDITORCONFIG_FLAG

from tests.process_helpers import checked_git

EXEC_BRANCH = "I-1-x/P-2-AB/E-3-AB/_"
OWN_PLAN = "plans/I-1-x/P-2-AB.md"
OWN_NOTES = "executions/E-3-AB.md"
OTHER_PLAN = "plans/I-9-y/P-8-CD.md"
OTHER_NOTES = "executions/E-7-CD.md"
UNFORMATTED = "*   item\n"
FORMATTED = "- item\n"
REPAIR_IDENTITY = {
    "GIT_AUTHOR_NAME": "Repair Author",
    "GIT_AUTHOR_EMAIL": "repair@example.com",
    "GIT_COMMITTER_NAME": "Repair Author",
    "GIT_COMMITTER_EMAIL": "repair@example.com",
}


def write(repo: Path, rel: str, text: str) -> None:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(text, encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    checked_git(root, "init", "-q", "-b", "main")
    checked_git(root, "checkout", "-q", "-b", EXEC_BRANCH)
    for rel in (OWN_PLAN, OWN_NOTES, OTHER_PLAN, OTHER_NOTES):
        write(root, rel, UNFORMATTED)
    checked_git(root, "add", "-A")
    checked_git(root, "commit", "-q", "-m", "flow files")
    return root


@pytest.fixture
def prettier_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def fake_prettier(rel: str, repo_dir: str) -> str | None:
        calls.append(rel)
        target = Path(repo_dir, rel)
        target.write_text(target.read_text(encoding="utf-8").replace(UNFORMATTED, FORMATTED), encoding="utf-8")
        return None

    monkeypatch.setattr("sandbox_executor.calibration_format.repository_prettier_failure", fake_prettier)
    return calls


class RecordingPush:
    def __init__(self, error: BaseException | None = None) -> None:
        self.calls = 0
        self.error = error

    def __call__(self) -> None:
        self.calls += 1
        if self.error is not None:
            raise self.error


repair = partial(repair_flow_markdown, execution_branch=EXEC_BRANCH, dry_run=False, git_env=REPAIR_IDENTITY)


def test_own_plan_and_notes_are_formatted_committed_and_pushed(repo: Path, prettier_calls: list[str]) -> None:
    push = RecordingPush()

    assert repair(str(repo), push=push) == [OWN_PLAN, OWN_NOTES]

    assert checked_git(repo, "log", "-1", "--format=%s") == REPAIR_COMMIT_MESSAGE
    assert checked_git(repo, "show", "--name-only", "--format=", "HEAD").splitlines() == [OWN_NOTES, OWN_PLAN]
    assert (repo / OWN_PLAN).read_text(encoding="utf-8") == FORMATTED
    assert push.calls == 1


def test_repair_commit_carries_the_caller_git_identity(repo: Path, prettier_calls: list[str]) -> None:
    repair(str(repo), push=RecordingPush())

    assert checked_git(repo, "log", "-1", "--format=%an <%ae>|%cn <%ce>") == (
        "Repair Author <repair@example.com>|Repair Author <repair@example.com>"
    )


def test_unrelated_dirty_file_stays_out_of_the_repair_commit(repo: Path, prettier_calls: list[str]) -> None:
    write(repo, "code.py", "x = 1\n")
    checked_git(repo, "add", "code.py")

    repair(str(repo), push=RecordingPush())

    assert "code.py" not in checked_git(repo, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert checked_git(repo, "status", "--porcelain") == "A  code.py"


def test_already_formatted_markdown_is_neither_committed_nor_pushed(repo: Path, prettier_calls: list[str]) -> None:
    for rel in (OWN_PLAN, OWN_NOTES):
        write(repo, rel, FORMATTED)
    checked_git(repo, "commit", "-qam", "formatted")
    head = checked_git(repo, "rev-parse", "HEAD")
    push = RecordingPush()

    assert repair(str(repo), push=push) == []

    assert checked_git(repo, "rev-parse", "HEAD") == head
    assert push.calls == 0


def test_another_flows_plan_and_notes_are_never_touched(repo: Path, prettier_calls: list[str]) -> None:
    repair(str(repo), push=RecordingPush())

    assert sorted(prettier_calls) == sorted([OWN_PLAN, OWN_NOTES])
    assert (repo / OTHER_PLAN).read_text(encoding="utf-8") == UNFORMATTED
    assert (repo / OTHER_NOTES).read_text(encoding="utf-8") == UNFORMATTED


def test_dry_run_formats_commits_and_pushes_nothing(repo: Path, prettier_calls: list[str]) -> None:
    head = checked_git(repo, "rev-parse", "HEAD")
    push = RecordingPush()

    assert repair(str(repo), push=push, dry_run=True) == []

    assert prettier_calls == []
    assert checked_git(repo, "rev-parse", "HEAD") == head
    assert push.calls == 0


def test_branch_without_plan_segment_repairs_nothing(repo: Path, prettier_calls: list[str]) -> None:
    result = repair_flow_markdown(str(repo), "feature", dry_run=False, push=RecordingPush(), git_env=REPAIR_IDENTITY)

    assert result == []
    assert prettier_calls == []


def test_prettier_failure_only_logs_a_warning(
    repo: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(
        "sandbox_executor.calibration_format.repository_prettier_failure", lambda _rel, _repo: "check exited 2"
    )
    head = checked_git(repo, "rev-parse", "HEAD")

    with caplog.at_level(logging.WARNING, logger=flow_markdown_repair.__name__):
        assert repair(str(repo), push=RecordingPush()) == []

    assert "check exited 2" in caplog.text
    assert checked_git(repo, "rev-parse", "HEAD") == head


def test_commit_failure_restores_the_files_and_only_logs_a_warning(
    repo: Path, prettier_calls: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\necho refused by hook >&2\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    checked_git(repo, "config", "core.hooksPath", str(hook.parent))
    head = checked_git(repo, "rev-parse", "HEAD")
    push = RecordingPush()

    with caplog.at_level(logging.WARNING, logger=flow_markdown_repair.__name__):
        assert repair(str(repo), push=push) == []

    assert "refused by hook" in caplog.text
    assert checked_git(repo, "rev-parse", "HEAD") == head
    assert checked_git(repo, "status", "--porcelain") == ""
    assert push.calls == 0


def test_push_failure_rolls_the_repair_commit_back(
    repo: Path, prettier_calls: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    head = checked_git(repo, "rev-parse", "HEAD")

    with caplog.at_level(logging.WARNING, logger=flow_markdown_repair.__name__):
        assert repair(str(repo), push=RecordingPush(RuntimeError("remote rejected"))) == []

    assert "remote rejected" in caplog.text
    assert checked_git(repo, "rev-parse", "HEAD") == head


LONG_LINE_PLAN = "This plan line is far longer than the twenty columns a strict parent configuration allows.\n"
INSTALLED_PRETTIER = shutil.which("prettier")


@pytest.fixture
def repo_below_strict_parent(tmp_path: Path) -> Path:
    parent = tmp_path / "parent"
    root = parent / "target"
    root.mkdir(parents=True)
    (parent / ".prettierrc.json").write_text(json.dumps({"proseWrap": "always", "printWidth": 20}), encoding="utf-8")
    checked_git(root, "init", "-q", "-b", "main")
    checked_git(root, "checkout", "-q", "-b", EXEC_BRANCH)
    write(root, OWN_PLAN, LONG_LINE_PLAN)
    checked_git(root, "add", "-A")
    checked_git(root, "commit", "-q", "-m", "flow files", env={**os.environ, **REPAIR_IDENTITY})
    return root


def test_repair_below_a_strict_parent_passes_isolation_flags_and_changes_nothing(
    repo_below_strict_parent: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prettier_argvs: list[list[str]] = []
    real_run = subprocess.run

    def record_prettier(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if argv[0] != "prettier-stub":
            return real_run(argv, **kwargs)
        prettier_argvs.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(calibration_format, "_resolve_prettier_cmd", lambda _target_worktree: ("prettier-stub",))
    monkeypatch.setattr(calibration_format.subprocess, "run", record_prettier)
    head = checked_git(repo_below_strict_parent, "rev-parse", "HEAD")
    push = RecordingPush()

    assert repair(str(repo_below_strict_parent), push=push) == []

    assert prettier_argvs == [
        ["prettier-stub", NO_CONFIG_FLAG, NO_EDITORCONFIG_FLAG, "--write", OWN_PLAN],
        ["prettier-stub", NO_CONFIG_FLAG, NO_EDITORCONFIG_FLAG, "--check", OWN_PLAN],
    ]
    assert push.calls == 0
    assert checked_git(repo_below_strict_parent, "rev-parse", "HEAD") == head
    assert (repo_below_strict_parent / OWN_PLAN).read_text(encoding="utf-8") == LONG_LINE_PLAN


@pytest.mark.skipif(INSTALLED_PRETTIER is None, reason="no prettier binary is installed")
def test_repair_with_real_prettier_leaves_a_passing_plan_below_a_strict_parent_unchanged(
    repo_below_strict_parent: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(calibration_format, "_resolve_prettier_cmd", lambda _target_worktree: (INSTALLED_PRETTIER,))
    head = checked_git(repo_below_strict_parent, "rev-parse", "HEAD")
    push = RecordingPush()

    assert repair(str(repo_below_strict_parent), push=push) == []

    assert push.calls == 0
    assert checked_git(repo_below_strict_parent, "rev-parse", "HEAD") == head
    assert (repo_below_strict_parent / OWN_PLAN).read_text(encoding="utf-8") == LONG_LINE_PLAN
