import json
import subprocess
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.github.adapter_runner import GhResult
from sandbox_executor.flow.github.ci_unit_step import _UNIT_JOB_NAME, _UNIT_STEP_NAME
from sandbox_executor.ledger import read_merged_rows

from tests.flow.github.fake_github import FakeGitHub, checks_for, merge_view, view_for
from tests.flow.github.fake_github import ci_checks_payload as ci_checks_payload

EXEC_TARGET = "I-100-intent/P-200-plan/E-300-exec/_"
EXEC_REF = f"refs/heads/{EXEC_TARGET}"

execution_context = partial(FlowContext, execution_branch=EXEC_TARGET)

_CLEAN_MERGE = {"is_dirty": False, "merge_state_status": "CLEAN", "mergeable": "MERGEABLE"}
_GREEN_CI = {"all_passed": True, "passed": 1, "failed": 0, "pending": 0, "total": 1, "source": "github_cli"}
_UNIT_JOB_VIEW = json.dumps(
    {"jobs": [{"name": _UNIT_JOB_NAME, "steps": [{"name": _UNIT_STEP_NAME, "conclusion": "success"}]}]}
)


def _checks_for_stub(ci: dict[str, Any]) -> list[dict[str, Any]] | None:
    if (
        ci.get("source") == "github_cli"
        and not ci.get("checks")
        and ci.get("all_passed")
        and not ci.get("failed")
        and not ci.get("pending")
    ):
        passed = int(ci.get("passed") or 1)
        return ci_checks_payload(passed=passed, names=[_UNIT_JOB_NAME])
    return checks_for(ci)


class _StubGitHub(FakeGitHub):
    def gh(self, args: list[str], cwd: str | None = None, *, timeout: float = 120) -> subprocess.CompletedProcess[str]:
        if len(args) == 5 and args[:2] == ["run", "view"] and args[3:] == ["--json", "jobs"]:
            self.calls.append(("gh", (list(args), cwd)))
            return subprocess.CompletedProcess(list(args), 0, stdout=_UNIT_JOB_VIEW, stderr="")
        return super().gh(args, cwd, timeout=timeout)


def _ensemble_ctx(tmp_path: Path, **kwargs):
    from sandbox_executor.flow import FlowStage, StageResult, StageStatus

    (tmp_path / "holon-knowledge" / "ledger").mkdir(parents=True, exist_ok=True)
    ctx = FlowContext(
        repo_dir=str(tmp_path),
        execution_branch=EXEC_TARGET,
        agent="fake-agent",
        model="fake-model",
        token_reduce=False,
        **kwargs,
    )
    ctx.stage_results["execute"] = StageResult(
        stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, payload={"test_pass_rate": 1.0, "exit_code": 0}
    )
    return ctx


def ledger_rows(repo_dir: Path, *, entry_type: str | None = None, label: str | None = None) -> list[dict]:
    rows = read_merged_rows(str(repo_dir / "holon-knowledge" / "ledger" / "executions.jsonl"))
    return [
        row
        for row in rows
        if (entry_type is None or row.get("entry_type") == entry_type)
        and (label is None or label in row.get("labels", []))
    ]


def _rows(tmp_path: Path, prefix: str) -> list[dict]:
    return [r for r in ledger_rows(tmp_path) if str(r.get("action_id", "")).startswith(prefix + "-")]


class _CallSpy:
    def __init__(self, return_value=None):
        self._return_value = return_value
        self.calls: list[tuple[tuple, dict]] = []

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self._return_value

    @property
    def call_count(self) -> int:
        return len(self.calls)

    @property
    def called(self) -> bool:
        return bool(self.calls)

    @property
    def call_args(self) -> SimpleNamespace | None:
        if not self.calls:
            return None
        args, kwargs = self.calls[-1]
        return SimpleNamespace(args=args, kwargs=kwargs)

    def assert_called_once(self) -> None:
        assert len(self.calls) == 1, f"Expected 1 call, got {len(self.calls)}"

    def assert_not_called(self) -> None:
        assert not self.calls, f"Expected 0 calls, got {len(self.calls)}"


class _LoopStubs:
    def __init__(self, merge=None, ci=None):
        self.merge = dict(merge or _CLEAN_MERGE)
        self.ci = dict(ci or _GREEN_CI)
        self._stack: ExitStack | None = None
        self.github = _StubGitHub(
            standing_view=view_for(self.merge),
            checks=_checks_for_stub(self.ci),
            head_sha="stage3-head",
        )

    def posts(self) -> list[tuple]:
        return [args for name, args in self.github.calls if name == "post_review"]

    def __enter__(self):
        from sandbox_executor.review_target import DiffVerdict

        stack = ExitStack()
        try:
            mp = stack.enter_context(pytest.MonkeyPatch.context())
            mp.setattr("shutil.which", lambda *_a, **_kw: None)
            mp.setattr("sandbox_executor.flow.review.loop.GitHubAdapter", lambda *_a, **_kw: self.github)
            mp.setattr(
                "sandbox_executor.flow.review.loop_finalize._resolve_review_commit", lambda *_a, **_kw: "abc1234"
            )
            mp.setattr(
                "sandbox_executor.review_target.verify_review_diff",
                lambda *_a, **_kw: (DiffVerdict.VERIFIED, "1 path"),
            )
        except Exception:
            stack.close()
            raise
        self._stack = stack
        return self

    def __exit__(self, *exc):
        if self._stack is not None:
            self._stack.close()
            self._stack = None


def _loop_ctx(tmp_path: Path, target: str = "feature/x", dry_run: bool = False):
    from sandbox_executor.flow import FlowStage, StageResult, StageStatus

    (tmp_path / "holon-knowledge" / "ledger").mkdir(parents=True, exist_ok=True)
    ctx = FlowContext(repo_dir=str(tmp_path), execution_branch=target, token_reduce=False, dry_run=dry_run)
    ctx.stage_results["execute"] = StageResult(
        stage=FlowStage.EXECUTE,
        status=StageStatus.SUCCESS,
        payload={"head_sha": "stage3-head", "test_pass_rate": 1.0, "exit_code": 0},
    )
    return ctx


def _green_loop_patches(verdict=None, post=None, which=None, ci=None):
    from sandbox_executor.review_target import DiffVerdict

    stack = ExitStack()
    try:
        mp = stack.enter_context(pytest.MonkeyPatch.context())
        verify = _CallSpy((verdict or DiffVerdict.VERIFIED, "guard detail"))
        github = _StubGitHub(
            available=bool(which),
            standing_view=merge_view(),
            checks=_checks_for_stub(ci or {"all_passed": True, "source": "local_tests"}),
            review_results=list(post or []),
            head_sha="stage3-head",
        )
        mp.setattr("sandbox_executor.review_target.verify_review_diff", verify)
        mp.setattr("shutil.which", lambda *_a, **_kw: which)
        mp.setattr("sandbox_executor.flow.review.loop.GitHubAdapter", lambda *_a, **_kw: github)
        mp.setattr("sandbox_executor.flow.review.loop_finalize._resolve_review_commit", lambda *_a, **_kw: "abc123")
    except Exception:
        stack.close()
        raise
    return stack, verify, github


def _pr_opens(github: FakeGitHub) -> list[tuple]:
    return [args for name, args in github.calls if name == "open_or_update"]


def _posts(github: FakeGitHub) -> list[tuple]:
    return [args for name, args in github.calls if name == "post_review"]


def _green_patches(verdict=None, which=None, ci=None, failure: GhResult | None = None):
    stack, verify, github = _green_loop_patches(verdict=verdict, which=which, ci=ci)
    github.available = True
    if failure is not None:
        github.review_results, github.comment_result = [failure], failure
    return stack, verify, github
