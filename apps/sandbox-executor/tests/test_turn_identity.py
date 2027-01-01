from __future__ import annotations

import argparse
import io
import json
import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.acceptance_contract import acceptance_request
from sandbox_executor.budgets import StageTimer, TurnBudgets
from sandbox_executor.entrypoint import (
    acceptance_check,
    conflict_resolver,
    executor_test_run,
    planner_run,
    review_loop_resolver,
    review_loop_test_repair,
)
from sandbox_executor.entrypoint.execution_args import ExecutionArgs
from sandbox_executor.entrypoint.executor import pre_push, self_check
from sandbox_executor.entrypoint.executor.run import ExecutionRun
from sandbox_executor.entrypoint.executor.self_check_constructs import SelfCheckHit
from sandbox_executor.entrypoint.planner_helpers import PlanContext
from sandbox_executor.entrypoint.planner_prompt_files import PlannerHooks, ReplanNotice
from sandbox_executor.entrypoint.rejected_attempt import RejectedAttempt
from sandbox_executor.entrypoint.review_loop_resolver import (
    ResolverTurnError,
    _ResolverStepDownTarget,
    _ResolverTurnAttempt,
    _run_resolver_agent,
    _run_resolver_with_step_down,
)
from sandbox_executor.entrypoint.review_loop_test_repair import TestRepair
from sandbox_executor.entrypoint.targeted_test_mode import ReviewTestRun
from sandbox_executor.entrypoint.test_failure_loop import FixRequest
from sandbox_executor.flow_observability import (
    DEFAULT_LOG_RELPATH,
    NOT_MEASURED,
    TURN_OBSERVABILITY_SCHEMA,
    read_observability_rows,
)
from sandbox_executor.flow_observability_summary import TOKEN_FIELDS
from sandbox_executor.review_ensemble import (
    ParsedTrailer,
    ReviewCounts,
    ReviewerStatus,
    ReviewerVerdict,
    ReviewRequest,
    render_review_trailer,
    run_ensemble,
)
from sandbox_executor.turn_identity import (
    ACCEPTANCE_CHECKER,
    EXECUTOR,
    EXECUTOR_SELF_CHECK_REPAIR,
    EXECUTOR_SELF_EXPLAINING_REPAIR,
    EXECUTOR_TEST_FAILURE_FIX,
    PLANNER,
    RESOLVER_REVIEW_FINDING,
    RESOLVER_TEST_FAILURE,
    REVIEWER,
    TURN_KINDS,
    turn_identity,
)
from sandbox_executor.turns import TurnConfig, run_turn

from tests.review_fakes import commit_reviewed_repo

REPO_ROOT = Path(__file__).resolve().parents[3]
COMPLETE_PLAN = (
    "# Plan\n\n## Overall Plan Metrics\n\n"
    "| metric | value |\n| --- | --- |\n"
    "| p_success_pred | 0.9 |\n| entropy_pred | 1.0 |\n| impact_pred | 10.0 |\n"
    "| cost_pred | 1.0 |\n| learning_value_pred | 1.0 |\n| ev_pred | 8.2 |\n\n"
    "## Step 1: Implement\n\nDetails.\n"
)
COMPLETE_NOTES = (
    "# Execution Record: E-1\n\n## Summary\n\nDone.\n\n## Actual Metrics\n\n"
    "| metric | value |\n| --- | --- |\n"
    "| success_actual | 1.0 |\n| entropy_actual | 1.0 |\n| impact_actual | 10.0 |\n"
    "| cost_actual | 1.0 |\n| learning_value_actual | 1.0 |\n\n## Steps Executed\n\n- Step 1\n\n## Tests Run\n\n- ok\n"
)
CLEAN_REVIEW = (
    "# Review\n\nLooks clean.\n\n"
    + render_review_trailer(ParsedTrailer(ReviewerVerdict.APPROVED, ReviewCounts()))
    + "\n"
)


class _FakeProcess:
    def __init__(self, stdout: bytes = b"", stderr: bytes = b"", returncode: int = 0) -> None:
        self.stdout = io.BytesIO(stdout)
        self.stderr = io.BytesIO(stderr)
        self.returncode: int | None = returncode
        self.pid = 4242

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode if self.returncode is not None else 0


class _HangingProcess:
    def __init__(self) -> None:
        self.stdout = io.BytesIO(b"")
        self.stderr = io.BytesIO(b"")
        self.returncode: int | None = None
        self.pid = 5151

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        self.returncode = -15
        return -15


class _StubRunner:
    def build_cmd(self, model: str, _prompt_file: str, _intent_file: str | None, prompt: str) -> list[str]:
        return ["claude", "--model", model, prompt]

    def build_command(self, prompt: str, model: str) -> list[str]:
        return ["claude", "--model", model, prompt]

    def cleanup_ephemeral_credentials(self) -> None:
        return None

    def get_version(self) -> str:
        return "1.0.0"


def _install_popen(monkeypatch: pytest.MonkeyPatch, factory: Callable[..., Any]) -> None:
    real_run_turn = run_turn

    def wrapped(cmd: Any, *, config: TurnConfig | None = None, **kwargs: Any) -> Any:
        kwargs.setdefault("popen_factory", factory)
        kwargs.setdefault("tool_sampler", None)
        kwargs.setdefault("child_lister", None)
        return real_run_turn(cmd, config=config, **kwargs)

    monkeypatch.setattr("sandbox_executor.turns.run_turn", wrapped)
    monkeypatch.setattr("sandbox_executor.entrypoint.conflict_resolver.run_turn", wrapped)
    monkeypatch.setattr("sandbox_executor.entrypoint.review_loop_resolver.run_turn", wrapped)
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.run_turn", wrapped)


def test_planner_kind_and_reprompt_keep_planner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plan_path = tmp_path / "plans" / "P-1.md"
    calls = 0

    def fake_popen(*_args: Any, **_kwargs: Any) -> _FakeProcess:
        nonlocal calls
        calls += 1
        plan_path.parent.mkdir(parents=True, exist_ok=True)
        plan_path.write_text("# Plan\n\nIncomplete.\n" if calls == 1 else COMPLETE_PLAN, encoding="utf-8")
        return _FakeProcess()

    _install_popen(monkeypatch, fake_popen)
    ctx = PlanContext(
        repo_dir=str(tmp_path),
        intent_branch="I-1/_",
        intent_branch_prefix="I-1",
        plan_id="P-1",
        plan_seq=1,
        plan_branch="I-1/P-1/_",
        plan_md_rel="plans/P-1.md",
        plan_md_path=str(plan_path),
        agent_name="claude-agent",
        model_name="claude-opus-5-5",
        safe_model="claude-opus-5-5",
        entropy_budget=15.0,
    )

    hooks = PlannerHooks(
        run_cmd=lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout="", stderr=""),
        run_turn=lambda *ra, **rkw: run_turn(
            *ra, popen_factory=fake_popen, tool_sampler=None, child_lister=None, **rkw
        ),
        get_runner=lambda _name: _StubRunner(),
        unique_temp_file=lambda prefix, suffix: str(tmp_path / f"{prefix}1{suffix}"),
        get_file_structure=lambda _repo: "",
        build_replan_paragraph=lambda _fb, _budget: "",
        check_plan_ev=lambda *_a: None,
    )
    outcome, _err, _timer, _ctx = planner_run.run_authoring_stage(
        ctx, "Plan {intent_json}", {"intent_id": "I-1"}, ReplanNotice("", ""), hooks
    )
    assert outcome is not None and len(outcome.turns) == 2
    rows = read_observability_rows(tmp_path / DEFAULT_LOG_RELPATH)
    assert [(r["stage"], r["turn_kind"]) for r in rows] == [("plan", PLANNER), ("plan", PLANNER)]


def test_executor_kind_and_followup_keep_executor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes_path = tmp_path / "executions" / "E-1.md"
    calls = 0

    def fake_popen(*_args: Any, **_kwargs: Any) -> _FakeProcess:
        nonlocal calls
        calls += 1
        notes_path.parent.mkdir(parents=True, exist_ok=True)
        notes_path.write_text(
            "# Execution Record: E-1\n\nPartial.\n" if calls == 1 else COMPLETE_NOTES, encoding="utf-8"
        )
        return _FakeProcess()

    _install_popen(monkeypatch, fake_popen)
    exec_run = ExecutionRun(
        ExecutionArgs(
            plan_branch="I-1/P-1/_",
            agent_name="claude-agent",
            model_name="claude-opus-5-5",
            partial_branch=None,
        )
    )
    exec_run.repo_dir = str(tmp_path)
    exec_run.runner = _StubRunner()
    exec_run.exec_seq = 1
    exec_run.notes_rel = "executions/E-1.md"
    exec_run.notes_path = str(notes_path)
    exec_run.intent_data = {"intent_id": "I-1"}
    exec_run._stage_timer = StageTimer("execute", 60.0)
    exec_run._supervise_authoring("base", "full", TurnBudgets(turn_seconds=60.0, stall_seconds=60.0))
    rows = read_observability_rows(tmp_path / DEFAULT_LOG_RELPATH)
    assert [(r["stage"], r["turn_kind"]) for r in rows] == [("execute", EXECUTOR), ("execute", EXECUTOR)]


def test_executor_self_check_repair_kind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_popen(monkeypatch, lambda *_a, **_kw: _FakeProcess())
    monkeypatch.setattr(conflict_resolver, "get_runner", lambda _name: _StubRunner())
    monkeypatch.setattr(self_check, "_entrypoint_git_runner", lambda _repo: lambda _args: "feature\n")
    hit = SelfCheckHit("named test", "tests/test_x.py", "missing")
    findings = [self_check.SelfCheckFindings((hit,)), self_check.SelfCheckFindings()]
    monkeypatch.setattr(self_check, "collect_findings", lambda *_a, **_kw: findings.pop(0))
    run_obj = SimpleNamespace(
        repo_dir=str(tmp_path),
        plan_tip="HEAD",
        intent_data={},
        args=SimpleNamespace(agent_name="claude-agent", model_name="claude-opus-5-5"),
    )
    self_check.run_self_check(run_obj)
    rows = read_observability_rows(tmp_path / DEFAULT_LOG_RELPATH)
    assert [(r["stage"], r["turn_kind"]) for r in rows] == [("execute", EXECUTOR_SELF_CHECK_REPAIR)]


def test_executor_self_explaining_repair_kind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_popen(monkeypatch, lambda *_a, **_kw: _FakeProcess())
    monkeypatch.setattr(conflict_resolver, "get_runner", lambda _name: _StubRunner())
    repo = SimpleNamespace(
        run=lambda *_a, **_kw: SimpleNamespace(stdout="feature\n", returncode=0),
        add=lambda *_a, **_kw: SimpleNamespace(returncode=0),
        diff=lambda *_a, **_kw: SimpleNamespace(returncode=0),
        commit=lambda *_a, **_kw: SimpleNamespace(returncode=0),
    )
    ok = pre_push.repair_self_explaining_violations(
        repo, str(tmp_path), ("claude-agent", "claude-opus-5-5"), "E-1", "a.py:1: added docstring"
    )
    assert ok is True
    rows = read_observability_rows(tmp_path / DEFAULT_LOG_RELPATH)
    assert [(r["stage"], r["turn_kind"]) for r in rows] == [("execute", EXECUTOR_SELF_EXPLAINING_REPAIR)]


def test_executor_test_failure_fix_kind_across_tiers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    codes = [1, 0]
    _install_popen(monkeypatch, lambda *_a, **_kw: _FakeProcess(returncode=codes.pop(0)))
    monkeypatch.setattr(conflict_resolver, "get_runner", lambda _name: _StubRunner())
    repo = SimpleNamespace(run=lambda *_a, **_kw: SimpleNamespace(stdout="feature\n", returncode=0))
    fixer = executor_test_run.FixRunner("claude-agent", "claude-opus-5-5", StageTimer("execute", 60.0))
    loop = executor_test_run.default_failure_loop(str(tmp_path), repo, fixer=fixer)
    assert loop.ports.fix_turn is not None
    req_one = FixRequest(
        "new_regression", ("test_a.py::test_1",), {"test_a.py::test_1": "err"}, "sig", "claude-haiku-4-5", 1
    )
    req_two = FixRequest(
        "new_regression", ("test_a.py::test_1",), {"test_a.py::test_1": "err"}, "sig", "claude-sonnet-4-6", 2
    )
    with pytest.raises(RuntimeError):
        loop.ports.fix_turn(req_one)
    assert loop.ports.fix_turn(req_two) is None
    rows = read_observability_rows(tmp_path / DEFAULT_LOG_RELPATH)
    assert [(r["stage"], r["turn_kind"]) for r in rows] == [
        ("execute", EXECUTOR_TEST_FAILURE_FIX),
        ("execute", EXECUTOR_TEST_FAILURE_FIX),
    ]


def test_reviewer_kind_under_concurrent_threads(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    head_sha = commit_reviewed_repo(repo_dir)
    request = ReviewRequest(str(repo_dir), head_sha, "origin/main", "Title", "Body", "diff\n", 1)
    barrier = threading.Barrier(2)

    def concurrent_turn(cmd: list[str], *, cwd: str, watch_path: str, **kwargs: Any) -> Any:
        Path(watch_path).write_text(CLEAN_REVIEW, encoding="utf-8")
        barrier.wait(timeout=10)
        return run_turn(
            cmd,
            cwd=cwd,
            watch_path=watch_path,
            popen_factory=lambda *_a, **_kw: _FakeProcess(),
            tool_sampler=None,
            child_lister=None,
            **kwargs,
        )

    results = run_ensemble(
        request,
        agent="claude-agent",
        model="claude-opus-5-5",
        size=2,
        concurrency=2,
        turn_runner=concurrent_turn,
        runner_factory=lambda _agent: _StubRunner(),
        template_text="Review `{repo_dir}`.",
    )
    assert [r.status for r in results] == [ReviewerStatus.COMPLETED, ReviewerStatus.COMPLETED]
    rows = read_observability_rows(repo_dir / DEFAULT_LOG_RELPATH)
    assert [(r["stage"], r["turn_kind"]) for r in rows] == [("review", REVIEWER), ("review", REVIEWER)]


def test_resolver_review_finding_kind_with_worktree_and_step_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = tmp_path / "resolver-worktree"
    worktree.mkdir()
    disp_path = worktree / ".holon" / "review" / "dispositions.json"
    calls = 0

    def fake_popen(*_args: Any, **_kwargs: Any) -> _FakeProcess:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _FakeProcess(stderr=b"HTTP 429: usage limit reached", returncode=1)
        disp_path.parent.mkdir(parents=True, exist_ok=True)
        disp_path.write_text(json.dumps([{"id": "F-1", "disposition": "fixed"}]), encoding="utf-8")
        return _FakeProcess()

    _install_popen(monkeypatch, fake_popen)
    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda _name: _StubRunner())
    monkeypatch.setattr(
        review_loop_resolver,
        "step_down_for_quota",
        lambda target, _ex, _stop: setattr(target, "model", "claude-sonnet-4-6") or {"to": "claude-sonnet-4-6"},
    )

    def execute_turn(
        repo_dir: str, _branch: str, _it: int, prompt: str, agent_model: tuple[str, str]
    ) -> _ResolverTurnAttempt:
        try:
            raw = _run_resolver_agent(repo_dir, agent_model[0], agent_model[1], prompt, str(disp_path))
            return _ResolverTurnAttempt(raw, None, "")
        except ResolverTurnError as exc:
            return _ResolverTurnAttempt([], str(exc), exc.output_tail, quota_stop=exc.quota_stop)

    target = _ResolverStepDownTarget("claude-agent", "claude-opus-5-5", execute_turn)
    repair = TestRepair(
        repo_dir=str(worktree),
        iteration=1,
        take_turn=lambda prompt: _run_resolver_with_step_down(str(worktree), "feature", 1, prompt, target),
        tests=ReviewTestRun(str(worktree), ()),
    )
    attempt = repair.first_turn("Fix F-1")
    assert attempt.error is None
    rows = read_observability_rows(worktree / DEFAULT_LOG_RELPATH)
    assert [(r["stage"], r["turn_kind"]) for r in rows] == [
        ("review", RESOLVER_REVIEW_FINDING),
        ("review", RESOLVER_REVIEW_FINDING),
    ]


def test_resolver_test_failure_kind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    disp_path = tmp_path / ".holon" / "review" / "dispositions.json"

    def fake_popen(*_args: Any, **_kwargs: Any) -> _FakeProcess:
        disp_path.parent.mkdir(parents=True, exist_ok=True)
        disp_path.write_text(json.dumps([{"id": "F-1", "disposition": "fixed"}]), encoding="utf-8")
        return _FakeProcess()

    _install_popen(monkeypatch, fake_popen)
    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda _name: _StubRunner())
    monkeypatch.setattr(
        review_loop_test_repair,
        "load_rejected_attempt",
        lambda *_a, **_kw: RejectedAttempt(None, ("tests/test_a.py::test_1",), "1 failed"),
    )

    def take_turn(prompt: str) -> tuple[_ResolverTurnAttempt, None, list[dict[str, Any]]]:
        raw = _run_resolver_agent(str(tmp_path), "claude-agent", "claude-opus-5-5", prompt, str(disp_path))
        return _ResolverTurnAttempt(raw, None, ""), None, []

    repair = TestRepair(str(tmp_path), 1, take_turn, ReviewTestRun(str(tmp_path), ()), prompt="Fix F-1")
    commit_answers = [
        ((), "abc", True, False, "Resolver pre-push test failed (exit 1)"),
        ((), "def", True, True, None),
    ]
    result = repair.commit_repaired([{"id": "F-1"}], lambda _raw: commit_answers.pop(0))
    assert result.error is None
    rows = read_observability_rows(tmp_path / DEFAULT_LOG_RELPATH)
    assert [(r["stage"], r["turn_kind"]) for r in rows] == [("review", RESOLVER_TEST_FAILURE)]


def test_acceptance_checker_kind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    reply_path = repo_dir / acceptance_check.REPLY_RELATIVE_PATH
    head = "a" * 40
    criteria = ("Add feature",)

    def fake_popen(*_args: Any, **_kwargs: Any) -> _FakeProcess:
        reply_path.parent.mkdir(parents=True, exist_ok=True)
        reply_path.write_text(
            json.dumps({"head_sha": head, "criteria": [{"criterion": criteria[0], "verdict": "met", "reason": "ok"}]}),
            encoding="utf-8",
        )
        return _FakeProcess()

    _install_popen(monkeypatch, fake_popen)
    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda _name: _StubRunner())
    req_file = tmp_path / "req.json"
    req_file.write_text(json.dumps(acceptance_request(criteria, "diff", head)), encoding="utf-8")
    args = argparse.Namespace(acceptance_request_file=str(req_file), result_file=str(tmp_path / "res.json"))
    assert acceptance_check.run(args, str(repo_dir), "claude-agent", "claude-opus-5-5", "feature") == 0
    rows = read_observability_rows(repo_dir / DEFAULT_LOG_RELPATH)
    assert [(r["stage"], r["turn_kind"]) for r in rows] == [("review", ACCEPTANCE_CHECKER)]


def test_identity_resets_after_normal_exit_and_exception(tmp_path: Path) -> None:
    with turn_identity(RESOLVER_REVIEW_FINDING, "review"):
        run_turn(
            ["claude"],
            cwd=str(tmp_path),
            popen_factory=lambda *_a, **_kw: _FakeProcess(),
            tool_sampler=None,
            child_lister=None,
        )
    run_turn(
        ["claude"],
        cwd=str(tmp_path),
        popen_factory=lambda *_a, **_kw: _FakeProcess(),
        tool_sampler=None,
        child_lister=None,
    )

    with pytest.raises(RuntimeError), turn_identity(EXECUTOR_SELF_CHECK_REPAIR, "execute"):
        raise RuntimeError("boom")
    run_turn(
        ["claude"],
        cwd=str(tmp_path),
        popen_factory=lambda *_a, **_kw: _FakeProcess(),
        tool_sampler=None,
        child_lister=None,
    )

    rows = read_observability_rows(tmp_path / DEFAULT_LOG_RELPATH)
    assert [(r["stage"], r["turn_kind"]) for r in rows] == [
        ("review", RESOLVER_REVIEW_FINDING),
        ("turn", NOT_MEASURED),
        ("turn", NOT_MEASURED),
    ]


def test_failed_turns_record_identity_and_not_measured_fields(tmp_path: Path) -> None:
    def missing_popen(*_a: Any, **_kw: Any) -> Any:
        raise FileNotFoundError(2, "No such file or directory", "missing-agent")

    with turn_identity(EXECUTOR_SELF_CHECK_REPAIR, "execute"):
        start_fail = run_turn(
            ["missing-agent"], cwd=str(tmp_path), popen_factory=missing_popen, tool_sampler=None, child_lister=None
        )
    assert start_fail.returncode == 127 and start_fail.start_error == "No such file or directory"

    hanging = _HangingProcess()
    times = iter([0.0, 0.0, 10.0, 10.0, 10.0])

    def kill_hanging(_pg: int, _sig: int) -> None:
        hanging.returncode = -15

    with turn_identity(RESOLVER_TEST_FAILURE, "review"):
        timed_out = run_turn(
            ["claude"],
            cwd=str(tmp_path),
            turn_budgets=TurnBudgets(turn_seconds=5.0, stall_seconds=5.0),
            clock=lambda: next(times, 10.0),
            sleeper=lambda _s: None,
            popen_factory=lambda *_a, **_kw: hanging,
            killpg=kill_hanging,
            getpgid=lambda pid: pid,
            tool_sampler=None,
            child_lister=None,
        )
    assert timed_out.breach is not None

    with turn_identity(ACCEPTANCE_CHECKER, "review"):
        nonzero = run_turn(
            ["claude"],
            cwd=str(tmp_path),
            popen_factory=lambda *_a, **_kw: _FakeProcess(returncode=2),
            tool_sampler=None,
            child_lister=None,
        )
    assert nonzero.returncode == 2

    rows = read_observability_rows(tmp_path / DEFAULT_LOG_RELPATH)
    assert [(r["stage"], r["turn_kind"]) for r in rows] == [
        ("execute", EXECUTOR_SELF_CHECK_REPAIR),
        ("review", RESOLVER_TEST_FAILURE),
        ("review", ACCEPTANCE_CHECKER),
    ]
    for row in rows:
        assert row["model_wait_seconds"] == NOT_MEASURED
        for field_name in TOKEN_FIELDS:
            assert row[field_name] == NOT_MEASURED


def test_unwritable_turn_log_never_raises_on_normal_or_start_failure(tmp_path: Path) -> None:
    blocker = tmp_path / ".holon"
    blocker.write_text("not a directory", encoding="utf-8")
    ok = run_turn(
        ["claude"],
        cwd=str(tmp_path),
        popen_factory=lambda *_a, **_kw: _FakeProcess(returncode=0),
        tool_sampler=None,
        child_lister=None,
    )
    assert ok.returncode == 0
    failed = run_turn(
        ["missing-agent"],
        cwd=str(tmp_path),
        popen_factory=lambda *_a, **_kw: (_ for _ in ()).throw(FileNotFoundError(2, "missing", "missing-agent")),
        tool_sampler=None,
        child_lister=None,
    )
    assert failed.returncode == 127 and failed.start_error == "missing"


def test_schema_and_observability_doc_list_all_turn_kinds() -> None:
    assert TURN_OBSERVABILITY_SCHEMA["version"] == 1
    schema_kinds = TURN_OBSERVABILITY_SCHEMA["fields"]["turn_kind"]
    assert schema_kinds == [*TURN_KINDS, NOT_MEASURED]
    doc_text = (REPO_ROOT / "docs" / "observability_schema.md").read_text(encoding="utf-8")
    for kind in TURN_KINDS:
        assert f"`{kind}`" in doc_text
