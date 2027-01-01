from __future__ import annotations

import argparse
import contextlib
import json
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.agent_runner import SAVED_FIX_CHECK_ROLE
from sandbox_executor.entrypoint import review_loop, review_loop_resolver, saved_fix_check
from sandbox_executor.entrypoint.test_run_entries import RESOLVER_PRE_PUSH_RUNS
from sandbox_executor.flow.conflict_resolver_role import _CONTAINER_TRANSPORT
from sandbox_executor.last_test_run import forget_test_runs
from sandbox_executor.turns import TurnResult

from tests.cli.test_flow_background_fail_closed_cli import ReviewResumeRun, flow
from tests.flow.helpers import _git
from tests.git_global_isolation import isolate_git_global_config
from tests.leak_assertions import make_gh_probe

__all__ = ["flow"]

DISPATCH = "sandbox_executor.launcher.role_dispatch.dispatch_role_agent"


@pytest.fixture(autouse=True)
def _own_git_config_and_test_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    isolate_git_global_config(monkeypatch, tmp_path / "git-global")
    RESOLVER_PRE_PUSH_RUNS.clear()
    forget_test_runs()
    yield
    RESOLVER_PRE_PUSH_RUNS.clear()
    forget_test_runs()


class _StubRunner:
    def build_command(self, prompt: str, model: str) -> list[str]:
        return ["fake-agent", model, prompt]


class _CutTurnResolver:
    def __init__(
        self,
        run: ReviewResumeRun,
        monkeypatch: pytest.MonkeyPatch,
        scripted_turns: list[tuple[str | None, TurnResult]],
    ) -> None:
        self.run = run
        self.host = run.host
        self.scripted = scripted_turns
        self.turns = 0
        self.prompts: list[str] = []
        self.real_run = review_loop.run_cmd
        monkeypatch.setattr(review_loop, "run_cmd", self._run)
        monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a: _StubRunner())
        monkeypatch.setattr(review_loop_resolver, "run_turn", self._run_turn)
        monkeypatch.setattr(run.agents, "_resolve", self._resolve)
        monkeypatch.setattr(DISPATCH, self._dispatch)

    def _dispatch(self, role: str, runner: str, model: str, role_args: list[str], **options: Any) -> int:
        if role != SAVED_FIX_CHECK_ROLE:
            return self.run.agents(role, runner, model, role_args, **options)
        check_args = [arg.replace(_CONTAINER_TRANSPORT, options["result_file"]) for arg in role_args]
        with pytest.raises(SystemExit) as ended:
            saved_fix_check.main([*check_args, "--target-worktree", options["target_worktree"]])
        return int(ended.value.code or 0)

    def _run(self, args: list[str], *positional: Any, **options: Any) -> subprocess.CompletedProcess[str]:
        if args[0] != "uv":
            return self.real_run(args, *positional, **options)
        broken = args[-1] != "lint" and "breaks" in (self.host / "src" / "app.py").read_text(encoding="utf-8")
        printed = (
            "FAILED tests/test_app.py::test_value - AssertionError\n1 failed in 0.1s" if broken else "1 passed in 0.1s"
        )
        return subprocess.CompletedProcess(args, int(broken), printed, "")

    def _run_turn(self, cmd: list[str], **_kw: Any) -> TurnResult:
        self.prompts.append(cmd[-1])
        idx = min(self.turns, len(self.scripted) - 1)
        content, result = self.scripted[idx]
        self.turns += 1
        if content is not None:
            (self.host / "src" / "app.py").write_text(content, encoding="utf-8")
        if result.returncode == 0 and result.breach is None:
            disp = self.host / ".holon" / "review" / f"iter-{self.iteration}" / "dispositions.json"
            disp.parent.mkdir(parents=True, exist_ok=True)
            disp.write_text(
                json.dumps([{"id": finding["id"], "disposition": "applied"} for finding in self.findings]),
                encoding="utf-8",
            )
        return result

    def _resolve(self, result_file: Path) -> int:
        payload = json.loads(result_file.read_text(encoding="utf-8"))
        self.findings = payload["findings"]
        self.iteration = int(payload.get("iteration", 1))
        branch = _git(self.host, "rev-parse", "--abbrev-ref", "HEAD")
        args = argparse.Namespace(
            findings_file=None,
            result_file=str(result_file),
            iteration=self.iteration,
            dry_run=False,
            target=branch,
            json=False,
        )
        with contextlib.suppress(SystemExit):
            review_loop._run_resolver_mode(args, str(self.host), branch, "fake-agent", "fake-model")
        return int(json.loads(result_file.read_text(encoding="utf-8"))["exit_code"])


def _pushed_app(run: ReviewResumeRun) -> str:
    branch = _git(run.host, "rev-parse", "--abbrev-ref", "HEAD")
    return _git(run.repo.origin, "show", f"refs/heads/{branch}:src/app.py")


def test_flow_approves_after_second_try_finishes_on_top_of_cut_edits(flow, monkeypatch, capsys) -> None:
    flow.agents.objecting_reviews = 1
    secret = make_gh_probe()
    resolver = _CutTurnResolver(
        flow,
        monkeypatch,
        [
            ("partial_edit = 1\n", TurnResult(returncode=143, stderr=f"cut mid-turn {secret}")),
            ("fixed = 2\n", TurnResult(returncode=0)),
        ],
    )
    flow.arrange()

    seen = flow.run(switch=False)
    printed = capsys.readouterr()
    combined = printed.out + printed.err

    assert resolver.turns == 2
    assert _pushed_app(flow) == "fixed = 2"
    assert (seen.exit_code, seen.review_status) == (0, "approved")
    assert "SIGTERM" in combined
    assert secret not in combined


def test_flow_halts_after_two_cut_tries_and_resume_uses_saved_edits(flow, monkeypatch, capsys) -> None:
    flow.agents.objecting_reviews = 1
    resolver = _CutTurnResolver(
        flow,
        monkeypatch,
        [
            ("partial_from_try1 = 1\n", TurnResult(returncode=-15, stderr="first end")),
            ("partial_from_try2 = 2\n", TurnResult(returncode=137, stderr="second end")),
        ],
    )
    flow.arrange()

    halted = flow.run(switch=False)
    printed = capsys.readouterr()
    combined = printed.out + printed.err

    assert resolver.turns == 2
    assert (halted.exit_code, halted.review_status) == (1, "failed")
    assert _pushed_app(flow) == "print('executed')"
    assert "SIGTERM" in combined and "SIGKILL" in combined
    assert "holon-resolver-partial" in combined

    halted_finding_ids = [finding["id"] for finding in resolver.findings]
    resolver.scripted = [(None, TurnResult(returncode=0))]
    resolver.turns = 0
    resumed = flow.run(switch=False)

    assert resumed.exit_code == 0
    assert resumed.review_status == "approved"
    assert [finding["id"] for finding in resolver.findings] == halted_finding_ids
    assert _pushed_app(flow) == "partial_from_try2 = 2"


def test_flow_halts_without_push_when_second_try_leaves_red_test(flow, monkeypatch) -> None:
    flow.agents.objecting_reviews = 1
    resolver = _CutTurnResolver(
        flow,
        monkeypatch,
        [
            ("partial = 1\n", TurnResult(returncode=-15, stderr="first cut")),
            ("breaks = 1\n", TurnResult(returncode=0)),
            ("breaks = 2\n", TurnResult(returncode=0)),
            ("breaks = 3\n", TurnResult(returncode=0)),
        ],
    )
    flow.arrange()

    seen = flow.run(switch=False)

    assert (seen.exit_code, seen.review_status) == (1, "failed")
    assert _pushed_app(flow) == "print('executed')"
    assert resolver.turns >= 2
