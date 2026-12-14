"""Unit tests for containerised Holon Review Loop Agent."""

import json
import os
import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.entrypoint.review_loop import main as review_loop_main
from sandbox_executor.entrypoint.review_loop_prepare import run_cmd
from sandbox_executor.ledger import read_merged_rows

from tests.flow.github.fake_github import (
    FakeGitHub,
)
from tests.leak_assertions import assert_no_fragment, make_gh_probe
from tests.review_fakes import install_fake_reviewers
from tests.review_loop_stubs import (  # noqa: F401  (_CLEAN_MERGE and _ledger are re-exported for other test modules)
    _CLEAN_MERGE,
    _GREEN_CI,
    EXEC_TARGET,
    _ensemble_ctx,
    _green_github,
    _green_loop_patches,
    _green_patches,
    _ledger,
    _loop_ctx,
    _LoopStubs,
    _posts,
    _pr_opens,
    _rows,
)


@pytest.fixture(autouse=True)
def _sandboxed_clean_reviewers(monkeypatch):
    """Run every review-loop test inside a simulated sandbox with clean fake reviewers (no runner is ever called).

    Mergeability and CI then decide the outcome as they did before the real ensemble was wired in; the tests of the
    ensemble wiring and of the host refusal override this explicitly.
    """
    install_fake_reviewers(monkeypatch)


def _raise_effect(effect):
    raise effect() if isinstance(effect, type) else effect


class _CallSpy:
    def __init__(self, return_value=None, side_effect=None):
        self.return_value = return_value
        self.calls: list[SimpleNamespace] = []
        if isinstance(side_effect, BaseException) or (
            isinstance(side_effect, type) and issubclass(side_effect, BaseException)
        ):
            self._handler = lambda *_a, **_kw: _raise_effect(side_effect)
        elif callable(side_effect):
            self._handler = side_effect
        elif side_effect is not None:
            items = iter(side_effect)
            self._handler = lambda *_a, **_kw: next(items)
        else:
            self._handler = None

    def __call__(self, *args, **kwargs):
        self.calls.append(SimpleNamespace(args=args, kwargs=kwargs))
        if self._handler is not None:
            return self._handler(*args, **kwargs)
        return self.return_value

    @property
    def call_args(self) -> SimpleNamespace | None:
        return self.calls[-1] if self.calls else None

    @property
    def call_count(self) -> int:
        return len(self.calls)

    def assert_called_once(self) -> None:
        assert len(self.calls) == 1

    def assert_not_called(self) -> None:
        assert not self.calls


@contextmanager
def _prepared(branch: str):
    from sandbox_executor.review_target import ReviewTarget

    target = ReviewTarget(raw=branch, head_branch=branch, head_sha="a" * 40)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("sandbox_executor.entrypoint.review_loop_prepare._prepare_workspace", lambda *_a, **_kw: target)
        yield


class TestReviewLoopEntrypoint:
    """Test suite for entrypoint.review_loop."""

    def test_run_cmd_success(self):
        proc = run_cmd(["echo", "hello"], check=True)
        assert proc.returncode == 0
        assert "hello" in proc.stdout

    def test_run_cmd_failure_exits(self):
        with pytest.raises(SystemExit):
            run_cmd(["false"], check=True)

    def test_review_loop_main_consensus_approval_halts(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        ledger_dir = tmp_path / "holon-knowledge" / "ledger"
        ledger_dir.mkdir(parents=True, exist_ok=True)
        (tmp_path / ".git").mkdir()

        # Seed intent and plan ledger
        intents_file = ledger_dir / "intents.jsonl"
        intents_file.write_text(
            json.dumps({"branch": "I-100-test", "slug": "test", "description": "test intent"}) + "\n"
        )
        plans_file = ledger_dir / "plans.jsonl"
        plans_file.write_text(json.dumps({"plan_id": "P-200-test", "intent_branch": "I-100-test/_"}) + "\n")

        test_args = [
            "review_loop",
            "I-100-test/P-200-test/E-300-exec/_",
            "antigravity-agent",
            "gemini-3.8-flash-medium",
            "--max-iterations=5",
            f"--target-worktree={tmp_path}",
            "--dry-run",
        ]
        conflicts = _CallSpy()
        loop_spy = _CallSpy(
            return_value={
                "target": "I-100-test/P-200-test/E-300-exec/_",
                "consensus": {
                    "approved": True,
                    "score": 1.0,
                    "iterations": 1,
                    "status": "approved",
                },
                "ensemble_verdict": "APPROVED",
                "halted_for_human": True,
                "human_approval_command": "holon review approve I-100-test/P-200-test/E-300-exec/_",
                "ci_checks": {"total": 1, "passed": 1, "failed": 0, "pending": 0, "source": "local_tests"},
                "max_iterations": 5,
            }
        )
        monkeypatch.setattr(sys, "argv", test_args)
        monkeypatch.setattr(f"{ENTRYPOINT}.check_and_resolve_stage_conflicts", conflicts)
        monkeypatch.setattr(f"{ENTRYPOINT}.run_review_loop", loop_spy)

        with _prepared("I-100-test/P-200-test/E-300-exec/_"), pytest.raises(SystemExit) as exc_info:
            review_loop_main()

        assert exc_info.value.code == 0
        conflicts.assert_called_once()
        assert conflicts.call_args.args == ()
        assert conflicts.call_args.kwargs == {
            "repo_dir": str(tmp_path),
            "target_branch": "main",
            "stage_name": "review",
        }
        loop_spy.assert_called_once()
        ctx = loop_spy.call_args.kwargs["context"]
        assert ctx.execution_branch == "I-100-test/P-200-test/E-300-exec/_"
        assert ctx.agent == "antigravity-agent"
        assert ctx.model == "gemini-3.8-flash-medium"
        assert ctx.dry_run is True

    def test_review_loop_main_consensus_failure_exits_one(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        (tmp_path / ".git").mkdir()
        test_args = [
            "review_loop",
            "I-100-test/P-200-test/E-300-exec/_",
            "--agent=claude-agent",
            "--model=claude-3-5-sonnet",
            f"--target-worktree={tmp_path}",
            "--dry-run",
        ]
        loop_spy = _CallSpy(
            return_value={
                "target": "I-100-test/P-200-test/E-300-exec/_",
                "consensus": {
                    "approved": False,
                    "score": 0.0,
                    "iterations": 3,
                    "status": "failed",
                },
                "halted_for_human": False,
                "ci_checks": {"total": 1, "passed": 0, "failed": 1, "pending": 0, "source": "local_tests"},
                "max_iterations": 25,
            }
        )
        monkeypatch.setattr(sys, "argv", test_args)
        monkeypatch.setattr(f"{ENTRYPOINT}.check_and_resolve_stage_conflicts", _CallSpy())
        monkeypatch.setattr(f"{ENTRYPOINT}.run_review_loop", loop_spy)

        with _prepared("I-100-test/P-200-test/E-300-exec/_"), pytest.raises(SystemExit) as exc_info:
            review_loop_main()

        assert exc_info.value.code == 1

    def test_review_loop_main_json_output(self, tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch):
        (tmp_path / ".git").mkdir()
        test_args = [
            "review_loop",
            "I-100-test",
            f"--target-worktree={tmp_path}",
            "--json",
            "--dry-run",
        ]
        loop_spy = _CallSpy(
            return_value={
                "target": "I-100-test",
                "consensus": {"approved": True, "iterations": 1},
                "ensemble_verdict": "APPROVED",
                "max_iterations": 25,
            }
        )
        monkeypatch.setattr(sys, "argv", test_args)
        monkeypatch.setattr(f"{ENTRYPOINT}.check_and_resolve_stage_conflicts", _CallSpy())
        monkeypatch.setattr(f"{ENTRYPOINT}.run_review_loop", loop_spy)

        with _prepared("I-100-test"), pytest.raises(SystemExit) as exc_info:
            review_loop_main()

        assert exc_info.value.code == 0
        captured = capsys.readouterr()
        data = json.loads(captured.out)
        assert data["consensus"]["approved"] is True

    def test_review_loop_main_writes_result_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        (tmp_path / ".git").mkdir()
        result_file = tmp_path / "result.json"
        test_args = [
            "review_loop",
            "I-100-test",
            f"--target-worktree={tmp_path}",
            f"--result-file={result_file}",
            "--skip-post",
            "--dry-run",
        ]
        loop_spy = _CallSpy(
            return_value={
                "target": "I-100-test",
                "consensus": {"approved": True, "iterations": 1},
                "ensemble_verdict": "APPROVED",
                "max_iterations": 25,
            }
        )
        monkeypatch.setattr(sys, "argv", test_args)
        monkeypatch.setattr(f"{ENTRYPOINT}.check_and_resolve_stage_conflicts", _CallSpy())
        monkeypatch.setattr(f"{ENTRYPOINT}.run_review_loop", loop_spy)

        with _prepared("I-100-test"), pytest.raises(SystemExit) as exc_info:
            review_loop_main()

        assert exc_info.value.code == 0
        assert result_file.exists()
        data = json.loads(result_file.read_text())
        assert data["consensus"]["approved"] is True

    def test_review_loop_main_writes_result_file_on_prep_failure(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        from sandbox_executor.entrypoint.review_loop import ReviewPreparationError

        (tmp_path / ".git").mkdir()
        result_file = tmp_path / "result.json"
        test_args = [
            "review_loop",
            "I-100-test",
            f"--target-worktree={tmp_path}",
            f"--result-file={result_file}",
        ]
        monkeypatch.setattr(sys, "argv", test_args)
        monkeypatch.setattr(
            "sandbox_executor.entrypoint.review_loop_prepare._prepare_workspace",
            _CallSpy(side_effect=ReviewPreparationError("fetch", "Preparation failed: remote branch missing")),
        )
        monkeypatch.setattr(
            "sandbox_executor.entrypoint.review_loop_prepare._SCRATCH_LEDGER", str(tmp_path / "scratch.jsonl")
        )

        with pytest.raises(SystemExit) as exc_info:
            review_loop_main()

        assert exc_info.value.code == 1
        assert result_file.exists()
        data = json.loads(result_file.read_text())
        assert "Preparation failed" in data["error"]
        assert data["ensemble_verdict"] == "FAILED"

    def test_host_dispatched_prep_failure_goes_to_scratch_not_the_mounted_ledger(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from sandbox_executor.entrypoint.review_loop import ReviewPreparationError

        (tmp_path / ".git").mkdir()
        ledger = tmp_path / "holon-knowledge" / "ledger"
        ledger.mkdir(parents=True)
        scratch = tmp_path / "scratch.jsonl"
        test_args = [
            "review_loop",
            "I-100-test",
            f"--target-worktree={tmp_path}",
            f"--result-file={tmp_path / 'result.json'}",
        ]
        monkeypatch.setattr(sys, "argv", test_args)
        monkeypatch.setattr(
            "sandbox_executor.entrypoint.review_loop_prepare._prepare_workspace",
            _CallSpy(side_effect=ReviewPreparationError("validate", "stale HEAD")),
        )
        monkeypatch.setattr("sandbox_executor.entrypoint.review_loop_prepare._SCRATCH_LEDGER", str(scratch))

        with pytest.raises(SystemExit) as exc_info:
            review_loop_main()

        assert exc_info.value.code == 1
        assert not (ledger / "executions.jsonl").exists()
        (row,) = [json.loads(line) for line in scratch.read_text().splitlines()]
        assert row["action"] == "Review Loop preparation (validate) failed for I-100-test"


class TestCLIDispatchReviewLoop:
    """Test CLI dispatch of review-loop."""

    def test_cli_dispatches_docker_container_by_default(self, monkeypatch: pytest.MonkeyPatch):
        from sandbox_executor.cli import main as cli_main

        test_args = [
            "holon",
            "review-loop",
            "I-100/P-200/E-300/_",
            "--agent=antigravity-agent",
            "--model=gemini-3.8-flash-medium",
        ]
        for key in list(os.environ):
            monkeypatch.delenv(key, raising=False)
        docker_spy = _CallSpy(return_value=0)
        worktree_spy = _CallSpy(return_value="/work/flow-demo")
        monkeypatch.setattr(sys, "argv", test_args)
        monkeypatch.setattr("sandbox_executor.cli.run_docker_container", docker_spy)
        monkeypatch.setattr("sandbox_executor.cli.detect_holon_coherence", lambda *_a, **_kw: False)
        monkeypatch.setattr("sandbox_executor.git_flow_worktrees.resolve_review_worktree", worktree_spy)

        with pytest.raises(SystemExit) as exc_info:
            cli_main()

        assert exc_info.value.code == 0
        docker_spy.assert_called_once()
        role, image, container_args = docker_spy.call_args.args
        assert role == "review-loop"
        assert "holon/agent-antigravity" in image
        assert "I-100/P-200/E-300/_" in container_args
        assert worktree_spy.call_args.args == (os.path.abspath("."), "I-100/P-200/E-300/_")
        assert docker_spy.call_args.kwargs["target_worktree"] == "/work/flow-demo"

    def test_cli_local_flag_dispatches_local_runner(self, monkeypatch: pytest.MonkeyPatch):
        from sandbox_executor.cli import main as cli_main

        test_args = [
            "holon",
            "review-loop",
            "I-100/P-200/E-300/_",
            "--local",
        ]
        local_spy = _CallSpy(return_value=0)
        monkeypatch.setattr(sys, "argv", test_args)
        monkeypatch.setenv("HOLON_AGENT", "antigravity-agent")
        monkeypatch.setenv("HOLON_MODEL", "gemini-3.8-flash-medium")
        monkeypatch.setattr("sandbox_executor.flow.run_review_loop_cli", local_spy)
        monkeypatch.setattr("sandbox_executor.cli.detect_holon_coherence", lambda *_a, **_kw: False)

        with pytest.raises(SystemExit) as exc_info:
            cli_main()

        assert exc_info.value.code == 0
        local_spy.assert_called_once()


class TestReviewLoopGitHubCLIDiagnostics:
    """Test suite verifying GitHub CLI (gh) detection and diagnostics in review loop."""

    def test_post_pr_review_consensus_detects_gh_and_executes_commands(self, monkeypatch: pytest.MonkeyPatch):
        from sandbox_executor.flow import post_pr_review_consensus

        from tests.review_fakes import clean_reviewer

        run_spy = _CallSpy(return_value=SimpleNamespace(returncode=0, stdout="Success", stderr=""))
        monkeypatch.setattr(shutil, "which", lambda *_a, **_kw: "/usr/bin/gh")
        monkeypatch.setattr(subprocess, "run", run_spy)
        consensus_data = {
            "approved": True,
            "ensemble_verdict": "APPROVED",
            "status": "approved",
            "iterations": 1,
            "max_review_iterations": 25,
        }
        res = post_pr_review_consensus(
            repo_dir="/tmp", target="123", consensus_data=consensus_data, reviewers=[clean_reviewer(1)]
        )

        assert res["gh_available"] is True
        assert res["dual_posted"] is True
        assert res["discussion_comment"]["attempted"] is False
        assert res["discussion_comment"]["success"] is False
        assert res["official_review"]["success"] is True
        assert run_spy.call_count == 1
        review_call = run_spy.calls[0].args[0]
        assert review_call[:5] == ["gh", "pr", "review", "123", "--approve"]

    @pytest.mark.parametrize(
        ("verdict", "reviewers"),
        [("APPROVED", []), (None, [1]), ("FAILED", [1])],
        ids=["zero-reviewers", "no-ensemble-verdict", "failed-ensemble"],
    )
    def test_post_pr_review_consensus_never_approves_without_a_completed_approving_ensemble(
        self, verdict, reviewers, monkeypatch: pytest.MonkeyPatch
    ):
        from sandbox_executor.flow import post_pr_review_consensus

        from tests.review_fakes import clean_reviewer

        consensus_data = {"approved": True, "ensemble_verdict": verdict, "status": "approved", "iterations": 1}
        run_spy = _CallSpy(return_value=SimpleNamespace(returncode=0, stdout="Success", stderr=""))
        monkeypatch.setattr(shutil, "which", lambda *_a, **_kw: "/usr/bin/gh")
        monkeypatch.setattr(subprocess, "run", run_spy)
        res = post_pr_review_consensus(
            repo_dir="/tmp",
            target="123",
            consensus_data=consensus_data,
            reviewers=[clean_reviewer(i) for i in reviewers],
        )

        assert res["official_review"]["flag"] == "--comment"
        review_call = run_spy.calls[0].args[0]
        assert review_call[:5] == ["gh", "pr", "review", "123", "--comment"]
        assert "--approve" not in review_call

    @pytest.mark.parametrize("verdict", ["CHANGES_REQUESTED", None])
    def test_post_pr_review_consensus_approved_flag_alone_never_approves(
        self, verdict, monkeypatch: pytest.MonkeyPatch
    ):
        from sandbox_executor.flow import post_pr_review_consensus

        from tests.review_fakes import clean_reviewer

        consensus_data = {"approved": True, "ensemble_verdict": verdict, "status": "approved", "ensemble_size": 1}
        run_spy = _CallSpy(return_value=SimpleNamespace(returncode=0, stdout="Success", stderr=""))
        monkeypatch.setattr(shutil, "which", lambda *_a, **_kw: "/usr/bin/gh")
        monkeypatch.setattr(subprocess, "run", run_spy)
        post_pr_review_consensus(
            repo_dir="/tmp", target="123", consensus_data=consensus_data, reviewers=[clean_reviewer(1)]
        )

        review_call = run_spy.calls[0].args[0]
        assert review_call[:5] == ["gh", "pr", "review", "123", "--comment"]
        body = review_call[review_call.index("--body") + 1]
        assert body.startswith("## ❌ Ensemble Consensus Review — CHANGES REQUESTED")
        assert "APPROVED (" not in body

    def test_post_pr_review_consensus_diagnostics_when_gh_missing(self, monkeypatch: pytest.MonkeyPatch):
        from sandbox_executor.flow import post_pr_review_consensus

        monkeypatch.setattr(shutil, "which", lambda *_a, **_kw: None)
        consensus_data = {"approved": True, "status": "approved", "iterations": 1}
        res = post_pr_review_consensus(repo_dir="/tmp", target="123", consensus_data=consensus_data)

        assert res["gh_available"] is False
        assert res["dual_posted"] is False
        assert res["discussion_comment"]["attempted"] is False
        assert "not available in PATH" in res["diagnostics"]
        assert "not available in PATH" in res["discussion_comment"]["output"]
        assert res["official_review"]["attempted"] is False
        assert "not available in PATH" in res["official_review"]["output"]

    def test_post_pr_review_consensus_diagnostics_when_gh_fails_nonzero(self, monkeypatch: pytest.MonkeyPatch):
        from sandbox_executor.flow import post_pr_review_consensus

        run_spy = _CallSpy(
            side_effect=[
                SimpleNamespace(returncode=1, stdout="", stderr="HTTP 502 Bad Gateway"),
                SimpleNamespace(returncode=1, stdout="", stderr="HTTP 502 Bad Gateway"),
            ]
        )
        monkeypatch.setattr(shutil, "which", lambda *_a, **_kw: "/usr/bin/gh")
        monkeypatch.setattr(subprocess, "run", run_spy)

        consensus_data = {"approved": True}
        res = post_pr_review_consensus(repo_dir="/tmp", target="123", consensus_data=consensus_data)

        assert res["gh_available"] is True
        assert res["dual_posted"] is False
        assert res["official_review"]["success"] is False
        assert "exit code 1" in res["official_review"]["output"]
        assert "HTTP 502 Bad Gateway" in res["official_review"]["output"]
        assert res["discussion_comment"]["attempted"] is True
        assert res["discussion_comment"]["success"] is False
        assert "exit code 1" in res["discussion_comment"]["output"]
        assert "HTTP 502 Bad Gateway" in res["discussion_comment"]["output"]
        assert "Review posting failed" in res["diagnostics"]


@pytest.fixture
def clone_leak_env(monkeypatch):
    sample = make_gh_probe()
    for name in ("GH_TOKEN", "HOLON_AGENT_KEY", "HOLON_MITM_WEB_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", sample)
    url = f"https://x-access-token:{sample}@github.com/myorg/myrepo.git"
    argv = ["git", "clone", "--branch", "I-1792762862-x/_", "--single-branch", "--depth", "1", url, "."]
    failed = SimpleNamespace(
        returncode=128,
        stdout=f"Cloning into '.' from {url}",
        stderr=f"fatal: unable to access '{url}/': The requested URL returned error: 403",
    )
    return sample, argv, failed


def test_run_cmd_clone_echo_and_failure_carry_no_token_fragment(clone_leak_env, capsys, monkeypatch):
    sample, argv, failed = clone_leak_env
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: failed)
    with pytest.raises(SystemExit):
        run_cmd(argv, check=True)
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert_no_fragment(output, sample)
    assert "Running: git clone --branch I-1792762862-x/_ --single-branch" in output
    assert "github.com/myorg/myrepo.git" in output
    assert "returned error: 403" in output


# --------------------------------------------------------------------------------------
# Fail-closed entrypoint preparation: resolve, then validate the mounted worktree in place
# --------------------------------------------------------------------------------------

PR_HEAD_SHA = "0123456789abcdef0123456789abcdef01234567"
ENTRYPOINT = "sandbox_executor.entrypoint.review_loop"


#: The origin URL the fake git reports.
FAKE_REPO_URL = "https://github.com/acme/widgets.git"


class FakeGitCommands:
    """A fake ``run_cmd`` that records argv and answers git commands from a small rule table."""

    def __init__(
        self,
        head_sha: str = PR_HEAD_SHA,
        fail_on: tuple[str, ...] = (),
        heads: list[str] | None = None,
        origin_url: str = FAKE_REPO_URL,
        branch: str = "",
    ):
        self.calls: list[list[str]] = []
        self._head_sha = head_sha
        self._fail_on = fail_on
        # Successive answers for 'git rev-parse HEAD'; the last one repeats.
        self._heads = list(heads or [head_sha])
        self._origin_url = origin_url
        # What 'git symbolic-ref --short -q HEAD' reports; empty reads as a detached HEAD.
        self._branch = branch

    def __call__(self, args, cwd=None, env=None, check=True):
        self.calls.append(list(args))
        verb = args[1] if len(args) > 1 else ""
        if verb in self._fail_on:
            return subprocess.CompletedProcess(args, 128, stdout="", stderr=f"fatal: {verb} failed")
        if verb == "remote" and args[2:4] == ["get-url", "origin"]:
            return subprocess.CompletedProcess(args, 0, stdout=f"{self._origin_url}\n", stderr="")
        if verb == "symbolic-ref":
            if args[-1].startswith("refs/heads/"):
                # The re-attach of a HEAD detached at the branch tip ('git symbolic-ref ... HEAD refs/heads/<b>').
                self._branch = args[-1].removeprefix("refs/heads/")
            return subprocess.CompletedProcess(args, 0 if self._branch else 1, stdout=f"{self._branch}\n", stderr="")
        if verb == "rev-parse" and any("HEAD" in a for a in args):
            head = self._heads.pop(0) if len(self._heads) > 1 else self._heads[0]
            return subprocess.CompletedProcess(args, 0, stdout=f"{head}\n", stderr="")
        if verb == "rev-parse":
            return subprocess.CompletedProcess(args, 0, stdout=f"{self._head_sha}\n", stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")


def _fake_gh(head_branch: str = "feature/x"):
    payload = {
        "number": 90,
        "headRefName": head_branch,
        "headRefOid": PR_HEAD_SHA,
        "baseRefName": "release",
        "title": "T",
        "body": "B",
    }
    calls: list[list[str]] = []

    def _run(argv, cwd):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

    return _run, calls


def _ledger_rows(repo_dir: Path) -> list[dict]:
    return read_merged_rows(str(repo_dir / "holon-knowledge" / "ledger" / "executions.jsonl"))


def _run_entrypoint(repo_dir: Path, target: str, fake_git: FakeGitCommands, *extra: str):
    run_gh, gh_calls = _fake_gh()
    github = FakeGitHub()
    (repo_dir / ".git").mkdir(exist_ok=True)
    loop_result = {
        "target": target,
        "consensus": {"approved": True, "status": "approved", "iterations": 1},
        "ensemble_verdict": "APPROVED",
    }
    loop_spy = _CallSpy(return_value=loop_result)
    with pytest.MonkeyPatch.context() as mp, pytest.raises(SystemExit) as exit_info:
        mp.setattr(sys, "argv", ["review_loop", target, f"--target-worktree={repo_dir}", *extra])
        mp.setattr("sandbox_executor.review_target._default_run_gh", run_gh)
        mp.setattr("sandbox_executor.entrypoint.review_loop_prepare.run_cmd", fake_git)
        mp.setattr(f"{ENTRYPOINT}.check_and_resolve_stage_conflicts", _CallSpy())
        mp.setattr(f"{ENTRYPOINT}.run_review_loop", loop_spy)
        mp.setattr("sandbox_executor.flow.review.loop.GitHubAdapter", lambda *_a, **_kw: github)
        review_loop_main()
    return exit_info.value.code, loop_spy, github, gh_calls


#: git verbs that would change, re-create or network-sync the mounted host worktree during preparation.
_DESTRUCTIVE_GIT_VERBS = ("clone", "fetch", "reset", "clean", "checkout", "rebase", "merge")


def _loop(tmp_path: Path, ensemble, *, size: int = 3, merge=None, ci=None, **ctx_kwargs):
    from sandbox_executor.flow import run_review_loop

    budget = ctx_kwargs.pop("budget", 5)

    ctx = _ensemble_ctx(tmp_path, **ctx_kwargs)
    with _LoopStubs(merge, ci) as stubs:
        res = run_review_loop(
            ctx, target=EXEC_TARGET, max_iterations=budget, ensemble_size=size, run_ensemble_fn=ensemble
        )
    return res, stubs.github, ctx


def _leave_findings_open(target, iteration, findings, action_ids, rejected_findings):
    return {"dispositions": [], "head_sha": target.head_sha, "pushed": False}


def test_host_dispatch_label_flows_into_ledger_rows_and_the_posted_heading(tmp_path, monkeypatch):
    from sandbox_executor.flow import run_review_loop
    from sandbox_executor.review_ensemble import ConsensusVerdict, serialize_review_outcome

    from tests.review_fakes import objecting_reviewer

    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)
    dispatched: list[list[str]] = []

    def fake_dispatch(role, runner, model, args, **kwargs):
        dispatched.append(list(args))
        payload = serialize_review_outcome([objecting_reviewer(1)], ConsensusVerdict.CHANGES_REQUESTED)
        Path(kwargs["result_file"]).write_text(json.dumps(payload), encoding="utf-8")
        return 1

    ctx = _ensemble_ctx(tmp_path, dispatcher=fake_dispatch)
    with _LoopStubs() as stubs:
        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=1,
            ensemble_size=1,
            first_iteration=4,
            run_resolver_fn=_leave_findings_open,
        )

    args = dispatched[0]
    assert "--iteration=4" in args
    assert "--max-iterations=1" in args
    assert res["consensus"]["iterations"] == 4
    assert res["consensus"]["passes"] == 1
    # Label units stay paired: the label (4) reports against the label budget (4), not the remaining pass limit (1).
    assert res["consensus"]["max_review_iterations"] == 4
    assert res["total_iterations"] == 4
    assert res["max_iterations"] == 4
    rev_rows = _rows(tmp_path, "ACT-REV")
    assert rev_rows
    assert {r["review_iteration"] for r in rev_rows} == {4}
    ((_target, _flag, body),) = stubs.posts()
    assert body.startswith("## ❌ Ensemble Consensus Review — CHANGES REQUESTED (Iteration 4)")


def test_standalone_loop_labels_still_start_at_one(tmp_path):
    from tests.review_fakes import FakeEnsemble, objecting_reviewer

    res, _, _ = _loop(tmp_path, FakeEnsemble([objecting_reviewer(1)]), size=1)

    assert res["total_iterations"] == 1
    assert res["max_iterations"] == 5
    assert {r["review_iteration"] for r in _rows(tmp_path, "ACT-REV")} == {1}


def _entrypoint_loop_kwargs(tmp_path: Path, *extra: str) -> dict:
    (tmp_path / ".git").mkdir(exist_ok=True)
    argv = [
        "review_loop",
        EXEC_TARGET,
        "fake-agent",
        "fake-model",
        f"--target-worktree={tmp_path}",
        "--dry-run",
        *extra,
    ]
    loop_spy = _CallSpy(return_value={"consensus": {"approved": False, "iterations": 1}})
    with pytest.MonkeyPatch.context() as mp, _prepared(EXEC_TARGET), pytest.raises(SystemExit):
        mp.setattr(sys, "argv", argv)
        mp.setattr(f"{ENTRYPOINT}.check_and_resolve_stage_conflicts", _CallSpy())
        mp.setattr(f"{ENTRYPOINT}.run_cmd", _CallSpy(return_value=SimpleNamespace(returncode=1, stdout="", stderr="")))
        mp.setattr(f"{ENTRYPOINT}.run_review_loop", loop_spy)
        review_loop_main()
    return loop_spy.call_args.kwargs


def test_entrypoint_passes_the_iteration_label_separately_from_the_pass_limit(tmp_path):
    kwargs = _entrypoint_loop_kwargs(tmp_path, "--iteration=7", "--max-iterations=1")

    assert kwargs["first_iteration"] == 7
    assert kwargs["max_iterations"] == 1


def test_entrypoint_defaults_keep_the_standalone_loop(tmp_path):
    kwargs = _entrypoint_loop_kwargs(tmp_path)

    assert kwargs["first_iteration"] == 1
    assert kwargs["max_iterations"] == 25


def test_entrypoint_rejects_an_iteration_label_below_one(tmp_path, capsys, monkeypatch):
    argv = ["review_loop", EXEC_TARGET, f"--target-worktree={tmp_path}", "--iteration=0"]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exc:
        review_loop_main()

    assert exc.value.code != 0
    assert "--iteration must be at least 1" in capsys.readouterr().err


def test_standalone_review_command_forwards_its_own_limit_and_no_label():
    import argparse

    from sandbox_executor.cli.commands.review import _build_container_review_args

    args = argparse.Namespace(
        target=EXEC_TARGET, agent="fake-agent", model="fake-model", max_iterations=5, ensemble_size=3
    )
    container_args = _build_container_review_args(args)

    assert "--max-iterations=5" in container_args
    assert not [a for a in container_args if a.startswith("--iteration")]


def _real_git(cwd, *args) -> str:
    res = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return (res.stdout or "").strip()


def _isolate_git_global_config(monkeypatch, tmp_path):
    """Point git's global config at a throwaway file so the production ``safe.directory`` write and any
    identity reads never touch the host's real ``~/.gitconfig``."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))


def _seed_local_remote(tmp_path):
    """A bare local remote with one commit on main carrying a ledger file; returns (remote, seed) paths."""
    remote = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    seed.mkdir()
    _real_git(tmp_path, "init", "--bare", "-b", "main", str(remote))
    _real_git(tmp_path, "init", "-b", "main", str(seed))
    _real_git(seed, "config", "user.email", "test@holon.com")
    _real_git(seed, "config", "user.name", "Holon Test")
    ledger = seed / "holon-knowledge" / "ledger"
    ledger.mkdir(parents=True)
    (ledger / "executions.jsonl").write_text('{"execution_id": "E-1"}\n', encoding="utf-8")
    _real_git(seed, "add", "-A")
    _real_git(seed, "commit", "-qm", "seed")
    _real_git(seed, "remote", "add", "origin", str(remote))
    _real_git(seed, "push", "-q", "origin", "main")
    return remote, seed


def test_load_resolver_findings_normalizes_rows_and_ignores_invalid_inputs(tmp_path: Path):
    from sandbox_executor.entrypoint.review_loop import _load_resolver_findings

    assert _load_resolver_findings(None) == ([], {})
    assert _load_resolver_findings(str(tmp_path / "missing.json")) == ([], {})

    broken = tmp_path / "broken.json"
    broken.write_text("{not-json", encoding="utf-8")
    assert _load_resolver_findings(str(broken)) == ([], {})

    findings_file = tmp_path / "findings.json"
    findings_file.write_text(
        json.dumps(
            {
                "findings": [
                    "not-a-dict",
                    {
                        "id": "FIND-1",
                        "severity": "IMPORTANT",
                        "file": "a.py",
                        "line": True,
                        "reviewers": [2, "x"],
                        "summary": "s",
                        "recommendation": "r",
                        "introduced_by_action_id": "ACT-42",
                    },
                    {"path": "b.py", "line": 12, "reviewers": []},
                ]
            }
        ),
        encoding="utf-8",
    )
    rows, action_ids = _load_resolver_findings(str(findings_file))
    assert len(rows) == 2
    assert rows[0].id == "FIND-1"
    assert rows[0].severity == "important"
    assert rows[0].path == "a.py"
    assert rows[0].line is None
    assert rows[0].reviewers == (2,)
    assert rows[1].id == "R1-F3"
    assert rows[1].line == 12
    assert rows[1].reviewers == (1,)
    assert action_ids == {"FIND-1": "ACT-42"}


def test_write_json_result_file_warns_on_oserror(tmp_path: Path, capsys):
    from sandbox_executor.entrypoint.review_loop_prepare import _write_json_result_file

    target_dir = tmp_path / "dir_not_file"
    target_dir.mkdir()
    _write_json_result_file(str(target_dir), {"ok": True})
    assert "Warning: could not write result file" in capsys.readouterr().err
