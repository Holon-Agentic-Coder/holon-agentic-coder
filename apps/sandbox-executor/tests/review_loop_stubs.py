"""Review-loop stubs shared by the review-loop tests: a ledger-backed context and patched GitHub/CI seams.

A plain helper module (not a test module), so importing it never makes pytest collect or re-register test code.
"""

from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.flow.github.adapter_runner import GhResult
from sandbox_executor.ledger import read_merged_rows

from tests.flow.github.fake_github import FakeGitHub, checks_for, ci_checks_payload, merge_view, view_for

EXEC_TARGET = "I-100-intent/P-200-plan/E-300-exec/_"
_CLEAN_MERGE = {"is_dirty": False, "merge_state_status": "CLEAN", "mergeable": "MERGEABLE"}
_GREEN_CI = {"all_passed": True, "passed": 1, "failed": 0, "pending": 0, "total": 1, "source": "github_cli"}


def _ensemble_ctx(tmp_path: Path, **kwargs):
    from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus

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


def _ledger(tmp_path: Path) -> list[dict]:
    return read_merged_rows(str(tmp_path / "holon-knowledge" / "ledger" / "executions.jsonl"))


def _rows(tmp_path: Path, prefix: str) -> list[dict]:
    return [r for r in _ledger(tmp_path) if str(r.get("action_id", "")).startswith(prefix + "-")]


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
    """Inject a ``FakeGitHub`` as the loop's adapter and patch the empty-diff guard and the reviewed commit.

    ``merge`` and ``ci`` are the mergeability and CI states the fake reports (through ``view_for`` and ``checks_for``);
    ``github`` is the fake, whose ``calls`` show what the loop asked GitHub. ``shutil.which`` stays patched to None so
    the ``gh`` callers outside the adapter (reviewed-target and timing lookups) never reach a real ``gh``.
    """

    def __init__(self, merge=None, ci=None):
        self.merge = dict(merge or _CLEAN_MERGE)
        self.ci = dict(ci or _GREEN_CI)
        self._stack: ExitStack | None = None
        self.github = FakeGitHub(standing_view=view_for(self.merge), checks=checks_for(self.ci), head_sha="stage3-head")

    def posts(self) -> list[tuple]:
        """The ``post_review`` calls the loop made, as ``(target, flag, body)``."""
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
    from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus

    (tmp_path / "holon-knowledge" / "ledger").mkdir(parents=True, exist_ok=True)
    ctx = FlowContext(repo_dir=str(tmp_path), execution_branch=target, token_reduce=False, dry_run=dry_run)
    ctx.stage_results["execute"] = StageResult(
        stage=FlowStage.EXECUTE,
        status=StageStatus.SUCCESS,
        payload={"head_sha": "stage3-head", "test_pass_rate": 1.0, "exit_code": 0},
    )
    return ctx


def _green_loop_patches(verdict=None, post=None, which=None, ci=None):
    """Patch the empty-diff guard and inject a clean, green ``FakeGitHub``; return ``(stack, verify, github)``.

    ``which=None`` (the default) is a fake without ``gh``: no PR is opened, CI falls back to local tests and
    mergeability to local git. ``post`` lists scripted ``post_review`` outcomes; ``ci`` is a CI status dict.
    """
    from sandbox_executor.review_target import DiffVerdict

    stack = ExitStack()
    try:
        mp = stack.enter_context(pytest.MonkeyPatch.context())
        verify = _CallSpy((verdict or DiffVerdict.VERIFIED, "guard detail"))
        github = FakeGitHub(
            available=bool(which),
            standing_view=merge_view(),
            checks=checks_for(ci or {"all_passed": True, "source": "local_tests"}),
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


def _green_github(**kwargs) -> FakeGitHub:
    """A ``FakeGitHub`` with a clean PR and one passing GitHub check."""
    return FakeGitHub(**{"standing_view": merge_view(), "checks": ci_checks_payload(passed=1), **kwargs})


def _pr_opens(github: FakeGitHub) -> list[tuple]:
    """The ``open_or_update`` calls the loop made, as ``(branch, base, title, body)``."""
    return [args for name, args in github.calls if name == "open_or_update"]


def _posts(github: FakeGitHub) -> list[tuple]:
    """The ``post_review`` calls the loop made, as ``(target, flag, body)``."""
    return [args for name, args in github.calls if name == "post_review"]


def _green_patches(verdict=None, which=None, ci=None, failure: GhResult | None = None):
    """``_green_loop_patches`` with a fake that has ``gh`` (``shutil.which`` still fences the other gh callers).

    ``failure`` makes the review and the last-resort discussion comment both fail with that result.
    """
    stack, verify, github = _green_loop_patches(verdict=verdict, which=which, ci=ci)
    github.available = True
    if failure is not None:
        github.review_results, github.comment_result = [failure], failure
    return stack, verify, github
