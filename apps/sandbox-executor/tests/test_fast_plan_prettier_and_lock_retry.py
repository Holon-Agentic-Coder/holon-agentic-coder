from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import flow_markdown_repair
from sandbox_executor.flow.stages import plan_fast_path
from sandbox_executor.flow.stages.plan_support import _ROW_METRIC_KEYS
from sandbox_executor.flow_markdown_repair import _commit_repair

RAW_MARKDOWN = "*   item one\n"
FORMATTED_MARKDOWN = "- item one\n"
PRETTIER_UNAVAILABLE = "no prettier binary found and npx is not on PATH"
PRETTIER_CRASH = "write exited 2: cannot read config"
LOCK_FAILURE = "fatal: Unable to create '/repo/.git/index.lock': File exists."
HOOK_FAILURE = "refused by the pre-commit hook"
GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "Test Author",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test Author",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, **GIT_IDENTITY},
    )
    return result.stdout


def _completed(returncode: int, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout="", stderr=stderr)


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(repo, "add", "seed.txt")
    _git(repo, "commit", "-q", "-m", "seed")
    return repo


def _draft(repo_dir: str) -> plan_fast_path._FastPathPlanDraft:
    metrics = dict.fromkeys(_ROW_METRIC_KEYS, 1.0)
    return plan_fast_path._FastPathPlanDraft(
        plan_id="P-1-LCK-MDL",
        plan_branch="I-lock/P-1-LCK-MDL/_",
        plan_file="plans/I-lock/P-1-LCK-MDL.md",
        intent_branch="I-lock/_",
        agent="claude-agent",
        model="claude-opus-5-5",
        goal="Prove the fast path formats its plan before committing",
        acceptance_criteria=("The plan file is Prettier-clean before commit",),
        scope_paths=("apps/example/a.py",),
        metrics=metrics,
        entropy_budget=15.0,
    )


def _commit(repo: Path, draft: plan_fast_path._FastPathPlanDraft) -> None:
    plan_fast_path._commit_plan_files(str(repo), draft, RAW_MARKDOWN, plan_fast_path._build_fast_path_row(draft))


@pytest.fixture
def prettier_events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "sandbox_executor.calibration_format.repository_prettier_failure",
        lambda rel, repo_dir: calls.append((rel, repo_dir)),
    )
    return calls


class TestFastPathPrettierFormatting:
    def test_prettier_formats_the_plan_file_before_the_commit_lands(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = _init_repo(tmp_path)
        draft = _draft(str(repo))
        events: list[str] = []
        real_run_git = plan_fast_path.run_git

        def recording_run_git(args: list[str], **kwargs: Any) -> Any:
            events.append(args[0])
            return real_run_git(args, **kwargs)

        def fake_prettier(rel: str, repo_dir: str) -> None:
            events.append("prettier")
            Path(repo_dir, rel).write_text(FORMATTED_MARKDOWN, encoding="utf-8")
            return None

        monkeypatch.setattr(plan_fast_path, "run_git", recording_run_git)
        monkeypatch.setattr("sandbox_executor.calibration_format.repository_prettier_failure", fake_prettier)

        _commit(repo, draft)

        assert events.index("prettier") < events.index("add") < events.index("commit")
        committed = _git(repo, "show", f"HEAD:{draft.plan_file}")
        assert committed == FORMATTED_MARKDOWN

    def test_prettier_is_called_with_the_plan_relative_path_and_repo_dir(
        self, tmp_path: Path, prettier_events: list[tuple[str, str]]
    ) -> None:
        repo = _init_repo(tmp_path)
        draft = _draft(str(repo))

        _commit(repo, draft)

        assert prettier_events == [(draft.plan_file, str(repo))]

    def test_missing_prettier_still_commits_the_unformatted_plan(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = _init_repo(tmp_path)
        draft = _draft(str(repo))
        monkeypatch.setattr(
            "sandbox_executor.calibration_format.repository_prettier_failure", lambda _rel, _repo: PRETTIER_UNAVAILABLE
        )

        _commit(repo, draft)

        assert _git(repo, "show", f"HEAD:{draft.plan_file}") == RAW_MARKDOWN

    def test_unexpected_prettier_failure_warns_and_still_commits(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = _init_repo(tmp_path)
        draft = _draft(str(repo))
        monkeypatch.setattr(
            "sandbox_executor.calibration_format.repository_prettier_failure", lambda _rel, _repo: PRETTIER_CRASH
        )

        with caplog.at_level(logging.WARNING, logger=plan_fast_path.__name__):
            _commit(repo, draft)

        assert PRETTIER_CRASH in caplog.text
        assert _git(repo, "show", f"HEAD:{draft.plan_file}") == RAW_MARKDOWN


class TestIndexLockRetry:
    def test_transient_index_lock_is_retried_until_the_commit_lands(self, tmp_path: Path) -> None:
        calls: list[list[str]] = []
        remaining_locks = 2
        sleeps: list[float] = []

        def flaky_run_git(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(args)
            nonlocal remaining_locks
            if args[0] == "add" and remaining_locks > 0:
                remaining_locks -= 1
                return _completed(128, LOCK_FAILURE)
            return _completed(0)

        original = flow_markdown_repair.run_git
        flow_markdown_repair.run_git = flaky_run_git
        try:
            result = _commit_repair(str(tmp_path), ["plans/x.md"], {}, max_attempts=3, sleep=sleeps.append)
        finally:
            flow_markdown_repair.run_git = original

        assert result is None
        assert sleeps == [0.5, 1.0]
        assert sum(1 for call in calls if call[0] == "add") == 3
        assert any(call[0] == "commit" for call in calls)

    def test_persistent_index_lock_exhausts_the_retry_budget_and_reports(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        calls: list[list[str]] = []
        sleeps: list[float] = []

        def locked_run_git(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(args)
            if args[0] in {"add", "commit"}:
                return _completed(128, LOCK_FAILURE)
            return _completed(0)

        original = flow_markdown_repair.run_git
        flow_markdown_repair.run_git = locked_run_git
        try:
            with caplog.at_level(logging.ERROR, logger=flow_markdown_repair.__name__):
                result = _commit_repair(str(tmp_path), ["plans/x.md"], {}, max_attempts=2, sleep=sleeps.append)
        finally:
            flow_markdown_repair.run_git = original

        assert result is not None and "index.lock" in result
        assert sleeps == [0.5]
        assert sum(1 for call in calls if call[0] == "add") == 2
        assert any(call[0] == "checkout" for call in calls)
        assert "index.lock contention persisted" in caplog.text

    def test_unrelated_commit_failure_is_not_retried(self, tmp_path: Path) -> None:
        calls: list[list[str]] = []
        sleeps: list[float] = []

        def hook_run_git(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(args)
            if args[0] == "commit":
                return _completed(1, HOOK_FAILURE)
            return _completed(0)

        original = flow_markdown_repair.run_git
        flow_markdown_repair.run_git = hook_run_git
        try:
            result = _commit_repair(str(tmp_path), ["plans/x.md"], {}, max_attempts=4, sleep=sleeps.append)
        finally:
            flow_markdown_repair.run_git = original

        assert result is not None and HOOK_FAILURE in result
        assert sleeps == []
        assert sum(1 for call in calls if call[0] == "add") == 1
        assert sum(1 for call in calls if call[0] == "commit") == 1
