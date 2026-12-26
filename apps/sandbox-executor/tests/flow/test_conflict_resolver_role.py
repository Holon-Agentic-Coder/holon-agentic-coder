from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.exit_errors import MissingAntigravitySessionError
from sandbox_executor.flow import conflict_resolver_role, host_remote
from sandbox_executor.flow.conflict_resolver_attempt import ARTEFACT_DIR
from sandbox_executor.flow.conflict_resolver_role import _ConflictCodeResolver
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.limit_wait import LimitClock
from sandbox_executor.flow.review.test_run_record import _recording_test_runs
from sandbox_executor.flow.target_probe import TargetProbe
from sandbox_executor.flow.target_sync import sync_with_target
from sandbox_executor.flow.target_sync_result import CodeResolution, CodeResolver, SyncBoundary, SyncRequest
from sandbox_executor.flow_limits import FlowLimits, flow_limits_scope
from sandbox_executor.git import run_git
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.module_budget_guard import MODULE_BUDGET_CONFIG
from sandbox_executor.quota_park import rendered_quota_cause
from sandbox_executor.turns import TurnResult

from tests.flow.helpers import _git
from tests.flow_repo_templates import FlowCommit, build_flow_history, flow_history_copy
from tests.ledger_conflict_repos import FLOW_BRANCH
from tests.test_provider_limits import FABLE_LIMIT, MONTHLY_SPEND_LIMIT, NOW, ORG_SPEND_LIMIT, SESSION_LIMIT

LEDGER = "holon-knowledge/ledger/executions.jsonl"
FRAGMENT = "holon-knowledge/ledger/pending/executions/I-1-x.jsonl"
APP = "src/app.py"
HAIKU, SONNET, OPUS = "claude-haiku-4-5", "claude-sonnet-4-6", "claude-opus-5-5"
Edit = Callable[[Path], None]


def _resolve(work: Path, *more_edits: tuple[str, str]) -> None:
    for path, text in ((APP, "x = 1\ny = 2\n"), *more_edits):
        (work / path).write_text(text, encoding="utf-8")


class FakeDispatcher:
    def __init__(self, script: list[tuple[Edit | None, str | dict]], test_run: dict | None = None) -> None:
        self.script = list(script)
        self.test_run = test_run or {}
        self.calls: list[dict] = []

    def __call__(self, role, runner, model, positional_args, **kwargs) -> int:
        work = Path(kwargs["target_worktree"])
        payload = json.loads(Path(kwargs["result_file"]).read_text(encoding="utf-8"))
        self.calls.append(
            {"role": role, "model": model, "tier": positional_args[2], "payload": payload, "app": _app(work)}
        )
        edit, verdict = self.script.pop(0)
        if edit is not None:
            edit(work)
        failing = ["tests/test_app.py::test_x"] if verdict == "tests_failed" else []
        result = {"verdict": verdict, "reason": f"{verdict} reason", "failing_tests": failing, **self.test_run}
        written = verdict if isinstance(verdict, dict) else result
        Path(kwargs["result_file"]).write_text(json.dumps(written), encoding="utf-8")
        return 0

    def tiers(self) -> list[str]:
        return [call["tier"] for call in self.calls]


def _app(work: Path) -> str:
    return (work / APP).read_text(encoding="utf-8") if (work / APP).exists() else ""


BASE_FILES = {
    LEDGER: json.dumps({"execution_id": "E-base"}) + "\n",
    APP: "x = 0\n",
    "src/other.py": "o = 0\n",
    ".gitignore": "tmp/\n",
}
APP_CONFLICT = (FlowCommit("main", {APP: "y = 2\n"}, "target"), FlowCommit(FLOW_BRANCH, {APP: "x = 1\n"}, "flow"))


@pytest.fixture
def work_with(tmp_path_factory: pytest.TempPathFactory, tmp_path: Path) -> Callable[..., Path]:
    return lambda *commits: flow_history_copy(tmp_path_factory, tmp_path, BASE_FILES, (*APP_CONFLICT, *commits)).work


@pytest.fixture
def pushes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    real = host_remote.push_commit

    def spy(worktree, sha, branch):
        calls.append(sha)
        return real(worktree, sha, branch)

    monkeypatch.setattr("sandbox_executor.flow.target_sync_merge.push_commit", spy)
    return calls


def _context(
    work: Path, dispatcher: FakeDispatcher, agent: str = "claude-agent", intent: dict | None = None
) -> FlowContext:
    return FlowContext(
        target_worktree=str(work),
        agent=agent,
        model="claude-opus-5-5" if agent == "claude-agent" else "codex",
        intent_data=intent or {"intent_id": "I-1"},
        plan_branch="I-1-x/P-2-y/_",
        dispatcher=dispatcher,
        token_reduce=False,
    )


def _sync(
    work: Path,
    dispatcher: FakeDispatcher,
    agent: str = "claude-agent",
    intent: dict | None = None,
    code_resolver: CodeResolver | None = None,
):
    request = SyncRequest(
        str(work),
        FLOW_BRANCH,
        "main",
        "execute",
        SyncBoundary.STAGE_START,
        str(work / LEDGER),
        "E-3-z",
        code_resolver=code_resolver or _ConflictCodeResolver(_context(work, dispatcher, agent, intent)),
    )
    return sync_with_target(request)


def _rows(work: Path) -> list[dict]:
    return [row for row in read_merged_rows(str(work / LEDGER)) if row.get("action") == "target_sync"]


def _merging(work: Path) -> bool:
    return run_git(["rev-parse", "-q", "--verify", "MERGE_HEAD"], cwd=str(work), check=False).returncode == 0


def test_first_tier_success_merges_with_one_dispatch(work_with, pushes):
    work = work_with()
    dispatcher = FakeDispatcher([(_resolve, "resolved")])
    result = _sync(work, dispatcher)
    assert result.status == "merged" and (result.resolver_tier, result.attempts) == (HAIKU, 1)
    assert dispatcher.tiers() == [HAIKU]
    call = dispatcher.calls[0]
    assert call["role"] == "conflict-resolver" and call["payload"]["paths"] == [APP]
    assert call["payload"]["plan_path"] and call["payload"]["intent"] == {"intent_id": "I-1"}
    assert (work / APP).read_text(encoding="utf-8") == "x = 1\ny = 2\n"
    assert [(row["resolver_tier"], row["attempts"]) for row in _rows(work)] == [(HAIKU, 1)]
    assert len(pushes) == 1


def test_lint_failure_then_success_escalates_once(work_with, pushes):
    work = work_with()
    dispatcher = FakeDispatcher([(None, "lint_failed"), (_resolve, "resolved")])
    result = _sync(work, dispatcher)
    assert result.status == "merged" and dispatcher.tiers() == [HAIKU, SONNET] and result.attempts == 2
    models_dispatched_per_attempt_tier = [call["model"] for call in dispatcher.calls]
    assert models_dispatched_per_attempt_tier == [HAIKU, SONNET]


def test_each_failure_kind_escalates_in_ladder_order(work_with, pushes):
    work = work_with()
    script = [(_resolve, "tests_failed"), (None, "cannot_decide"), (_resolve, "resolved")]
    dispatcher = FakeDispatcher(script)
    result = _sync(work, dispatcher)
    assert result.status == "merged" and dispatcher.tiers() == [HAIKU, SONNET, OPUS]
    app_after_tests_failed_reset = dispatcher.calls[1]["app"]
    assert "<<<<<<< " in app_after_tests_failed_reset


def test_an_out_of_set_edit_is_reverted_and_the_next_tier_sees_markers(work_with, pushes):
    work = work_with()
    dispatcher = FakeDispatcher(
        [(lambda work: _resolve(work, ("src/other.py", "o = 9\n")), "resolved"), (_resolve, "resolved")]
    )
    result = _sync(work, dispatcher)
    assert result.status == "merged" and dispatcher.tiers() == [HAIKU, SONNET]
    assert "<<<<<<< " in dispatcher.calls[1]["app"]
    assert (work / "src/other.py").read_text(encoding="utf-8") == "o = 0\n"


def test_tampering_stops_after_one_dispatch(work_with, pushes):
    work = work_with()
    head_before_agent_commit = _git(work, "rev-parse", "HEAD")

    def commit(work: Path) -> None:
        _resolve(work)
        _git(work, "commit", "-qam", "agent commit")

    dispatcher = FakeDispatcher([(commit, "resolved"), (_resolve, "resolved")])
    result = _sync(work, dispatcher)
    assert result.status == "blocked" and dispatcher.tiers() == [HAIKU]
    assert result.test_result.startswith("tampered") and pushes == []
    assert not _merging(work) and _git(work, "rev-parse", "HEAD~1") == head_before_agent_commit
    assert _git(work, "diff", "--name-only", "HEAD~1", "HEAD") == FRAGMENT
    assert result.head_after == _git(work, "rev-parse", "HEAD")


def test_exhaustion_fails_closed_without_a_push(work_with, pushes):
    work = work_with()
    head = _git(work, "rev-parse", "HEAD")
    dispatcher = FakeDispatcher([(_resolve, "tests_failed"), (_resolve, "lint_failed"), (_resolve, "tests_failed")])
    result = _sync(work, dispatcher)
    assert result.status == "blocked" and result.error.startswith("code conflicts unresolved")
    assert dispatcher.tiers() == [HAIKU, SONNET, OPUS]
    assert not _merging(work) and pushes == []
    assert _git(work, "rev-parse", "HEAD~1") == head
    assert _git(work, "diff", "--name-only", "HEAD~1", "HEAD") == FRAGMENT
    row = _rows(work)[-1]
    assert (row["outcome"], row["resolver_tier"], row["attempts"]) == ("blocked", OPUS, 3)
    assert "tests/test_app.py::test_x" in row["test_result"] and len(row["test_result"]) <= 500
    assert len(list((work / ARTEFACT_DIR).glob("*.diff"))) == 3
    assert _git(work, "status", "--porcelain") == ""


def test_the_module_budget_file_blocks_before_any_dispatch(work_with, pushes):
    work = work_with(
        FlowCommit("main", {MODULE_BUDGET_CONFIG: "{}\n"}, "target budget"),
        FlowCommit(FLOW_BRANCH, {MODULE_BUDGET_CONFIG: '{"x": 1}\n'}, "flow budget"),
    )
    dispatcher = FakeDispatcher([])
    result = _sync(work, dispatcher)
    assert result.status == "blocked" and dispatcher.calls == []
    assert result.test_result == "module budget file in conflict set" and not _merging(work)


def test_a_one_tier_ladder_fails_closed_after_one_attempt(work_with, pushes):
    work = work_with()
    dispatcher = FakeDispatcher([(_resolve, "lint_failed")])
    result = _sync(work, dispatcher, agent="codex-agent")
    assert result.status == "blocked" and dispatcher.tiers() == ["gpt-5-codex"] and result.attempts == 1


def test_a_container_without_a_verdict_counts_as_agent_failure(work_with, pushes):
    work = work_with()

    class Silent(FakeDispatcher):
        def __call__(self, role, runner, model, positional_args, **kwargs) -> int:
            self.calls.append({"tier": positional_args[2]})
            return 1

    dispatcher = Silent([])
    result = _sync(work, dispatcher)
    assert result.status == "blocked" and dispatcher.tiers() == [HAIKU, SONNET, OPUS]
    assert result.test_result.startswith("agent_failed")


class RaisingDispatcher(FakeDispatcher):
    def __init__(self, error: BaseException) -> None:
        super().__init__([])
        self.error = error

    def __call__(self, role, runner, model, positional_args, **kwargs) -> int:
        self.calls.append({"tier": positional_args[2]})
        raise self.error


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (MissingAntigravitySessionError("Error: no session"), "dispatch failed: launcher aborted with exit code 1"),
        (RuntimeError("boom"), "dispatch failed: boom"),
    ],
)
def test_a_launcher_abort_counts_as_agent_failure(work_with, pushes, monkeypatch, error, reason):
    work = work_with()
    verdicts: list[dict] = []
    describe = conflict_resolver_role._describe
    monkeypatch.setattr(conflict_resolver_role, "_describe", lambda v, r="": verdicts.append(v) or describe(v, r))
    dispatcher = RaisingDispatcher(error)
    result = _sync(work, dispatcher)
    assert result.status == "blocked" and dispatcher.tiers() == [HAIKU, SONNET, OPUS]
    assert result.test_result.startswith("agent_failed") and not _merging(work) and pushes == []
    assert verdicts == [{"verdict": "agent_failed", "reason": reason}] * 3


def test_a_keyboard_interrupt_is_never_swallowed(work_with, pushes):
    work = work_with()
    dispatcher = RaisingDispatcher(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        _sync(work, dispatcher)
    assert dispatcher.tiers() == [HAIKU] and pushes == []


def test_resolver_test_edits_propagate_to_sync_result(tmp_path, pushes):
    files = {
        LEDGER: json.dumps({"execution_id": "E-base"}) + "\n",
        APP: "x = 0\n",
        "tests/test_app.py": "assert True\n",
    }
    commits = [
        FlowCommit("main", {APP: "y = 2\n", "src/target_only.py": "t = 1\n"}, "target"),
        FlowCommit(FLOW_BRANCH, {APP: "x = 1\n"}, "flow"),
    ]
    work = build_flow_history(tmp_path, {**files, ".gitignore": "tmp/\n"}, commits).work

    test_edit = ("tests/test_app.py", "assert 1 == 1\n")
    result = _sync(work, FakeDispatcher([(lambda work: _resolve(work, test_edit), "resolved")]))
    assert result.status == "merged"
    assert result.code_paths == (APP,)
    assert result.resolver_test_edits == ("tests/test_app.py",)
    assert "src/target_only.py" in result.changed_paths


class _RecordingResolver:
    def __init__(self, context: FlowContext) -> None:
        self.context = context
        self.resolutions: list[CodeResolution] = []

    def __call__(self, worktree: str, code_paths: list[str], probe: TargetProbe) -> CodeResolution:
        self.resolutions.append(_ConflictCodeResolver(self.context)(worktree, code_paths, probe))
        return self.resolutions[-1]

    def test_run_lines(self) -> list[str]:
        return [line.split("] ", 1)[1] for line in self.context.logs if "[Test Run]" in line]


@pytest.mark.parametrize(
    ("test_run", "measured", "lines"),
    [
        (
            {"test_mode": "targeted", "test_seconds": 3.4567},
            ("targeted", 3.457),
            ["[Test Run] source conflict_verification, test_mode=targeted, test_seconds=3.457."],
        ),
        ({}, ("", None), []),
        ({"test_mode": "", "test_seconds": None}, ("", None), []),
    ],
)
def test_a_reported_verification_run_reaches_the_resolution_the_sync_row_and_one_flow_log_line(
    work_with, pushes, test_run, measured, lines
):
    work = work_with()
    dispatcher = FakeDispatcher([(_resolve, "resolved")], test_run)
    resolver = _RecordingResolver(_context(work, dispatcher))

    result = _sync(work, dispatcher, code_resolver=resolver)

    assert result.status == "merged"
    assert [(found.test_mode, found.test_seconds) for found in resolver.resolutions] == [measured]
    assert (result.test_mode, result.test_seconds) == measured
    row_run = {key: value for key, value in _rows(work)[-1].items() if key in ("test_mode", "test_seconds")}
    assert row_run == ({"test_mode": measured[0], "test_seconds": measured[1]} if lines else {})
    assert resolver.test_run_lines() == lines


@pytest.mark.parametrize(("last_verdict", "outcome"), [("resolved", "success"), ("tests_failed", "blocked")])
def test_every_attempt_that_ran_tests_logs_its_own_run_and_the_sync_row_lists_the_earlier_ones_apart(
    work_with, pushes, last_verdict, outcome
):
    work = work_with()
    script = [(_resolve, "tests_failed"), (_resolve, "tests_failed"), (_resolve, last_verdict)]
    dispatcher = FakeDispatcher(script, {"test_mode": "full", "test_seconds": 12})
    resolver = _RecordingResolver(_context(work, dispatcher))

    _sync(work, dispatcher, code_resolver=resolver)

    assert dispatcher.tiers() == [HAIKU, SONNET, OPUS]
    assert (
        resolver.test_run_lines()
        == ["[Test Run] source conflict_verification, test_mode=full, test_seconds=12.000."] * 3
    )
    earlier = {"source": "conflict_verification", "test_mode": "full", "test_seconds": 12.0}
    assert [(found.test_mode, found.test_seconds) for found in resolver.resolutions] == [("full", 12.0)]
    assert resolver.resolutions[0].test_runs == (earlier, earlier)
    row = _rows(work)[-1]
    assert (row["outcome"], row["attempts"], row["test_mode"], row["test_seconds"]) == (outcome, 3, "full", 12.0)
    assert row["test_runs"] == [earlier, earlier]


def test_a_verification_run_inside_a_review_iteration_is_counted_in_its_own_row_and_not_in_the_sync_row(
    work_with, pushes, tmp_path
):
    work = work_with()
    dispatcher = FakeDispatcher([(_resolve, "resolved")], {"test_mode": "full", "test_seconds": 30.25})
    context = _context(work, dispatcher)
    review_ledger = tmp_path / "review-executions.jsonl"
    rt = SimpleNamespace(
        context=context, exec_file=str(review_ledger), review_target="feature", effective_dry_run=False
    )

    with _recording_test_runs(rt, 4):
        result = _sync(work, dispatcher, code_resolver=_ConflictCodeResolver(context))
        assert result.status == "merged" and not review_ledger.exists()

    assert (result.test_mode, result.test_seconds) == ("", None)
    assert not {"test_mode", "test_seconds"} & set(_rows(work)[-1])
    rows = read_merged_rows(str(review_ledger))
    assert [
        (row["test_run_source"], row["test_mode"], row["test_seconds"], row["review_iteration"]) for row in rows
    ] == [("conflict_verification", "full", 30.25, 4)]
    assert [line.split("] ", 1)[1] for line in context.logs if "Test run:" in line] == [
        "[Review Loop] Test run: iteration 4, source conflict_verification, test_mode=full, test_seconds=30.250."
    ]


PLANS = "holon-knowledge/ledger/plans.jsonl"
PENDING_PLANS = "holon-knowledge/ledger/pending/plans/I-1-x.jsonl"
PLAN_ROW_TEXT = json.dumps({"intent_branch": "I-1-x/_", "plan_id": "P-2-y", "touch_set": [APP]}) + "\n"
FORGED_PLAN_ROW = json.dumps({"intent_branch": "I-1-x/_", "plan_id": "P-2-y", "ledger_revision": 9, "touch_set": ["*"]})


@pytest.mark.parametrize("ledger_path", [PLANS, PENDING_PLANS])
def test_a_plans_ledger_row_written_by_the_agent_is_tampering_and_is_restored(work_with, pushes, ledger_path):
    work = work_with(FlowCommit(FLOW_BRANCH, {PLANS: PLAN_ROW_TEXT}, "plan row"))

    def forge(work: Path) -> None:
        _resolve(work)
        (work / ledger_path).parent.mkdir(parents=True, exist_ok=True)
        with open(work / ledger_path, "a", encoding="utf-8") as handle:
            handle.write(FORGED_PLAN_ROW + "\n")

    dispatcher = FakeDispatcher([(forge, "resolved"), (_resolve, "resolved")])
    result = _sync(work, dispatcher)

    assert result.status == "blocked" and dispatcher.tiers() == [HAIKU]
    assert result.test_result.startswith("tampered: plan_ledger_agent_edit") and pushes == []
    assert (work / PLANS).read_text(encoding="utf-8") == PLAN_ROW_TEXT
    assert not (work / PENDING_PLANS).exists()


FABLE = "claude-fable-5-2"
OPUS_5_6 = "claude-opus-5-6"
SESSION_RESUME_AFTER = "2026-12-01T06:41:00Z"
SECONDS_UNTIL_SESSION_RESUME = 13260.0
ORG_RESUME_AFTER = "2026-12-07T19:01:00Z"


def _limit_verdict(message: str) -> dict:
    cause = rendered_quota_cause(TurnResult(returncode=1, stderr=message), NOW)
    assert cause is not None
    return {"verdict": "agent_failed", "reason": f"agent turn exited with code 1 ({cause})", "failing_tests": []}


def _step_down_line(exhausted: str, replacement: str) -> str:
    return (
        f"Quota step-down: claude-agent / {exhausted} is out of quota (no reset time was named); "
        f"continuing on {replacement}."
    )


@dataclass
class _LimitRun:
    status: str
    tiers: list[str]
    sleeps: list[float]
    logs: list[str]
    test_result: str

    def logged(self, text: str) -> bool:
        return any(text in line for line in self.logs)


def _run_with_limits(
    work: Path, script: list[tuple[Edit | None, str | dict]], limits: FlowLimits | None = None, model: str = OPUS
) -> _LimitRun:
    dispatcher = FakeDispatcher(script)
    context = _context(work, dispatcher)
    context.model = model
    sleeps: list[float] = []
    resolver = _ConflictCodeResolver(context, clock=LimitClock(now=lambda: NOW, sleep=sleeps.append))
    with flow_limits_scope(limits or FlowLimits()):
        result = _sync(work, dispatcher, code_resolver=resolver)
    return _LimitRun(result.status, dispatcher.tiers(), sleeps, context.logs, result.test_result)


@pytest.mark.parametrize("message", [FABLE_LIMIT, MONTHLY_SPEND_LIMIT])
def test_model_limit_on_fable_steps_down_to_opus_5_6_and_logs_it(
    work_with, pushes, monkeypatch, isolated_cooldown_and_discovery, message
):
    monkeypatch.setattr(conflict_resolver_role, "tier_ladder", lambda _agent, _model: (FABLE,))

    run = _run_with_limits(work_with(), [(None, _limit_verdict(message)), (_resolve, "resolved")], model=FABLE)

    assert run.status == "merged"
    assert run.tiers == [FABLE, OPUS_5_6]
    assert run.sleeps == []
    assert run.logged(_step_down_line(FABLE, OPUS_5_6))


def test_model_limit_on_the_lowest_model_continues_on_the_next_ladder_tier(
    work_with, pushes, isolated_cooldown_and_discovery
):
    run = _run_with_limits(work_with(), [(None, _limit_verdict(MONTHLY_SPEND_LIMIT)), (_resolve, "resolved")])

    assert run.status == "merged"
    assert run.tiers == [HAIKU, SONNET]
    assert run.sleeps == []
    assert run.logged(_step_down_line(HAIKU, SONNET))


def test_model_limit_never_returns_to_a_tried_model_and_never_logs_that_it_does(
    work_with, pushes, isolated_cooldown_and_discovery
):
    script = [(None, "cannot_decide"), (None, _limit_verdict(MONTHLY_SPEND_LIMIT)), (_resolve, "resolved")]

    run = _run_with_limits(work_with(), script)

    assert run.status == "merged"
    assert run.tiers == [HAIKU, SONNET, OPUS]
    assert run.logged(_step_down_line(SONNET, OPUS))
    assert not run.logged(_step_down_line(SONNET, HAIKU))


def test_model_limit_with_no_untried_model_halts_and_says_so(work_with, pushes, isolated_cooldown_and_discovery):
    script = [(None, "cannot_decide"), (None, "cannot_decide"), (None, _limit_verdict(MONTHLY_SPEND_LIMIT))]

    run = _run_with_limits(work_with(), script)

    assert run.status == "blocked"
    assert run.tiers == [HAIKU, SONNET, OPUS]
    assert run.sleeps == []
    assert run.test_result == f"Model limit: claude-agent / {OPUS} is out of quota; no untried model remains."


def test_model_limit_under_no_fallback_halts_on_the_first_model(work_with, pushes, isolated_cooldown_and_discovery):
    run = _run_with_limits(
        work_with(), [(None, _limit_verdict(MONTHLY_SPEND_LIMIT))], limits=FlowLimits(no_fallback=True)
    )

    assert run.status == "blocked"
    assert run.tiers == [HAIKU]
    assert "--no-fallback" in run.test_result
    assert run.logged("Quota step-down disabled by --no-fallback")
    assert not run.logged("continuing on")


def test_account_limit_inside_wait_window_sleeps_and_retries_same_model(
    work_with, pushes, isolated_cooldown_and_discovery
):
    run = _run_with_limits(
        work_with(),
        [(None, _limit_verdict(SESSION_LIMIT)), (_resolve, "resolved")],
        limits=FlowLimits(limit_wait_max_seconds=20_000),
    )

    assert run.status == "merged"
    assert run.tiers == [HAIKU, HAIKU]
    assert run.sleeps == [SECONDS_UNTIL_SESSION_RESUME]
    assert any(SESSION_RESUME_AFTER in line and "no other model is tried" in line for line in run.logs)


def test_account_limit_beyond_wait_window_halts_without_trying_other_models_and_reports_reset(
    work_with, pushes, isolated_cooldown_and_discovery
):
    run = _run_with_limits(
        work_with(), [(None, _limit_verdict(ORG_SPEND_LIMIT))], limits=FlowLimits(limit_wait_max_seconds=3600)
    )

    assert run.status == "blocked"
    assert run.tiers == [HAIKU]
    assert run.sleeps == []
    assert ORG_RESUME_AFTER in run.test_result
    assert run.logged(ORG_RESUME_AFTER)


def test_account_limit_without_reset_halts_cleanly(work_with, pushes, isolated_cooldown_and_discovery):
    run = _run_with_limits(work_with(), [(None, _limit_verdict("You've hit your weekly limit"))])

    assert run.status == "blocked"
    assert run.tiers == [HAIKU]
    assert run.sleeps == []
    assert "named no reset time" in run.test_result


def test_account_limit_with_repeated_reset_halts_after_one_wait(work_with, pushes, isolated_cooldown_and_discovery):
    run = _run_with_limits(
        work_with(),
        [(None, _limit_verdict(SESSION_LIMIT)), (None, _limit_verdict(SESSION_LIMIT))],
        limits=FlowLimits(limit_wait_max_seconds=20_000),
    )

    assert run.status == "blocked"
    assert run.tiers == [HAIKU, HAIKU]
    assert run.sleeps == [SECONDS_UNTIL_SESSION_RESUME]
    assert SESSION_RESUME_AFTER in run.test_result


def test_ordinary_failure_whose_reason_mentions_a_limit_escalates_as_before(
    work_with, pushes, isolated_cooldown_and_discovery
):
    mention = {"verdict": "cannot_decide", "reason": "the code handles a usage limit reached message"}

    run = _run_with_limits(work_with(), [(None, mention), (_resolve, "resolved")])

    assert run.status == "merged"
    assert run.tiers == [HAIKU, SONNET]
    assert run.sleeps == []
    assert not run.logged("Quota step-down")
    assert not run.logged("Account limit")
