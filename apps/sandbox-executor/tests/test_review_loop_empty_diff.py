import json
import subprocess
import sys
from pathlib import Path

import pytest
from sandbox_executor.entrypoint.review_loop import (
    main as review_loop_main,
)

from tests.flow.github.fake_github import FakeGitHub, ci_checks_payload, merge_view
from tests.leak_assertions import assert_no_fragment, make_gh_probe
from tests.review_loop_stubs import (
    _green_patches,
    _loop_ctx,
    _posts,
    _pr_opens,
)
from tests.shallow_wrapper_helpers import checked_git
from tests.test_review_loop import (  # noqa: F401 - _sandboxed_clean_reviewers is an autouse fixture
    _DESTRUCTIVE_GIT_VERBS,
    ENTRYPOINT,
    PR_HEAD_SHA,
    FakeGitCommands,
    _ledger_rows,
    _run_entrypoint,
    _sandboxed_clean_reviewers,
)


class TestReviewLoopEmptyDiffGuard:
    PLAN = "I-1-guard/P-1-claude-agent-m/_"
    EXEC = "I-1-guard/P-1-claude-agent-m/E-2-claude-agent-m/_"

    @staticmethod
    def _repo(tmp_path: Path, change_source: bool) -> Path:
        repo = tmp_path / "repo"

        repo.mkdir()
        checked_git(repo, "init", "-q", "-b", TestReviewLoopEmptyDiffGuard.PLAN)
        checked_git(repo, "config", "user.email", "test@holon.com")
        checked_git(repo, "config", "user.name", "Holon Test")
        (repo / "holon-knowledge" / "ledger").mkdir(parents=True)
        (repo / "holon-knowledge" / "ledger" / "executions.jsonl").write_text("", encoding="utf-8")
        (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        checked_git(repo, "add", "-A")
        checked_git(repo, "commit", "-q", "-m", "plan")
        checked_git(repo, "checkout", "-q", "-b", TestReviewLoopEmptyDiffGuard.EXEC)
        (repo / "holon-knowledge" / "ledger" / "executions.jsonl").write_text('{"status": "success"}\n')
        if change_source:
            (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
        checked_git(repo, "add", "-A")
        checked_git(repo, "commit", "-q", "-m", "exec")
        return repo

    def _run(self, repo: Path, monkeypatch: pytest.MonkeyPatch, first_iteration: int = 1):
        from sandbox_executor.flow import FlowContext, run_review_loop

        ctx = FlowContext(repo_dir=str(repo), execution_branch=self.EXEC, token_reduce=False)
        github = FakeGitHub(standing_view=merge_view(), checks=ci_checks_payload(passed=1), head_sha="stage3-head")
        with monkeypatch.context() as mp:
            mp.setattr("shutil.which", lambda _name: "/usr/bin/gh")
            res = run_review_loop(
                ctx,
                target=self.EXEC,
                max_iterations=1,
                dry_run=False,
                first_iteration=first_iteration,
                github=github,
            )
        return res, github

    def test_empty_execution_branch_gets_no_pr(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        res, github = self._run(self._repo(tmp_path, change_source=False), monkeypatch)
        assert _pr_opens(github) == []
        assert res["consensus"]["approved"] is False
        assert res["pr"]["reason"] == "empty_diff"
        # why: the refusal speaks the same units as every other result, a passes key beside the label budget
        assert res["consensus"]["passes"] == 0
        assert res["consensus"]["max_review_iterations"] == 1
        assert res["max_iterations"] == 1
        assert "no changes outside holon-knowledge/ledger/, plans/ and executions/" in res["error"]
        # why: on a fresh run no pass has run, so the label of the latest pass is 0
        assert res["consensus"]["iterations"] == 0
        assert res["total_iterations"] == 0

    def test_resumed_empty_diff_refusal_reports_the_checkpointed_label(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        res, github = self._run(self._repo(tmp_path, change_source=False), monkeypatch, first_iteration=4)
        assert _pr_opens(github) == []
        assert res["consensus"]["approved"] is False
        # why: first_iteration=4 means 3 passes already ran, so the refusal reports label 3, 0 passes, budget 4
        assert res["consensus"]["iterations"] == 3
        assert res["total_iterations"] == 3
        assert res["consensus"]["passes"] == 0
        assert res["max_iterations"] == 4

    def test_non_empty_execution_branch_still_gets_pr(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        res, github = self._run(self._repo(tmp_path, change_source=True), monkeypatch)
        assert [args[0] for args in _pr_opens(github)] == [self.EXEC]
        assert res["consensus"]["approved"] is True

    def test_unverifiable_diff_skips_pr(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        repo = tmp_path / "not-a-repo"
        repo.mkdir()
        res, github = self._run(repo, monkeypatch)
        assert _pr_opens(github) == []
        assert res["pr"]["reason"] == "diff_unverified"
        # why: green CI cannot turn the refusal into approval; the loop fails closed with the refusal as its error
        assert res["consensus"]["approved"] is False
        assert res["consensus"]["iterations"] == 0
        assert "could not verify the execution diff" in res["error"]


class TestReviewLoopEmptyDiffGuardOrigin:
    PLAN = TestReviewLoopEmptyDiffGuard.PLAN
    EXEC = TestReviewLoopEmptyDiffGuard.EXEC

    def _commit(self, repo: Path, path: str, content: str, message: str) -> None:
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        checked_git(repo, "add", "-A")
        checked_git(repo, "commit", "-q", "-m", message)

    def _setup(self, tmp_path: Path) -> tuple[Path, Path, Path]:
        origin = tmp_path / "origin.git"
        checked_git(tmp_path, "init", "-q", "--bare", str(origin))
        container = tmp_path / "container"
        container.mkdir()
        checked_git(container, "init", "-q", "-b", self.PLAN)
        checked_git(container, "config", "user.email", "test@holon.com")
        checked_git(container, "config", "user.name", "Holon Test")
        checked_git(container, "remote", "add", "origin", str(origin))
        self._commit(container, "holon-knowledge/ledger/executions.jsonl", "", "plan base")
        self._commit(container, "app.py", "x = 1\n", "plan app")
        checked_git(container, "push", "-q", "origin", self.PLAN)
        checked_git(container, "checkout", "-q", "-b", self.EXEC)
        host = tmp_path / "host"
        host.mkdir()
        checked_git(host, "init", "-q", "-b", "main")
        checked_git(host, "config", "user.email", "test@holon.com")
        checked_git(host, "config", "user.name", "Holon Test")
        checked_git(host, "remote", "add", "origin", str(origin))
        return origin, container, host

    def _run(self, host: Path, monkeypatch: pytest.MonkeyPatch):
        from sandbox_executor.flow import FlowContext, run_review_loop

        ctx = FlowContext(repo_dir=str(host), execution_branch=self.EXEC, token_reduce=False)
        github = FakeGitHub(standing_view=merge_view(), checks=ci_checks_payload(passed=1), head_sha="stage3-head")
        with monkeypatch.context() as mp:
            mp.setattr("shutil.which", lambda _name: "/usr/bin/gh")
            res = run_review_loop(ctx, target=self.EXEC, max_iterations=1, dry_run=False, github=github)
        return res, github

    def test_unfetched_host_with_non_empty_origin_branch_gets_pr(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        _origin, container, host = self._setup(tmp_path)
        self._commit(container, "app.py", "x = 2\n", "implement")
        checked_git(container, "push", "-q", "origin", self.EXEC)
        res, github = self._run(host, monkeypatch)
        assert [args[0] for args in _pr_opens(github)] == [self.EXEC]
        assert res["pr"]["success"] is True

    def test_stale_empty_local_branch_follows_non_empty_origin(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        _origin, container, host = self._setup(tmp_path)
        self._commit(container, "holon-knowledge/ledger/executions.jsonl", '{"status": "running"}\n', "ledger")
        checked_git(container, "push", "-q", "origin", self.EXEC)
        checked_git(host, "fetch", "-q", "origin", f"+refs/heads/{self.EXEC}:refs/heads/{self.EXEC}")
        self._commit(container, "app.py", "x = 2\n", "implement")
        checked_git(container, "push", "-q", "origin", self.EXEC)
        res, github = self._run(host, monkeypatch)
        assert len(_pr_opens(github)) == 1
        assert res["pr"]["success"] is True

    def test_empty_origin_branch_is_refused_despite_unpushed_local_commit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        _origin, container, host = self._setup(tmp_path)
        self._commit(container, "holon-knowledge/ledger/executions.jsonl", '{"status": "success"}\n', "ledger")
        checked_git(container, "push", "-q", "origin", self.EXEC)
        checked_git(host, "fetch", "-q", "origin", f"+refs/heads/{self.EXEC}:refs/heads/{self.EXEC}")
        checked_git(host, "fetch", "-q", "origin", self.PLAN)
        checked_git(host, "checkout", "-q", self.EXEC)
        self._commit(host, "app.py", "x = 3\n", "unpushed local change")
        res, github = self._run(host, monkeypatch)
        assert _pr_opens(github) == []
        assert res["pr"]["reason"] == "empty_diff"
        assert res["consensus"]["approved"] is False

    def test_missing_origin_branch_skips_pr_with_fetch_error(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        _origin, _container, host = self._setup(tmp_path)
        checked_git(host, "fetch", "-q", "origin", f"+refs/heads/{self.PLAN}:refs/heads/{self.EXEC}")
        checked_git(host, "checkout", "-q", self.EXEC)
        self._commit(host, "app.py", "x = 4\n", "never pushed")
        res, github = self._run(host, monkeypatch)
        assert _pr_opens(github) == []
        assert res["pr"]["reason"] == "diff_unverified"

    def test_fetch_error_is_redacted(self, tmp_path: Path):
        from sandbox_executor.flow import _execution_effective_diff

        token = make_gh_probe()
        host = tmp_path / "host"
        host.mkdir()
        checked_git(host, "init", "-q")
        checked_git(host, "remote", "add", "origin", f"https://x-access-token:{token}@127.0.0.1:9/r.git")
        has_diff, detail = _execution_effective_diff(str(host), self.EXEC)
        assert has_diff is None
        assert "from origin failed" in detail
        assert_no_fragment(detail, token)


def test_pr_number_target_is_resolved_then_validated_in_place(tmp_path):
    fake_git = FakeGitCommands(branch="feature/x")
    code, mock_loop, _post, gh_calls = _run_entrypoint(tmp_path, "90", fake_git)

    assert code == 0
    assert gh_calls == [["gh", "pr", "view", "90", "--json", "number,headRefName,headRefOid,baseRefName,title,body"]]
    assert not any(c[1] in _DESTRUCTIVE_GIT_VERBS for c in fake_git.calls), fake_git.calls
    assert mock_loop.call_args.kwargs["target"] == "90"
    assert mock_loop.call_args.kwargs["context"].execution_branch == "feature/x"


def test_branch_target_is_validated_in_place_without_any_destructive_git_command(tmp_path):
    fake_git = FakeGitCommands(branch="feature/y")

    code, mock_loop, _post, gh_calls = _run_entrypoint(tmp_path, "feature/y", fake_git)

    assert code == 0
    assert gh_calls == []
    assert not any(c[1] in _DESTRUCTIVE_GIT_VERBS for c in fake_git.calls), fake_git.calls
    assert mock_loop.call_args.kwargs["target"] == "feature/y"


def test_git_identity_is_never_written_to_any_git_config(tmp_path):
    fake_git = FakeGitCommands(branch="feature/y")

    code, _loop, _post, _gh = _run_entrypoint(tmp_path, "feature/y", fake_git)

    assert code == 0
    identity = [c for c in fake_git.calls if c[1] == "config" and any(a.startswith("user.") for a in c)]
    assert identity == []


def test_stale_mounted_head_is_refused_rather_than_reviewed_as_the_pr_head(tmp_path, capsys):
    (tmp_path / "holon-knowledge" / "ledger").mkdir(parents=True)
    stale = "f" * 40
    fake_git = FakeGitCommands(heads=[stale], branch="feature/x")

    code, mock_loop, github, _gh = _run_entrypoint(tmp_path, "90", fake_git)

    assert code == 1
    mock_loop.assert_not_called()
    assert _posts(github) == []
    (row,) = _ledger_rows(tmp_path)
    assert row["action"] == "Review Loop preparation (validate) failed for 90"
    assert f"mounted workspace HEAD {stale} is not the review head {PR_HEAD_SHA}" in row["error_context"]
    assert not any(c[1] in _DESTRUCTIVE_GIT_VERBS for c in fake_git.calls), fake_git.calls


def test_mounted_worktree_on_another_branch_is_refused(tmp_path, capsys):
    fake_git = FakeGitCommands(branch="feature/other")

    code, mock_loop, _post, _gh = _run_entrypoint(tmp_path, "feature/y", fake_git)

    assert code == 1
    mock_loop.assert_not_called()
    err = capsys.readouterr().err
    assert "Review preparation failed (validate)" in err
    assert "checked-out branch 'feature/other' does not match target 'feature/y'" in err


def test_detached_mounted_head_at_the_pr_head_is_accepted_for_a_pr_target(tmp_path):
    fake_git = FakeGitCommands()

    code, mock_loop, _post, _gh = _run_entrypoint(tmp_path, "90", fake_git)

    assert code == 0
    mock_loop.assert_called_once()


def test_unreadable_mounted_head_exits_one_posts_nothing_and_writes_one_failure_row(tmp_path, capsys):
    (tmp_path / "holon-knowledge" / "ledger").mkdir(parents=True)
    fake_git = FakeGitCommands(fail_on=("rev-parse",))

    code, mock_loop, github, _gh = _run_entrypoint(tmp_path, "90", fake_git)

    assert code == 1
    mock_loop.assert_not_called()
    assert _posts(github) == []
    rows = _ledger_rows(tmp_path)
    assert len(rows) == 1
    assert rows[0]["action_id"].startswith("ACT-REV-")
    assert rows[0]["outcome"] == "failure"
    assert rows[0]["action_origin"] == "pr_review"
    assert rows[0]["target"] == "90"
    assert rows[0]["action"] == "Review Loop preparation (validate) failed for 90"
    assert "is not a valid git commit" in rows[0]["error_context"]
    out = capsys.readouterr().out
    assert "Consensus      : FAILED" in out
    assert "APPROVED" not in out


def test_unreadable_mounted_head_without_a_ledger_reports_on_stderr_only(tmp_path, capsys):
    fake_git = FakeGitCommands(fail_on=("rev-parse",))

    code, mock_loop, _post, _gh = _run_entrypoint(tmp_path, "feature/x", fake_git)

    assert code == 1
    mock_loop.assert_not_called()
    assert not (tmp_path / "holon-knowledge").exists()
    err = capsys.readouterr().err
    assert "Review preparation failed (validate)" in err
    assert "No ledger row was written" in err


def test_failing_resolution_exits_one_before_any_git_command(tmp_path, capsys, monkeypatch):
    fake_git = FakeGitCommands()
    loop_calls: list[tuple[tuple, dict]] = []

    def _failing_gh(argv, cwd):
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="no pull requests found")

    def _record_loop(*args, **kwargs):
        loop_calls.append((args, kwargs))

    runner_args = ["--agent=claude-agent", "--model=claude-fable-5-2"]
    monkeypatch.setattr(sys, "argv", ["review_loop", "90", *runner_args, f"--target-worktree={tmp_path}", "--json"])
    monkeypatch.setattr("sandbox_executor.review_target._default_run_gh", _failing_gh)
    monkeypatch.setattr(f"{ENTRYPOINT}.run_cmd", fake_git)
    monkeypatch.setattr(f"{ENTRYPOINT}.run_review_loop", _record_loop)

    with pytest.raises(SystemExit) as exit_info:
        review_loop_main()

    assert exit_info.value.code == 1
    assert fake_git.calls == []
    assert loop_calls == []
    data = json.loads(capsys.readouterr().out)
    assert data["consensus"] == {"approved": False, "status": "failed", "iterations": 0}
    assert "no pull requests found" in data["error"]


def test_default_gh_runner_sets_no_repository_env(tmp_path, monkeypatch):
    from sandbox_executor import review_target

    seen: dict = {}

    def _fake_run(argv, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(review_target.subprocess, "run", _fake_run)
    review_target._default_run_gh(["gh", "pr", "view", "90"], str(tmp_path))

    assert "env" not in seen
    assert seen["timeout"] == review_target.GH_TIMEOUT_SECONDS


@pytest.mark.parametrize("which", [None, "/usr/bin/gh"], ids=["no-gh", "gh"])
def test_empty_diff_guard_runs_without_auto_pr_and_without_gh(tmp_path, which):
    from sandbox_executor.flow import run_review_loop
    from sandbox_executor.review_target import DiffVerdict

    stack, verify, github = _green_patches(verdict=DiffVerdict.EMPTY, which=which)
    with stack:
        res = run_review_loop(_loop_ctx(tmp_path), target="feature/x", auto_pr=False, max_iterations=1)

    verify.assert_called_once()
    assert res["consensus"]["approved"] is False
    assert res["consensus"]["status"] == "rejected"
    assert _posts(github) == []


def test_empty_diff_guard_runs_for_a_pr_number_target(tmp_path, monkeypatch):
    from sandbox_executor.flow import run_review_loop
    from sandbox_executor.review_target import DiffVerdict, ReviewTarget

    resolved = ReviewTarget(raw="90", head_branch="feature/x", head_sha=PR_HEAD_SHA, pr_number=90)
    resolve_calls: list[tuple[tuple, dict]] = []

    def _fake_resolve(*args, **kwargs):
        resolve_calls.append((args, kwargs))
        return resolved

    stack, verify, github = _green_patches(verdict=DiffVerdict.EMPTY)
    with stack, monkeypatch.context() as mp:
        mp.setattr("sandbox_executor.review_target.resolve_review_target", _fake_resolve)
        res = run_review_loop(_loop_ctx(tmp_path, "90"), target="90", auto_pr=False, max_iterations=1)

    assert resolve_calls == [((str(tmp_path), "90"), {"run_gh": None})]
    assert verify.call_args.args[1] == resolved
    assert res["consensus"]["approved"] is False
    assert _posts(github) == []


def test_unresolvable_pr_target_fails_closed_without_posting(tmp_path, monkeypatch):
    from sandbox_executor.flow import run_review_loop
    from sandbox_executor.review_target import ReviewTargetError

    def _raise_target_error(*_args, **_kwargs):
        raise ReviewTargetError("gh missing")

    stack, verify, github = _green_patches()
    with stack, monkeypatch.context() as mp:
        mp.setattr("sandbox_executor.review_target.resolve_review_target", _raise_target_error)
        res = run_review_loop(_loop_ctx(tmp_path, "90"), target="90", auto_pr=False, max_iterations=1)

    verify.assert_not_called()
    assert res["consensus"]["approved"] is False
    assert res["consensus"]["status"] == "failed"
    assert "gh missing" in res["error"]
    assert _posts(github) == []
