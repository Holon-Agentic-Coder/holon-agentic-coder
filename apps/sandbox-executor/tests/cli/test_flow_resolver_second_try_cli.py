from __future__ import annotations

import argparse
import contextlib
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint import resolver_test_failure, review_loop, review_loop_resolver
from sandbox_executor.turns import TurnResult

from tests.cli.test_flow_background_fail_closed_cli import ReviewResumeRun, flow
from tests.flow.helpers import _git

__all__ = ["flow"]

FAILING = "tests/test_app.py::test_value"


class _StubRunner:
    def build_command(self, prompt: str, model: str) -> list[str]:
        return ["fake-runner", "--model", model, prompt]


class ContainerSecondTryResolver:
    def __init__(
        self,
        run: ReviewResumeRun,
        monkeypatch: pytest.MonkeyPatch,
        steps: list[tuple[str | None, TurnResult]],
    ) -> None:
        self.host = run.host
        self.steps = list(steps)
        self.turns = 0
        self.seen_findings: list[list[str]] = []
        self.real_run = review_loop.run_cmd
        monkeypatch.setattr(review_loop, "run_cmd", self._run)
        monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a: _StubRunner())
        monkeypatch.setattr(review_loop_resolver, "run_turn", self._run_turn)
        monkeypatch.setattr(resolver_test_failure, "resolver_failure_loop", self._no_diagnosis)
        monkeypatch.setattr(run.agents, "_resolve", self._resolve)

    def _no_diagnosis(self, *_args: Any) -> Any:
        raise RuntimeError("no diagnosis in this test")

    def _run(self, args: list[str], *positional: Any, **options: Any) -> subprocess.CompletedProcess[str]:
        if args[0] != "uv":
            return self.real_run(args, *positional, **options)
        broken = args[-1] != "lint" and "breaks" in (self.host / "src" / "app.py").read_text(encoding="utf-8")
        printed = f"FAILED {FAILING} - TypeError: stub\n1 failed in 0.1s" if broken else "1 passed in 0.1s"
        return subprocess.CompletedProcess(args, int(broken), printed, "")

    def _run_turn(self, cmd: list[str], cwd: str | None = None, **kwargs: Any) -> TurnResult:
        content, result = self.steps[min(self.turns, len(self.steps) - 1)]
        self.turns += 1
        if content is not None:
            (self.host / "src" / "app.py").write_text(content, encoding="utf-8")
        if result.returncode == 0 and result.breach is None:
            dpath = self.host / ".holon" / "review" / "iter-1" / "dispositions.json"
            dpath.parent.mkdir(parents=True, exist_ok=True)
            dpath.write_text(
                json.dumps([{"id": finding["id"], "disposition": "applied"} for finding in self.findings]),
                encoding="utf-8",
            )
        return result

    def _resolve(self, result_file: Path) -> int:
        self.findings = json.loads(result_file.read_text(encoding="utf-8"))["findings"]
        self.seen_findings.append([finding["id"] for finding in self.findings])
        branch = _git(self.host, "rev-parse", "--abbrev-ref", "HEAD")
        args = argparse.Namespace(
            findings_file=None, result_file=str(result_file), iteration=1, dry_run=False, target=branch, json=False
        )
        with contextlib.suppress(SystemExit):
            review_loop._run_resolver_mode(args, str(self.host), branch, "fake-agent", "fake-model")
        return int(json.loads(result_file.read_text(encoding="utf-8"))["exit_code"])


def _pushed_app(run: ReviewResumeRun) -> str:
    branch = _git(run.host, "rev-parse", "--abbrev-ref", "HEAD")
    return _git(run.repo.origin, "show", f"refs/heads/{branch}:src/app.py")


def test_flow_recovers_after_cut_first_try_and_approves(flow, monkeypatch, capsys) -> None:
    flow.agents.objecting_reviews = 1
    resolver = ContainerSecondTryResolver(
        flow,
        monkeypatch,
        [
            ("partial\n", TurnResult(returncode=-15, stderr="killed by sigterm")),
            ("fixed\n", TurnResult(returncode=0, stdout="ok")),
        ],
    )
    flow.arrange()

    seen = flow.run(switch=False)
    printed = capsys.readouterr()

    assert resolver.turns == 2
    assert _pushed_app(flow) == "fixed"
    assert (seen.exit_code, seen.review_status) == (0, "approved")
    assert "SIGTERM" in (printed.out + printed.err)


def test_flow_halts_without_push_when_second_try_leaves_red_test(flow, monkeypatch) -> None:
    flow.agents.objecting_reviews = 1
    resolver = ContainerSecondTryResolver(
        flow,
        monkeypatch,
        [
            ("partial\n", TurnResult(returncode=-15, stderr="killed by sigterm")),
            ("breaks\n", TurnResult(returncode=0, stdout="ok")),
        ],
    )
    flow.arrange()

    seen = flow.run(switch=False)

    assert resolver.turns >= 2
    assert _pushed_app(flow) == "print('executed')"
    assert (seen.exit_code, seen.review_status) == (1, "failed")


def test_flow_halts_with_both_causes_and_resumes_from_saved_edits(flow, monkeypatch, capsys) -> None:
    flow.agents.objecting_reviews = 2
    resolver = ContainerSecondTryResolver(
        flow,
        monkeypatch,
        [
            ("partial_edit\n", TurnResult(returncode=-15, stderr="first try sigterm")),
            (None, TurnResult(returncode=137, stderr="second try sigkill")),
            ("resumed_fix\n", TurnResult(returncode=0, stdout="ok")),
        ],
    )
    flow.arrange()

    halted = flow.run(switch=False)
    halted_log = capsys.readouterr()
    combined_log = halted_log.out + halted_log.err

    assert resolver.turns == 2
    assert (halted.exit_code, halted.review_status) == (1, "failed")
    assert _pushed_app(flow) == "print('executed')"
    assert "SIGTERM" in combined_log
    assert "SIGKILL" in combined_log
    assert "holon-resolver-partial" in combined_log
    first_findings = resolver.seen_findings[0]
    assert first_findings

    resumed = flow.run(switch=False)

    assert (resumed.exit_code, resumed.review_status) == (0, "approved")
    assert _pushed_app(flow) == "resumed_fix"
    assert resolver.seen_findings[-1] == first_findings
