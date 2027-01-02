from __future__ import annotations

import argparse
import contextlib
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint import resolver_test_failure, review_loop
from sandbox_executor.entrypoint.review_loop_test_repair import MAX_TEST_REPAIR_TURNS

from tests.cli.test_flow_background_fail_closed_cli import ReviewResumeRun, flow
from tests.flow.helpers import _git

__all__ = ["flow"]

FAILING = "tests/test_app.py::test_value"


class ContainerResolver:
    def __init__(self, run: ReviewResumeRun, monkeypatch: pytest.MonkeyPatch, contents: list[str]) -> None:
        self.host, self.contents, self.turns = run.host, contents, 0
        self.real_run = review_loop.run_cmd
        monkeypatch.setattr(review_loop, "run_cmd", self._run)
        monkeypatch.setattr(review_loop, "_run_resolver_agent", self._agent)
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

    def _agent(self, *_args: Any) -> list[dict[str, Any]]:
        (self.host / "src" / "app.py").write_text(self.contents[self.turns], encoding="utf-8")
        self.turns += 1
        return [{"id": finding["id"], "disposition": "applied"} for finding in self.findings]

    def _resolve(self, result_file: Path) -> int:
        self.findings = json.loads(result_file.read_text(encoding="utf-8"))["findings"]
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


def test_the_flow_goes_on_with_the_second_fix_pushed_after_the_first_broke_a_test(flow, monkeypatch) -> None:
    flow.agents.objecting_reviews = 1
    resolver = ContainerResolver(flow, monkeypatch, ["breaks\n", "fixed\n"])
    flow.arrange()

    seen = flow.run(switch=False)

    assert resolver.turns == 2
    assert _pushed_app(flow) == "fixed"
    assert (seen.exit_code, seen.review_status) == (0, "approved")


def test_the_flow_stops_with_the_failing_name_in_the_log_after_the_last_turn(flow, monkeypatch, capsys) -> None:
    flow.agents.objecting_reviews = 1
    resolver = ContainerResolver(flow, monkeypatch, ["breaks\n"] * (MAX_TEST_REPAIR_TURNS + 2))
    flow.arrange()

    seen = flow.run(switch=False)

    printed = capsys.readouterr()
    assert resolver.turns == MAX_TEST_REPAIR_TURNS + 1
    assert _pushed_app(flow) == "print('executed')"
    assert (seen.exit_code, seen.review_status) == (1, "failed")
    assert any("Halting" in line and FAILING in line for line in (printed.out + printed.err).splitlines())
