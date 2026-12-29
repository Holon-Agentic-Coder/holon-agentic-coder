from __future__ import annotations

import argparse
import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint import review_loop, review_loop_resolver
from sandbox_executor.entrypoint.test_run_entries import RESOLVER_PRE_PUSH_RUNS
from sandbox_executor.flow import FlowContext, in_flight, run_review_loop
from sandbox_executor.flow.review.resolver import ResolverInput, ResolverOutcome, _dispatch_review_resolver
from sandbox_executor.review_ensemble import (
    ParsedTrailer,
    ReviewCounts,
    ReviewerResult,
    ReviewerVerdict,
    ReviewFinding,
    reviewer_report_rel,
)
from sandbox_executor.review_target import ReviewTarget

from tests.flow.helpers import _git
from tests.flow.review.test_loop_out_of_touch_set import PLAN_ROW, _seed_plan_rows
from tests.review_fakes import FakeEnsemble, with_clean_peers
from tests.review_flow_repo import flow_worktree_copy, plan_rows_on_origin
from tests.review_loop_stubs import EXEC_TARGET, _ensemble_ctx, _LoopStubs
from tests.test_resolver_real_failures import _PYPROJECT, enable_real_resolver

STORE = "src/store.py"
STORE_ON_MAIN = 'def title_of(row):\n    return row["name"]\n'
STORE_ON_BRANCH = 'def title_of(row):\n    return row["title"]\n'
STORE_RESOLVED = 'def title_of(row):\n    return str(row["title"])\n'
CONTRADICTING = "tests/test_store_rows.py"
CONTRADICTING_ON_MAIN = """\
import pytest

from src.store import title_of


@pytest.fixture
def row():
    return {"name": "first"}


def test_reads_the_title(row):
    assert title_of(row) == "first"
"""
CONTRADICTING_REPAIRED = CONTRADICTING_ON_MAIN.replace('"name"', '"title"')
CONTRADICTING_WEAKENED = CONTRADICTING_ON_MAIN.replace('assert title_of(row) == "first"', "assert row")
REVIEWED = ["src/app.py", STORE]
TOUCH_SET = [{"path": path} for path in REVIEWED]
INTENT = {"scope": REVIEWED}
NEEDS_CONTRADICTING = f"requires out-of-touch-set edit: {CONTRADICTING}"

APP_RESOLVED = "x = 2\n"

AgentTurn = Callable[[Path], str | None]


def _write(work: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(content, encoding="utf-8")


def _commit(work: Path, files: dict[str, str], message: str) -> None:
    _write(work, files)
    _git(work, "add", "--", *files)
    _git(work, "commit", "-q", "-m", message)


def _push_main(work: Path, files: dict[str, str]) -> None:
    _git(work, "checkout", "-q", "main")
    _commit(work, files, "main moves on")
    _git(work, "push", "-q", "origin", "main")
    _git(work, "checkout", "-q", EXEC_TARGET)


def _merge_main_with_contradicting_test(work: Path) -> None:
    ignored = "holon-knowledge/.index/\n.holon/\n__pycache__/\n"
    _push_main(work, {".gitignore": ignored, "pyproject.toml": _PYPROJECT, STORE: STORE_ON_MAIN})
    _git(work, "merge", "-q", "--no-edit", "main")
    _commit(work, {STORE: STORE_ON_BRANCH}, "read the title")
    _push_main(work, {CONTRADICTING: CONTRADICTING_ON_MAIN})
    _git(work, "merge", "-q", "--no-edit", "main")
    _seed_plan_rows(work, [{**PLAN_ROW, "touch_set": TOUCH_SET}])


def edits(files: dict[str, str], evidence: str | None = None) -> AgentTurn:
    def turn(work: Path) -> str | None:
        _write(work, files)
        return evidence

    return turn


LEAVES_THE_TEST = edits({STORE: STORE_RESOLVED})
ONLY_REPORTS = edits({STORE: STORE_RESOLVED}, NEEDS_CONTRADICTING)
REPAIRS_THE_TEST = edits({"src/app.py": APP_RESOLVED, STORE: STORE_RESOLVED, CONTRADICTING: CONTRADICTING_REPAIRED})


class _ContainerResolver:
    def __init__(self, work: Path, monkeypatch: pytest.MonkeyPatch, passes: list[AgentTurn]) -> None:
        self.work, self.passes = work, passes
        self.payloads: list[dict[str, Any]] = []
        self.outcomes: list[dict[str, Any]] = []
        self.prompts: list[list[str]] = []
        self.real_run = review_loop.run_cmd
        monkeypatch.setattr(review_loop, "run_cmd", self._run_without_lint)
        monkeypatch.setattr(review_loop_resolver, "run_budgeted_turn", self._agent_turn)

    def _run_without_lint(self, args: list[str], *positional: Any, **options: Any) -> Any:
        if args[-2:] == ["task", "lint"]:
            return subprocess.CompletedProcess(args, 0, "", "")
        return self.real_run(args, *positional, **options)

    def _agent_turn(self, _repo: str, _agent: str, _model: str, prompt: str, *_rest: Any) -> None:
        self.prompts[-1].append(prompt)
        evidence = self.passes[len(self.payloads) - 1](self.work)
        payload = self.payloads[-1]
        answers = [{**row, "disposition": "applied"} for row in payload["findings"]]
        if evidence:
            answers[0].update(disposition="open", evidence=evidence)
        target = self.work / ".holon" / "review" / f"iter-{payload['iteration']}" / "dispositions.json"
        target.write_text(json.dumps({"dispositions": answers}), encoding="utf-8")

    def __call__(self, _role: str, _runner: str, _model: str, positional: list[str], **options: Any) -> int:
        assert "--resolve" in positional
        result_file = Path(options["result_file"])
        self.payloads.append(json.loads(result_file.read_text(encoding="utf-8")))
        self.prompts.append([])
        args = argparse.Namespace(
            findings_file=str(result_file),
            result_file=str(result_file),
            iteration=self.payloads[-1]["iteration"],
            dry_run=False,
            target=EXEC_TARGET,
            json=False,
            targeted_review_tests=True,
        )
        with pytest.raises(SystemExit) as stopped:
            review_loop._run_resolver_mode(args, str(self.work), EXEC_TARGET, "fake-agent", "fake-model")
        self.outcomes.append(json.loads(result_file.read_text(encoding="utf-8")))
        return int(stopped.value.code or 0)

    def touch_sets(self) -> list[list[str]]:
        return [payload["touch_set"] for payload in self.payloads]


@pytest.fixture
def work(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    enable_real_resolver(monkeypatch)
    RESOLVER_PRE_PUSH_RUNS.clear()
    monkeypatch.setattr(in_flight, "discover_in_flight_flows", lambda *_args, **_options: [])
    _, worktree = flow_worktree_copy(tmp_path_factory, tmp_path)
    _merge_main_with_contradicting_test(worktree)
    return worktree


def _run_loop(
    work: Path, monkeypatch: pytest.MonkeyPatch, passes: list[AgentTurn], intent: dict[str, Any] | None = None
) -> tuple[dict[str, Any], FlowContext, _ContainerResolver]:
    def real_head(_repo_dir: str, review_target: str) -> tuple[ReviewTarget, None]:
        return ReviewTarget(review_target, review_target, _git(work, "rev-parse", "HEAD")), None

    resolver = _ContainerResolver(work, monkeypatch, passes)
    ctx = _ensemble_ctx(work, intent_data=intent or INTENT)
    ctx.dispatcher = resolver

    def dispatch_container(
        target: ReviewTarget, iteration: int, findings: Any, action_ids: Any, rejected_findings: Any
    ) -> ResolverOutcome:
        resolver_input = ResolverInput(findings, action_ids, tuple(rejected_findings))
        return _dispatch_review_resolver(ctx, target, iteration, resolver_input)

    first_pass = with_clean_peers([_reviewer_of_both_files()])
    ensemble = FakeEnsemble(lambda _size: first_pass if not ensemble.calls[1:] else with_clean_peers([]))
    monkeypatch.setattr("sandbox_executor.flow.review.loop_iteration._resolve_reviewed_target", real_head)
    with _LoopStubs():
        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=2,
            ensemble_size=3,
            run_ensemble_fn=ensemble,
            run_resolver_fn=dispatch_container,
        )
    return res, ctx, resolver


def _reviewer_of_both_files() -> ReviewerResult:
    findings = tuple(ReviewFinding("important", path, 1, f"the handler in {path} is wrong") for path in REVIEWED)
    parsed = ParsedTrailer(ReviewerVerdict.CHANGES_REQUESTED, ReviewCounts(important=2), findings)
    return ReviewerResult.completed(1, "fake-agent", "fake-model", reviewer_report_rel(1, 1), "report", parsed)


def _started_iterations(ctx: FlowContext) -> int:
    return sum("Starting review iteration" in line for line in ctx.logs)


@pytest.mark.parametrize("first_pass", [LEAVES_THE_TEST, ONLY_REPORTS], ids=["leaves-it-alone", "only-reports-it"])
def test_a_test_from_main_that_contradicts_the_change_is_added_repaired_and_reviewed(
    first_pass: AgentTurn, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res, ctx, resolver = _run_loop(work, monkeypatch, [first_pass, REPAIRS_THE_TEST])

    halted = [line for line in ctx.logs if "resolver failed" in line]
    assert (halted, res["resolver_error"]) == ([], None)
    assert [payload["iteration"] for payload in resolver.payloads] == [1, 1]
    assert resolver.touch_sets() == [REVIEWED, [*REVIEWED, CONTRADICTING]]
    correction = plan_rows_on_origin(work)[-1]
    assert correction["touch_set"] == [*TOUCH_SET, {"path": CONTRADICTING}]
    assert _git(work, "show", f"refs/remotes/origin/{EXEC_TARGET}:{CONTRADICTING}") == CONTRADICTING_REPAIRED.strip()
    assert _started_iterations(ctx) == 2
