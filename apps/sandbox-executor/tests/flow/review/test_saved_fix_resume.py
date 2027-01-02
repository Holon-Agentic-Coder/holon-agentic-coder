from __future__ import annotations

import json
import os
import tempfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint.rejected_attempt import previous_failure_section
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.context import FlowStage
from sandbox_executor.flow.host_remote import HostRemoteError
from sandbox_executor.flow.review import (
    local_tests,
    refused_head_rollback,
    resolver,
    saved_fix_resume,
    streaming_drops,
)
from sandbox_executor.flow.review.git_identity import _review_git_env
from sandbox_executor.flow.review.ledger_commit import _can_batch_branch_push, _set_review_push_batching
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.resolver import ResolverInput, ResolverOutcome
from sandbox_executor.flow.review.resolver_partial_edits import _preserve_partial_resolver_edits
from sandbox_executor.flow.review.saved_fix_resume import _try_saved_fix_then_carried_pass
from sandbox_executor.flow.review.streaming_dispatch import _run_streaming_pass
from sandbox_executor.flow.worktree_edit_backup import _back_up_uncommitted_worktree_edits
from sandbox_executor.review_report import FindingRow
from sandbox_executor.saved_fix_handover import PATCH_RELATIVE_PATH, handover_waits, read_handover, write_handover
from sandbox_executor.workspace_mount import SANDBOX_WORKSPACE_MOUNT

from tests.flow.review.test_streaming_resolvers import (
    CARRIED_ROW,
    HYGIENE,
    LINT,
    STREAMING_TARGET,
    _check,
    _ci_inputs,
    _init_git_repo,
    _status,
)
from tests.process_helpers import checked_git

SAVED_PATCH = "diff --git a/alpha.py b/alpha.py\n--- a/alpha.py\n+++ b/alpha.py\n@@ -1 +1 @@\n-VAL = 1\n+VAL = 2\n"
HANDOVER_TESTS = ("tests/test_alpha.py::test_value",)
HANDOVER_REASON = "Pre-push tests failed"
SAVED_FIX_HEADING = "## Saved fix of the stopped resolver did not pass the checks"


def _hand_over(repo: Path, branch: str = STREAMING_TARGET.head_branch) -> None:
    source = repo.parent / "saved.patch"
    source.write_text(SAVED_PATCH, encoding="utf-8")
    assert write_handover(str(repo), branch, str(source), HANDOVER_TESTS, HANDOVER_REASON) is True


class _Recorder:
    def record(self, _iteration: int, _dispositions: Any) -> int:
        return 0


class _Gate:
    def accept_resolver_evidence(self, _sha: str, _rejected: Any) -> None:
        return None


def _streaming_round(repo: Path, base_sha: str) -> tuple[Any, _ReviewLoopState, list[str]]:
    poll1 = _status(_check(HYGIENE, "fail", "101"), _check(LINT, "pending"))
    poll3 = _status(_check(HYGIENE, "fail", "101"), _check(LINT, "pass"))
    polls_seen = [1]

    def probe() -> dict[str, Any]:
        polls_seen[0] += 1
        return poll3 if polls_seen[0] >= 2 else poll1

    seen: list[str] = []

    def resolver_fn(*, findings: list[FindingRow], **_kwargs: Any) -> ResolverOutcome:
        seen.extend(finding.summary for finding in findings)
        return ResolverOutcome(head_sha=base_sha, pushed=False, tests_passed=True, test_summary="ok")

    state = _ReviewLoopState.create(2, 5, False, review_target="feature/streaming")
    state.iteration = 2
    state.resolved_target = replace(STREAMING_TARGET, head_sha=base_sha)
    state.last_ci_status = poll1
    state.carried_rows = [CARRIED_ROW]
    rt = SimpleNamespace(
        context=FlowContext(repo_dir=str(repo), agent="a", model="m", token_reduce=False),
        repo_dir=str(repo),
        resolver_enabled=True,
        effective_dry_run=False,
        ci_seams=_ci_inputs(probe, steps={HYGIENE: ["Run hygiene"]}),
        run_resolver_fn=resolver_fn,
        test_gate=_Gate(),
        recorder=_Recorder(),
    )
    return rt, state, seen


def _skip_lines(rt: Any) -> list[str]:
    return [line.split("[Review Loop] ", 1)[1] for line in rt.context.logs if "Skipping streaming" in line]


def test_a_waiting_handover_skips_streaming_for_one_resolver_on_the_branch(tmp_path: Path) -> None:
    repo, _remote, base_sha = _init_git_repo(tmp_path, {"alpha.py": "VAL = 1\n"})
    rt, state, seen = _streaming_round(repo, base_sha)
    _hand_over(repo)

    assert _run_streaming_pass(rt, state, []) is False

    assert seen == []
    assert _skip_lines(rt) == [
        "Skipping streaming at iteration 2 for the saved fix; running one resolver on the branch."
    ]
    assert handover_waits(str(repo)) is True


def test_streaming_runs_as_before_when_no_handover_waits(tmp_path: Path) -> None:
    repo, _remote, base_sha = _init_git_repo(tmp_path, {"alpha.py": "VAL = 1\n"})
    rt, state, seen = _streaming_round(repo, base_sha)

    assert _run_streaming_pass(rt, state, []) is True

    assert any(CARRIED_ROW.summary in summary for summary in seen)
    assert _skip_lines(rt) == []


def test_the_no_code_round_skip_keeps_its_log_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _remote, base_sha = _init_git_repo(tmp_path, {"alpha.py": "VAL = 1\n"})
    rt, state, seen = _streaming_round(repo, base_sha)
    monkeypatch.setattr(streaming_drops, "_use_single_resolver", lambda _context, _sha: True)

    assert _run_streaming_pass(rt, state, []) is False

    assert seen == []
    assert _skip_lines(rt) == [
        "Skipping streaming at iteration 2 after a no-code round; running one resolver on the branch."
    ]


def _single_resolver_pass(
    repo: Path, base_sha: str, monkeypatch: pytest.MonkeyPatch, *, error: str | None = None, dry_run: bool = False
) -> str:
    monkeypatch.setattr(resolver, "finalize_resolver_turn", lambda _context, _target, _iteration, outcome: outcome)
    prompts: list[str] = []

    def resolver_fn(*, target: Any, **_kwargs: Any) -> ResolverOutcome:
        prompts.append(previous_failure_section(str(repo), target.head_sha))
        return ResolverOutcome(head_sha=base_sha, pushed=False, error=error)

    context = FlowContext(repo_dir=str(repo), agent="a", model="m", token_reduce=False, dry_run=dry_run)
    target = replace(STREAMING_TARGET, head_sha=base_sha)
    outcome = resolver._invoke_resolver_pass(context, target, 2, ResolverInput(findings=[CARRIED_ROW]), resolver_fn)
    assert outcome.error == error
    [prompt] = prompts
    return prompt


def test_exactly_one_resolver_pass_gets_the_handover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _remote, base_sha = _init_git_repo(tmp_path, {"alpha.py": "VAL = 1\n"})
    _hand_over(repo)

    first = _single_resolver_pass(repo, base_sha, monkeypatch)
    second = _single_resolver_pass(repo, base_sha, monkeypatch)

    assert SAVED_FIX_HEADING in first and "`.holon/review/rejected/saved-fix.patch`" in first
    assert "- `tests/test_alpha.py::test_value`" in first and HANDOVER_REASON in first
    assert second == ""
    assert handover_waits(str(repo)) is False
    assert not (repo / ".holon/review/rejected/saved-fix.patch").exists()


def test_a_pass_that_failed_leaves_the_handover_for_the_next_resolver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _remote, base_sha = _init_git_repo(tmp_path, {"alpha.py": "VAL = 1\n"})
    _hand_over(repo)

    failed = _single_resolver_pass(repo, base_sha, monkeypatch, error="resolver container exited 125")
    next_pass = _single_resolver_pass(repo, base_sha, monkeypatch)

    assert SAVED_FIX_HEADING in failed
    assert next_pass == failed
    assert handover_waits(str(repo)) is False


def test_a_dry_run_pass_leaves_the_handover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _remote, base_sha = _init_git_repo(tmp_path, {"alpha.py": "VAL = 1\n"})
    _hand_over(repo)

    _single_resolver_pass(repo, base_sha, monkeypatch, dry_run=True)

    assert handover_waits(str(repo)) is True
    assert (repo / ".holon/review/rejected/saved-fix.patch").read_text(encoding="utf-8") == SAVED_PATCH


BRANCH = "feature/streaming"
HEAD = ("rev-parse", "HEAD")
REMOTE_HEAD = ("rev-parse", f"refs/heads/{BRANCH}")
STATUS = ("status", "--porcelain", "--untracked-files=all")
RECORD_KEY = "saved_resolver_fix"
FAILED_TEST = "tests/test_alpha.py::test_value"
LEDGER_ROWS, LEDGER_ROW = "holon-knowledge/ledger/executions.jsonl", '{"action_id": "ACT-1"}\n'
FIX_FILES = {".gitignore": ".holon/\n", "alpha.py": "VAL = 1\n", "beta.py": "VAL = 1\n"}
ALPHA_FIX: dict[str, str | bytes | None] = {"alpha.py": "VAL = 2\n"}
NO_RESULT_REASON = "Resolver container exited with code 127 and produced no resolver result"
CHECK_RESULTS: dict[str, tuple[int, dict[str, Any] | None]] = {
    "pass": (
        0,
        {
            "lint_passed": True,
            "tests_passed": True,
            "test_summary": "3 passed",
            "test_mode": "full",
            "test_seconds": 1.5,
        },
    ),
    "tests": (
        1,
        {"lint_passed": True, "tests_passed": False, "error": "Pre-push tests failed", "failed_tests": [FAILED_TEST]},
    ),
    "lint": (1, {"lint_passed": False, "tests_passed": False, "error": "Lint failed: E501 line too long"}),
    "touch-set": (
        1,
        {
            "lint_passed": False,
            "tests_passed": False,
            "error": "touch_set_violation: alpha.py is outside the touch set",
        },
    ),
    "could-not-run": (127, None),
    "stopped-after-commit": (0, {}),
}


class _FixCheck:
    def __init__(self, repo: Path, events: list[str]) -> None:
        self.repo, self.events, self.verdict = repo, events, "pass"
        self.calls: list[tuple[str, list[str]]] = []
        self.payload: dict[str, Any] = {}
        self.status_at_check = self.index_at_check = ""

    def __call__(self, role: str, _agent: Any, _model: Any, role_args: list[str], **options: Any) -> int:
        self.events.append("check")
        self.calls.append((role, list(role_args)))
        result_file = Path(options["result_file"])
        self.payload = json.loads(result_file.read_text(encoding="utf-8"))
        self.status_at_check = checked_git(self.repo, *STATUS, strip=False)
        self.index_at_check = checked_git(self.repo, "ls-files", "--stage")
        if self.verdict == "stopped":
            raise KeyboardInterrupt
        if self.verdict == "dispatch-error":
            raise RuntimeError("container engine is gone")
        exit_code, fields = CHECK_RESULTS[self.verdict]
        if fields is None:
            return exit_code
        if exit_code == 0:
            checked_git(self.repo, "add", "-A")
            checked_git(self.repo, "commit", "-q", "-m", "fix(review): saved fix", env=_review_git_env(os.environ))
        if self.verdict == "stopped-after-commit":
            raise KeyboardInterrupt
        head = checked_git(self.repo, *HEAD)
        written = {"resolver": True, "dispositions": [], "head_sha": head, **fields}
        result_file.write_text(json.dumps(written), encoding="utf-8")
        return exit_code


class _Resume:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str]) -> None:
        self.repo, self.remote, self.base = _init_git_repo(tmp_path, files)
        self.events: list[str] = []
        self.check = _FixCheck(self.repo, self.events)
        self.context = FlowContext(
            repo_dir=str(self.repo), agent="a", model="m", token_reduce=False, dispatcher=self.check
        )
        self.state = _ReviewLoopState.create(2, 5, False, review_target=BRANCH)
        self.state.resolved_target = replace(STREAMING_TARGET, head_sha=self.base)
        self.gate = local_tests._ReviewTestGate(self.context, str(self.repo))
        self.rt: Any = SimpleNamespace(
            context=self.context,
            repo_dir=str(self.repo),
            resolver_enabled=True,
            effective_dry_run=False,
            test_gate=self.gate,
            exec_file=str(tmp_path / "executions.jsonl"),
            review_target=BRANCH,
        )
        self.scratch = tmp_path / "scratch"
        self.scratch.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(self.scratch))
        monkeypatch.setattr(saved_fix_resume, "_run_carried_pre_pass", self._carried_pass)

    def _carried_pass(self, _rt: Any, state: _ReviewLoopState) -> None:
        assert state.resolved_target is not None
        self.events.append(f"carried:{state.resolved_target.head_sha}")

    def save_fix(self, edits: dict[str, str | bytes | None]) -> Path:
        for rel, content in edits.items():
            path = self.repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            if content is None:
                path.unlink()
            elif isinstance(content, bytes):
                path.write_bytes(content)
            else:
                path.write_text(content, encoding="utf-8")
        _preserve_partial_resolver_edits(self.context, 1, ResolverOutcome(error="resolver stopped"))
        assert checked_git(self.repo, *STATUS) == ""
        return Path(self.context.review_state[RECORD_KEY])

    def commit_locally(self, rel: str, content: str) -> str:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        checked_git(self.repo, "add", "-A")
        checked_git(self.repo, "commit", "-q", "-m", f"change {rel}", env=_review_git_env(os.environ))
        return checked_git(self.repo, *HEAD)

    def advance_head(self, rel: str, content: str) -> str:
        new_head = self.commit_locally(rel, content)
        checked_git(self.repo, "push", "-q", "origin", BRANCH)
        assert self.state.resolved_target is not None
        self.state.resolved_target = replace(self.state.resolved_target, head_sha=new_head)
        return new_head

    def fix_logs(self) -> list[str]:
        return [line.split("Saved resolver fix", 1)[1] for line in self.context.logs if "Saved resolver fix" in line]

    def leftovers(self) -> list[str]:
        transport_dir = Path.home() / ".holon" / "tmp"
        transports = sorted(path.name for path in transport_dir.iterdir()) if transport_dir.is_dir() else []
        return [*sorted(path.name for path in self.scratch.iterdir()), *transports]


@pytest.fixture
def run(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Resume:
    files = getattr(request, "param", FIX_FILES)
    return _Resume(tmp_path, monkeypatch, files)


def test_a_saved_fix_that_passes_is_pushed_before_any_agent_runs(run: _Resume) -> None:
    patch = run.save_fix(ALPHA_FIX)
    _hand_over(run.repo)

    _try_saved_fix_then_carried_pass(run.rt, run.state)

    new_head = checked_git(run.repo, *HEAD)
    assert new_head != run.base and checked_git(run.remote, *REMOTE_HEAD) == new_head
    assert run.events == ["check", f"carried:{new_head}"]
    assert run.check.calls == [
        (
            "saved-fix-check",
            [
                BRANCH,
                "a",
                "m",
                "--iteration=1",
                "--findings-file=/tmp/review_result.json",
                "--result-file=/tmp/review_result.json",
            ],
        )
    ]
    assert run.check.payload["findings"] == [] and run.check.payload["head_sha"] == run.base
    assert run.check.status_at_check == " M alpha.py\n"
    assert run.state.resolved_target is not None and run.state.resolved_target.head_sha == new_head
    assert run.state.carried_head_changed is True and run.state.resolver_error is None
    assert run.gate._resolver_passed_heads == {new_head}
    assert RECORD_KEY not in run.context.review_state and handover_waits(str(run.repo)) is False
    assert patch.is_file() and checked_git(run.repo, *STATUS) == "" and run.leftovers() == []
    assert any("passed the checks and is pushed" in line for line in run.fix_logs())
    assert any("source resolver_pre_push, test_mode=full, test_seconds=1.500" in line for line in run.context.logs)


def test_a_passing_fix_does_not_wait_for_the_next_ledger_push(run: _Resume) -> None:
    run.context.execution_branch = BRANCH
    _set_review_push_batching(run.context, True)
    ledger_head = run.commit_locally(LEDGER_ROWS, LEDGER_ROW)
    run.save_fix(ALPHA_FIX)

    _try_saved_fix_then_carried_pass(run.rt, run.state)

    new_head = checked_git(run.repo, *HEAD)
    assert new_head not in (run.base, ledger_head) and checked_git(run.remote, *REMOTE_HEAD) == new_head
    assert run.events == ["check", f"carried:{new_head}"]
    assert _can_batch_branch_push(run.context, BRANCH) is True


@pytest.mark.parametrize(
    ("verdict", "reason", "failed_tests"),
    [
        ("tests", "Pre-push tests failed (resolver exit code 1)", (FAILED_TEST,)),
        ("lint", "Lint failed: E501 line too long (resolver exit code 1)", ()),
        ("touch-set", "touch_set_violation: alpha.py is outside the touch set (resolver exit code 1)", ()),
        ("could-not-run", NO_RESULT_REASON, ()),
        ("dispatch-error", "Saved fix check dispatch failed: container engine is gone", ()),
    ],
)
def test_a_saved_fix_that_does_not_pass_is_handed_over_and_not_pushed(
    run: _Resume, verdict: str, reason: str, failed_tests: tuple[str, ...]
) -> None:
    patch = run.save_fix(ALPHA_FIX)
    run.check.verdict = verdict

    _try_saved_fix_then_carried_pass(run.rt, run.state)

    assert checked_git(run.repo, *HEAD) == run.base and checked_git(run.remote, *REMOTE_HEAD) == run.base
    assert run.events == ["check", f"carried:{run.base}"]
    assert checked_git(run.repo, *STATUS) == "" and (run.repo / "alpha.py").read_text(encoding="utf-8") == "VAL = 1\n"
    handover = read_handover(str(run.repo))
    assert handover is not None
    assert (handover.head_branch, handover.failed_tests, handover.reason) == (BRANCH, failed_tests, reason)
    assert "+VAL = 2" in (run.repo / PATCH_RELATIVE_PATH).read_text(encoding="utf-8")
    assert RECORD_KEY not in run.context.review_state and patch.is_file()
    assert run.state.resolver_error is None and run.state.carried_head_changed is False
    assert run.leftovers() == []
    assert any("did not pass the checks and is not pushed" in line and reason in line for line in run.fix_logs())


@pytest.mark.parametrize("ledger_commit", ["commit_locally", "advance_head"])
def test_a_ledger_commit_that_moved_the_head_does_not_stop_the_saved_fix(run: _Resume, ledger_commit: str) -> None:
    run.save_fix(ALPHA_FIX)
    ledger_head = getattr(run, ledger_commit)(LEDGER_ROWS, LEDGER_ROW)

    _try_saved_fix_then_carried_pass(run.rt, run.state)

    new_head = checked_git(run.repo, *HEAD)
    assert checked_git(run.remote, *REMOTE_HEAD) == new_head != ledger_head
    assert run.events == ["check", f"carried:{new_head}"]
    assert checked_git(run.repo, "rev-parse", "HEAD~1") == ledger_head
    assert checked_git(run.repo, "show", "--name-only", "--format=", "HEAD") == "alpha.py"
    assert RECORD_KEY not in run.context.review_state


@pytest.mark.parametrize("verdict", ["tests", "could-not-run"])
def test_a_failed_check_above_unpushed_ledger_commits_is_handed_over_and_does_not_halt(
    run: _Resume, verdict: str
) -> None:
    run.save_fix(ALPHA_FIX)
    local_head = run.commit_locally(LEDGER_ROWS, LEDGER_ROW)
    run.check.verdict = verdict

    _try_saved_fix_then_carried_pass(run.rt, run.state)

    assert checked_git(run.repo, *HEAD) == local_head and checked_git(run.remote, *REMOTE_HEAD) == run.base
    assert run.events == ["check", f"carried:{run.base}"]
    assert checked_git(run.repo, *STATUS) == "" and handover_waits(str(run.repo)) is True
    assert run.state.resolver_error is None and run.state.carried_failed is False
    assert RECORD_KEY not in run.context.review_state


@pytest.mark.parametrize("unpushed_ledger_commit", [False, True])
def test_a_refused_commit_of_the_saved_fix_is_rolled_back_and_handed_over(
    run: _Resume, monkeypatch: pytest.MonkeyPatch, unpushed_ledger_commit: bool
) -> None:
    patch = run.save_fix(ALPHA_FIX)
    head_before = run.commit_locally(LEDGER_ROWS, LEDGER_ROW) if unpushed_ledger_commit else run.base
    refusal = "touch_set_violation: alpha.py is outside the plan touch set"
    monkeypatch.setattr(resolver, "_resolver_touch_set_refusal", lambda *_: refusal)
    monkeypatch.setattr(refused_head_rollback, "_resolver_touch_set_refusal", lambda *_: refusal)

    _try_saved_fix_then_carried_pass(run.rt, run.state)

    assert checked_git(run.repo, *HEAD) == head_before and checked_git(run.remote, *REMOTE_HEAD) == run.base
    assert run.events == ["check", f"carried:{run.base}"]
    handover = read_handover(str(run.repo))
    assert handover is not None
    assert handover.reason.startswith(f"Resolver push failed: {refusal}; refused resolver commit(s)")
    assert "rolled back" in handover.reason
    assert "+VAL = 2" in (run.repo / PATCH_RELATIVE_PATH).read_text(encoding="utf-8")
    assert checked_git(run.repo, *STATUS) == "" and RECORD_KEY not in run.context.review_state and patch.is_file()
    assert run.state.resolver_error is None and run.gate._resolver_passed_heads == set()


def _fail_the_push(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(_repo: str, _source: str, branch: str) -> None:
        raise HostRemoteError("push", branch, "origin", "remote hung up")

    monkeypatch.setattr(resolver, "push_commit", refuse)


def test_a_failed_push_of_the_saved_fix_commit_halts_the_review(run: _Resume, monkeypatch: pytest.MonkeyPatch) -> None:
    patch = run.save_fix(ALPHA_FIX)
    _fail_the_push(monkeypatch)

    _try_saved_fix_then_carried_pass(run.rt, run.state)

    assert checked_git(run.repo, *HEAD) != run.base and checked_git(run.remote, *REMOTE_HEAD) == run.base
    assert run.events == ["check"]
    assert run.state.resolver_error is not None and "Resolver push failed" in run.state.resolver_error
    assert "remote hung up" in run.state.resolver_error
    assert run.state.carried_failed is True and run.state.halted_before_loop is True
    assert run.state.resolved_target is not None and run.state.resolved_target.head_sha == run.base
    assert RECORD_KEY not in run.context.review_state and handover_waits(str(run.repo)) is False
    assert patch.is_file() and checked_git(run.repo, *STATUS) == "" and run.leftovers() == []
    assert any("is committed but not pushed" in line for line in run.fix_logs())


def _assert_refused_untouched(run: _Resume, patch: Path, reason: str) -> None:
    head = checked_git(run.repo, *HEAD)
    assert run.check.calls == [] and run.events == [f"carried:{head}"]
    assert RECORD_KEY not in run.context.review_state and handover_waits(str(run.repo)) is False
    assert checked_git(run.remote, *REMOTE_HEAD) == head and run.leftovers() == []
    [line] = run.fix_logs()
    assert f" at {patch} is not used: " in line and reason in line
    assert "The patch file is kept; the worktree is as it was." in line


def test_a_saved_fix_that_conflicts_with_the_head_is_refused(run: _Resume) -> None:
    patch = run.save_fix(ALPHA_FIX)
    run.advance_head("alpha.py", "VAL = 3\n")

    _try_saved_fix_then_carried_pass(run.rt, run.state)

    _assert_refused_untouched(run, patch, "the patch does not apply to the current head")
    assert patch.is_file() and checked_git(run.repo, *STATUS) == ""
    assert (run.repo / "alpha.py").read_text(encoding="utf-8") == "VAL = 3\n"


def test_a_newer_backup_copy_in_the_same_folder_is_not_applied(run: _Resume) -> None:
    patch = run.save_fix(ALPHA_FIX)
    (run.repo / "beta.py").write_text("VAL = 9\n", encoding="utf-8")
    _back_up_uncommitted_worktree_edits(run.context, FlowStage.REVIEW)
    checked_git(run.repo, "checkout", "--", "beta.py")
    copies = sorted(path.name for path in patch.parent.glob("*.patch"))
    recorded = run.context.review_state[RECORD_KEY]

    _try_saved_fix_then_carried_pass(run.rt, run.state)

    assert len(copies) == 2 and patch.name in copies and recorded == str(patch)
    assert run.check.status_at_check == " M alpha.py\n"
    assert (run.repo / "beta.py").read_text(encoding="utf-8") == "VAL = 1\n"
    assert sorted(path.name for path in patch.parent.glob("*.patch")) == copies


def test_a_path_with_an_uncommitted_change_is_left_untouched(run: _Resume) -> None:
    patch = run.save_fix(ALPHA_FIX)
    (run.repo / "alpha.py").write_text("VAL = 7\n", encoding="utf-8")

    _try_saved_fix_then_carried_pass(run.rt, run.state)

    _assert_refused_untouched(run, patch, "the worktree holds an uncommitted change to alpha.py")
    assert patch.is_file() and checked_git(run.repo, *STATUS, strip=False) == " M alpha.py\n"
    assert (run.repo / "alpha.py").read_text(encoding="utf-8") == "VAL = 7\n"


def test_a_missing_patch_file_is_refused(run: _Resume) -> None:
    patch = run.save_fix(ALPHA_FIX)
    patch.unlink()

    _try_saved_fix_then_carried_pass(run.rt, run.state)

    _assert_refused_untouched(run, patch, "the patch file is missing")
    assert checked_git(run.repo, *STATUS) == ""


def test_a_patch_of_only_knowledge_base_files_is_refused(run: _Resume) -> None:
    patch = run.save_fix({"holon-knowledge/kb/note.json": "{}\n", "holon-knowledge/wisdom/deep/er/w.json": "{}\n"})

    _try_saved_fix_then_carried_pass(run.rt, run.state)

    _assert_refused_untouched(run, patch, "it changes no path outside holon-knowledge/")
    assert patch.is_file() and checked_git(run.repo, *STATUS) == ""


def _knowledge_base_edits(count: int) -> dict[str, str | bytes | None]:
    folders = ("", "kb/", "kb/failure_modes/", "kb/failure_modes/deep/er/", "wisdom/a/b/c/d/")
    edits: dict[str, str | bytes | None] = {"holon-knowledge/kb/known.json": '{"known": 2}\n'}
    for number in range(count - 1):
        edits[f"holon-knowledge/{folders[number % len(folders)]}entry-{number}.json"] = f'{{"n": {number}}}\n'
    return edits


SOURCES = [f"src/pkg/module_{number}.py" for number in range(5)]
SOURCE_FILES = {
    **FIX_FILES,
    "holon-knowledge/kb/known.json": '{"known": 1}\n',
    **dict.fromkeys(SOURCES, "VAL = 1\n"),
}


@pytest.mark.parametrize("run", [SOURCE_FILES], indirect=True)
def test_five_source_files_apply_without_the_323_knowledge_base_files(run: _Resume) -> None:
    knowledge = _knowledge_base_edits(323)
    patch = run.save_fix({**dict.fromkeys(SOURCES, "VAL = 2\n"), **knowledge})
    saved = patch.read_text(encoding="utf-8")

    _try_saved_fix_then_carried_pass(run.rt, run.state)

    assert len(knowledge) == 323 and saved.count("diff --git a/holon-knowledge/") == 323
    assert run.check.status_at_check.splitlines() == [f" M {source}" for source in SOURCES]
    assert checked_git(run.repo, "show", "--name-only", "--format=", "HEAD").splitlines() == SOURCES
    assert checked_git(run.remote, *REMOTE_HEAD) == checked_git(run.repo, *HEAD) != run.base
    assert checked_git(run.repo, *STATUS) == ""
    assert (run.repo / "holon-knowledge/kb/known.json").read_text(encoding="utf-8") == '{"known": 1}\n'
    assert not (run.repo / "holon-knowledge/wisdom").exists()
    assert any("applied to 5 file(s)" in line for line in run.fix_logs())
    assert patch.read_text(encoding="utf-8") == saved


MIXED_FILES = {**FIX_FILES, "gone.py": "OLD = 1\n", "blob.bin": "seed\n"}
MIXED_FIX: dict[str, str | bytes | None] = {
    "alpha.py": "VAL = 2\n",
    "gone.py": None,
    "pkg/sub/new.py": "NEW = 1\n",
    "blob.bin": b"\x00\x01binary\x00\xff",
}


@pytest.mark.parametrize("run", [MIXED_FILES], indirect=True)
def test_a_passing_fix_with_a_deleted_an_added_and_a_binary_file_is_committed(run: _Resume) -> None:
    run.save_fix(MIXED_FIX)

    _try_saved_fix_then_carried_pass(run.rt, run.state)

    changed = checked_git(run.repo, "show", "--name-status", "--format=", "HEAD").splitlines()
    assert sorted(changed) == ["A\tpkg/sub/new.py", "D\tgone.py", "M\talpha.py", "M\tblob.bin"]
    assert (run.repo / "blob.bin").read_bytes() == b"\x00\x01binary\x00\xff"
    assert checked_git(run.remote, *REMOTE_HEAD) == checked_git(run.repo, *HEAD)
    assert checked_git(run.repo, *STATUS) == ""


@pytest.mark.parametrize("run", [MIXED_FILES], indirect=True)
def test_the_filtered_patch_is_built_without_touching_the_real_index(run: _Resume) -> None:
    run.save_fix({**MIXED_FIX, "holon-knowledge/kb/note.json": "{}\n"})
    index_before = checked_git(run.repo, "ls-files", "--stage")
    run.check.verdict = "tests"

    _try_saved_fix_then_carried_pass(run.rt, run.state)

    assert run.check.index_at_check == index_before and "pkg/sub/new.py" not in index_before
    assert sorted(run.check.status_at_check.splitlines()) == [
        " D gone.py",
        " M alpha.py",
        " M blob.bin",
        "?? pkg/sub/new.py",
    ]
    assert checked_git(run.repo, "ls-files", "--stage") == index_before and checked_git(run.repo, *STATUS) == ""
    assert (run.repo / "gone.py").is_file() and not (run.repo / "pkg").exists()
    assert (run.repo / "blob.bin").read_text(encoding="utf-8") == "seed\n"
    handed = run.repo / PATCH_RELATIVE_PATH
    listed = checked_git(run.repo, "apply", "--numstat", str(handed)).splitlines()
    assert sorted(line.split("\t")[2] for line in listed) == ["alpha.py", "blob.bin", "gone.py", "pkg/sub/new.py"]
    checked_git(run.repo, "apply", "--check", str(handed))


def test_a_check_that_is_stopped_restores_the_worktree_and_keeps_the_record(run: _Resume) -> None:
    patch = run.save_fix(ALPHA_FIX)
    run.check.verdict = "stopped"

    with pytest.raises(KeyboardInterrupt):
        _try_saved_fix_then_carried_pass(run.rt, run.state)

    assert checked_git(run.repo, *STATUS) == "" and checked_git(run.repo, *HEAD) == run.base
    assert run.events == ["check"]
    assert run.context.review_state[RECORD_KEY] == str(patch) and run.leftovers() == []


def test_a_check_that_is_stopped_after_its_commit_keeps_the_committed_files_and_uses_up_the_record(
    run: _Resume,
) -> None:
    patch = run.save_fix({**ALPHA_FIX, "pkg/new.py": "NEW = 1\n"})
    run.check.verdict = "stopped-after-commit"

    with pytest.raises(KeyboardInterrupt):
        _try_saved_fix_then_carried_pass(run.rt, run.state)
    committed = checked_git(run.repo, *HEAD)
    _try_saved_fix_then_carried_pass(run.rt, run.state)

    assert run.events == ["check", f"carried:{run.base}"]
    assert checked_git(run.repo, *HEAD) == committed != run.base
    assert checked_git(run.remote, *REMOTE_HEAD) == run.base
    assert checked_git(run.repo, *STATUS) == ""
    assert (run.repo / "pkg/new.py").read_text(encoding="utf-8") == "NEW = 1\n"
    assert RECORD_KEY not in run.context.review_state and handover_waits(str(run.repo)) is False
    assert patch.is_file() and run.leftovers() == []
    assert any(f"is committed as {committed[:12]} but not pushed" in line for line in run.fix_logs())


def test_a_check_that_is_stopped_with_an_unreadable_head_claims_no_commit_and_keeps_the_record(
    run: _Resume, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch = run.save_fix(ALPHA_FIX)
    run.check.verdict = "stopped"
    heads = iter([run.base, ""])
    monkeypatch.setattr(saved_fix_resume, "_verified_rev", lambda _repo, _ref: next(heads))

    with pytest.raises(KeyboardInterrupt):
        _try_saved_fix_then_carried_pass(run.rt, run.state)

    assert run.events == ["check"] and list(heads) == []
    assert checked_git(run.repo, *STATUS, strip=False) == " M alpha.py\n"
    assert run.context.review_state[RECORD_KEY] == str(patch)
    assert patch.is_file() and run.leftovers() == []
    assert any("the head of the worktree cannot be read" in line for line in run.fix_logs())
    assert not any("is committed as" in line for line in run.fix_logs())


def _assert_fix_waits(run: _Resume, patch: Path) -> None:
    assert run.check.calls == [] and run.events == [f"carried:{run.base}"]
    assert run.context.review_state[RECORD_KEY] == str(patch)
    assert checked_git(run.repo, *STATUS) == "" and run.fix_logs() == [] and run.leftovers() == []


def test_a_review_loop_inside_the_container_ignores_the_record(run: _Resume, monkeypatch: pytest.MonkeyPatch) -> None:
    patch = run.save_fix(ALPHA_FIX)
    monkeypatch.setenv("HOLON_TARGET_WORKTREE", SANDBOX_WORKSPACE_MOUNT)

    _try_saved_fix_then_carried_pass(run.rt, run.state)

    _assert_fix_waits(run, patch)


@pytest.mark.parametrize("switch", ["effective_dry_run", "resolver_disabled", "infra_error"])
def test_a_run_that_cannot_check_the_fix_keeps_the_record(run: _Resume, switch: str) -> None:
    patch = run.save_fix(ALPHA_FIX)
    run.rt.effective_dry_run = switch == "effective_dry_run"
    run.rt.resolver_enabled = switch != "resolver_disabled"
    run.state.infra_error = "could not resolve the review target" if switch == "infra_error" else None

    _try_saved_fix_then_carried_pass(run.rt, run.state)

    _assert_fix_waits(run, patch)


def test_a_handover_of_another_branch_reaches_no_resolver_and_does_not_stop_streaming(run: _Resume) -> None:
    _hand_over(run.repo, "I-2-finished/P-1/E-1/_")
    rt, state, seen = _streaming_round(run.repo, run.base)

    _try_saved_fix_then_carried_pass(run.rt, run.state)

    assert run.events == [f"carried:{run.base}"] and handover_waits(str(run.repo)) is False
    assert not (run.repo / PATCH_RELATIVE_PATH).exists()
    assert previous_failure_section(str(run.repo), run.base) == ""
    assert _run_streaming_pass(rt, state, []) is True
    assert any(CARRIED_ROW.summary in summary for summary in seen) and _skip_lines(rt) == []
    assert run.context.logs[-1].endswith(f"Removed a saved fix handover that is not of branch '{BRANCH}'.")


@pytest.mark.parametrize(("branch", "dry_run"), [(BRANCH, False), ("I-2-finished/P-1/E-1/_", True)])
def test_a_handover_of_this_branch_and_any_handover_in_a_dry_run_stay(run: _Resume, branch: str, dry_run: bool) -> None:
    _hand_over(run.repo, branch)
    run.rt.effective_dry_run = dry_run

    _try_saved_fix_then_carried_pass(run.rt, run.state)

    handover = read_handover(str(run.repo))
    assert handover is not None and handover.head_branch == branch
    assert run.context.logs == []


@pytest.mark.parametrize(("verdict", "scope_after"), [("pass", []), ("tests", ["src/merged.py"])])
def test_only_a_pushed_saved_fix_ends_a_scoped_re_review(run: _Resume, verdict: str, scope_after: list[str]) -> None:
    run.save_fix(ALPHA_FIX)
    run.context.review_scope_paths = ["src/merged.py"]
    run.check.verdict = verdict

    _try_saved_fix_then_carried_pass(run.rt, run.state)

    assert run.context.review_scope_paths == scope_after


@pytest.mark.parametrize("outcome", ["pass", "tests", "push-fails"])
def test_the_saved_fix_is_tried_once(run: _Resume, monkeypatch: pytest.MonkeyPatch, outcome: str) -> None:
    patch = run.save_fix(ALPHA_FIX)
    if outcome == "push-fails":
        _fail_the_push(monkeypatch)
    else:
        run.check.verdict = outcome
    _try_saved_fix_then_carried_pass(run.rt, run.state)
    heads_after_first = checked_git(run.repo, *HEAD), checked_git(run.remote, *REMOTE_HEAD)
    run.state.resolver_error = None

    _try_saved_fix_then_carried_pass(run.rt, run.state)

    assert len(run.check.calls) == 1 and run.events[-1].startswith("carried:")
    assert (checked_git(run.repo, *HEAD), checked_git(run.remote, *REMOTE_HEAD)) == heads_after_first
    assert RECORD_KEY not in run.context.review_state and patch.is_file() and checked_git(run.repo, *STATUS) == ""


@pytest.mark.parametrize("targeted", [True, False])
def test_the_check_runs_targeted_tests_only_when_the_review_switch_is_on(run: _Resume, targeted: bool) -> None:
    run.save_fix(ALPHA_FIX)
    run.context.targeted_review_tests = targeted

    _try_saved_fix_then_carried_pass(run.rt, run.state)

    [(role, check_args)] = run.check.calls
    assert role == "saved-fix-check"
    assert ("--targeted-review-tests" in check_args) is targeted
    assert check_args[-1] == ("--targeted-review-tests" if targeted else "--result-file=/tmp/review_result.json")


def test_without_a_record_the_review_starts_with_the_carried_pass_as_before(
    run: _Resume, monkeypatch: pytest.MonkeyPatch
) -> None:
    def carried_pass(_rt: Any, state: _ReviewLoopState) -> None:
        run.events.append("carried")
        state.carried_head_changed = True

    monkeypatch.setattr(saved_fix_resume, "_run_carried_pre_pass", carried_pass)

    _try_saved_fix_then_carried_pass(run.rt, run.state)

    assert run.events == ["carried"] and run.check.calls == []
    assert run.state.carried_head_changed is True and run.state.resolver_error is None
    assert run.context.logs == [] and checked_git(run.repo, *STATUS) == ""
    assert checked_git(run.remote, *REMOTE_HEAD) == run.base
