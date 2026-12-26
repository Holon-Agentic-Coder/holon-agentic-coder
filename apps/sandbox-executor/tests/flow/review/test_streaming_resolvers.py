from __future__ import annotations

import os
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy, wait_for_pending_ci
from sandbox_executor.flow.review import streaming_dispatch
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs
from sandbox_executor.flow.review.fixed_run_failures import fixed_run_handover
from sandbox_executor.flow.review.git_identity import _review_git_env
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.resolver import ResolverOutcome
from sandbox_executor.flow.review.streaming_consolidation import (
    _consolidate_with_verification,
    _ConsolidationRequest,
    _Issue,
)
from sandbox_executor.flow.review.streaming_dispatch import (
    _run_streaming_pass,
    _StreamingConfig,
    _StreamingCoordinator,
)
from sandbox_executor.flow.review.test_run_record import (
    _SOURCE_RESOLVER_PRE_PUSH,
    _note_test_run,
    _recording_test_runs,
    _started_test_run,
)
from sandbox_executor.git import run_git
from sandbox_executor.ledger.merged import read_merged_rows
from sandbox_executor.review_report import FindingRow
from sandbox_executor.review_target import ReviewTarget

from tests.flow.helpers import unreduced_agent_context

HYGIENE, UNIT, LINT = "Test - Hygiene", "Test - Unit", "Lint"
UNIT_TEST_ID = "tests/test_sample.py::test_unit_case"
UNIT_LOG = f"Unit\tRun unit tests\t2026-12-15T12:00:00Z FAILED {UNIT_TEST_ID} - assert 1 == 2\n"


def _check(name: str, bucket: str, run_id: str = "") -> dict[str, Any]:
    link = f"https://github.com/o/r/actions/runs/{run_id}/job/1" if run_id else ""
    state = "CANCELLED" if bucket == "cancel" else bucket.upper()
    return {"name": name, "bucket": bucket, "state": state, "link": link}


def _status(*checks: dict[str, Any]) -> dict[str, Any]:
    buckets = [check["bucket"] for check in checks]
    return {
        "source": "github_cli",
        "total": len(checks),
        "passed": buckets.count("pass"),
        "failed": buckets.count("fail") + buckets.count("cancel"),
        "pending": buckets.count("pending"),
        "checks": list(checks),
    }


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        self.sleeps.append(seconds)


def _recording_policy(clock: _FakeClock) -> tuple[CiWaitPolicy, list[list[str]]]:
    transitions: list[list[str]] = []
    policy = CiWaitPolicy(
        300.0,
        5.0,
        clock=clock.clock,
        sleep=clock.sleep,
        on_transition=lambda finished: transitions.append([str(check.get("name")) for check in finished]),
    )
    return policy, transitions


def test_transition_callback_fires_once_per_finished_check_at_the_right_poll() -> None:
    clock = _FakeClock()
    polls = [
        _status(_check(HYGIENE, "fail", "101"), _check(LINT, "pending"), _check(UNIT, "pending")),
        _status(_check(HYGIENE, "fail", "101"), _check(LINT, "pass"), _check(UNIT, "pending")),
        _status(_check(HYGIENE, "fail", "101"), _check(LINT, "pass"), _check(UNIT, "fail", "102")),
    ]
    policy, seen = _recording_policy(clock)
    calls = [0]

    def probe() -> dict[str, Any]:
        calls[0] += 1
        return polls[min(calls[0], len(polls) - 1)]

    _, result = wait_for_pending_ci(
        unreduced_agent_context(repo_dir="/nonexistent"), probe, dict(polls[0]), policy, stop_on_failure=False
    )

    assert seen == [[LINT], [UNIT]]
    assert result.pending_checks == ()
    assert clock.sleeps[0] == 5.0


def test_pending_polling_continues_after_a_failure_so_fail_fast_stays_off() -> None:
    clock = _FakeClock()
    polls = [
        _status(_check(HYGIENE, "fail", "101"), _check(UNIT, "pending")),
        _status(_check(HYGIENE, "fail", "101"), _check(UNIT, "pending")),
        _status(_check(HYGIENE, "fail", "101"), _check(UNIT, "pass")),
    ]
    policy, transitions = _recording_policy(clock)
    calls = [0]

    def probe() -> dict[str, Any]:
        calls[0] += 1
        return polls[min(calls[0], len(polls) - 1)]

    status, _result = wait_for_pending_ci(
        unreduced_agent_context(repo_dir="/nonexistent"), probe, dict(polls[0]), policy, stop_on_failure=False
    )

    assert status["failed"] == 1
    assert status["pending"] == 0
    assert clock.sleeps == [5.0, 10.0]
    assert transitions == [[UNIT]]


def test_callback_exceptions_never_break_the_wait_and_default_behaviour_is_unchanged() -> None:
    clock = _FakeClock()
    polls = [
        _status(_check(HYGIENE, "fail", "101"), _check(UNIT, "pending")),
        _status(_check(HYGIENE, "fail", "101"), _check(UNIT, "pass")),
    ]

    def probe() -> dict[str, Any]:
        return polls[min(len(clock.sleeps), len(polls) - 1)]

    def broken(_finished: list[dict[str, Any]]) -> None:
        raise RuntimeError("listener exploded")

    broken_policy = CiWaitPolicy(300.0, 5.0, clock=clock.clock, sleep=clock.sleep, on_transition=broken)
    with_callback, with_result = wait_for_pending_ci(
        unreduced_agent_context(repo_dir="/nonexistent"), probe, dict(polls[0]), broken_policy, stop_on_failure=False
    )
    plain_clock = _FakeClock()

    def plain_probe() -> dict[str, Any]:
        return polls[min(len(plain_clock.sleeps), len(polls) - 1)]

    plain_policy = CiWaitPolicy(300.0, 5.0, clock=plain_clock.clock, sleep=plain_clock.sleep)
    without_callback, without_result = wait_for_pending_ci(
        unreduced_agent_context(repo_dir="/nonexistent"),
        plain_probe,
        dict(polls[0]),
        plain_policy,
        stop_on_failure=False,
    )

    assert with_result.exhausted == without_result.exhausted is False
    assert with_callback == without_callback
    assert plain_clock.sleeps == clock.sleeps


TIMING, CANCELLED = "Timing Gate", "Cancel Run"
TIMING_STEPS = ["CI Timing Gate"]
LATE_ROW = FindingRow(
    id="FIND-LATE-001",
    severity="important",
    path="late.py",
    line=1,
    reviewers=(),
    summary="late reviewer finding",
    recommendation="fix",
)


def _ci_inputs(
    probe: Any,
    *,
    steps: dict[str, list[str]] | None = None,
    logs: dict[str, str] | None = None,
    rerun_fn: Any = None,
    budget: float = 180.0,
) -> CiInspectionInputs:
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    def detail_lookup(check: dict[str, Any]) -> dict[str, Any] | None:
        name = str(check.get("name") or "")
        failed_steps = (steps or {}).get(name)
        if failed_steps is None:
            return None
        timing = bool(failed_steps) and all(step.startswith("CI Timing Gate") for step in failed_steps)
        return {"name": name, "failed_steps": failed_steps, "timing_gate": timing}

    policy = CiWaitPolicy(budget, 5.0, clock=lambda: now[0], sleep=sleep)
    return CiInspectionInputs(
        repo_dir="/nonexistent",
        review_target="feature/streaming",
        proxy_env={},
        github=None,
        test_gate=None,
        ci_policy=policy,
        probe_ci=probe,
        wait_registration=lambda *_args, **_kwargs: None,
        pr_allowed=True,
        ci_registration_timeout=None,
        ci_poll_interval=5.0,
        clock=lambda: now[0],
        sleep=sleep,
        detail_lookup=detail_lookup,
        log_lookup=lambda check: (logs or {}).get(str(check.get("name") or "")),
        rerun_failed=rerun_fn,
    )


STREAMING_TARGET = ReviewTarget(
    raw="feature/streaming", head_branch="feature/streaming", head_sha="a" * 40, base_branch="main"
)


def _coordinator(context: FlowContext, inputs: CiInspectionInputs, **kwargs: Any) -> _StreamingCoordinator:
    config = _StreamingConfig(context=context, target=STREAMING_TARGET, iteration=1, ci_inputs=inputs, **kwargs)
    return _StreamingCoordinator(config)


def test_poll1_hygiene_starts_at_once_and_the_push_waits_for_poll3_unit(tmp_path: Path) -> None:
    poll1 = _status(_check(HYGIENE, "fail", "101"), _check(LINT, "pending"), _check(UNIT, "pending"))
    poll2 = _status(_check(HYGIENE, "fail", "101"), _check(LINT, "pass"), _check(UNIT, "pending"))
    poll3 = _status(_check(HYGIENE, "fail", "101"), _check(LINT, "pass"), _check(UNIT, "fail", "102"))
    hygiene_started = threading.Event()
    resolver_order: list[str] = []
    push_polls: list[int] = []
    polls_seen = [1]

    def probe() -> dict[str, Any]:
        polls_seen[0] += 1
        if polls_seen[0] == 2:
            assert hygiene_started.wait(timeout=5.0), "resolver must start while two checks are still pending"
            return poll2
        return poll3

    def resolver_fn(*, findings: list[FindingRow], **_kwargs: Any) -> ResolverOutcome:
        summary = findings[0].summary
        if HYGIENE in summary:
            resolver_order.append(HYGIENE)
            hygiene_started.set()
            return ResolverOutcome(head_sha="b" * 40, pushed=False, tests_passed=True, test_summary="hygiene ok")
        resolver_order.append(UNIT)
        return ResolverOutcome(head_sha="c" * 40, pushed=False, tests_passed=True, test_summary="unit ok")

    def push_fn(_ctx: FlowContext, _tgt: ReviewTarget, _sha: str, _err: str | None) -> tuple[bool, str | None]:
        push_polls.append(polls_seen[0])
        return True, None

    ctx = FlowContext(repo_dir=str(tmp_path), agent="a", model="m", token_reduce=False)
    inputs = _ci_inputs(probe, steps={HYGIENE: ["Run hygiene"], UNIT: ["Run unit tests"]}, logs={UNIT: UNIT_LOG})
    coord = _coordinator(ctx, inputs, run_resolver_fn=resolver_fn, push_fn=push_fn)
    outcome, settled, rerun_ids, resolved, unseen = coord.run(poll1)

    assert resolver_order == [HYGIENE, UNIT]
    assert push_polls == [3]
    assert settled["pending"] == 0
    assert outcome.pushed is True and outcome.error is None
    assert resolved == (HYGIENE, UNIT)
    assert unseen == () and rerun_ids == ()


def test_checkpointed_failure_list_carries_evidence_and_resumes_through_handover(tmp_path: Path) -> None:
    poll1 = _status(_check(HYGIENE, "fail", "101"), _check(UNIT, "pending"))
    poll3 = _status(_check(HYGIENE, "fail", "101"), _check(UNIT, "fail", "102"))
    polls_seen = [1]

    def probe() -> dict[str, Any]:
        polls_seen[0] += 1
        return poll3 if polls_seen[0] >= 2 else poll1

    def resolver_fn(*, findings: list[FindingRow], **_kwargs: Any) -> ResolverOutcome:
        if HYGIENE in findings[0].summary:
            return ResolverOutcome(head_sha="b" * 40, pushed=False, tests_passed=True, test_summary="hygiene ok")
        return ResolverOutcome(head_sha="a" * 40, pushed=False, tests_passed=False, error="unit resolver failed")

    ctx = FlowContext(repo_dir=str(tmp_path), agent="a", model="m", token_reduce=False)
    inputs = _ci_inputs(probe, steps={HYGIENE: ["Run hygiene"], UNIT: ["Run unit tests"]}, logs={UNIT: UNIT_LOG})
    outcome, settled, _rerun, resolved, unseen = _coordinator(
        ctx, inputs, run_resolver_fn=resolver_fn, push_fn=lambda *_a: (True, None)
    ).run(poll1)

    assert outcome.error is None
    assert resolved == (HYGIENE,) and unseen == (UNIT,)
    record = ctx.review_state["fixed_runs"]["a" * 40]
    entries = {entry["name"]: entry for entry in record["checks"]}
    unit = entries[UNIT]
    assert unit["run_id"] == "102" and unit["conclusion"] == "fail"
    assert unit["failed_steps"] == ["Run unit tests"]
    assert unit["failing_test_ids"] == [UNIT_TEST_ID] and UNIT_TEST_ID in unit["log_tail"]
    assert ctx.review_state["last_fixed_head"] == "a" * 40
    assert fixed_run_handover(ctx, 2, settled) == []

    record["handed"] = [HYGIENE]
    rows = fixed_run_handover(ctx, 2, poll1)
    assert rows and UNIT in rows[0].summary and "Run unit tests" in rows[0].summary


def test_timing_and_cancelled_failures_rerun_instead_of_reaching_the_resolver(tmp_path: Path) -> None:
    settled_status = _status(
        _check(TIMING, "fail", "301"), _check(CANCELLED, "cancel", "302"), _check(UNIT, "fail", "303")
    )
    reran: list[str] = []
    dispatched: list[str] = []

    def resolver_fn(*, findings: list[FindingRow], **_kwargs: Any) -> ResolverOutcome:
        dispatched.append(str(findings[0].summary))
        return ResolverOutcome(head_sha="b" * 40, pushed=False, tests_passed=True, test_summary="unit ok")

    ctx = FlowContext(repo_dir=str(tmp_path), agent="a", model="m", token_reduce=False)
    inputs = _ci_inputs(
        lambda: settled_status,
        steps={TIMING: TIMING_STEPS, UNIT: ["Run unit tests"]},
        rerun_fn=lambda run_id: reran.append(run_id) or True,
    )
    outcome, _settled, rerun_ids, _resolved, _unseen = _coordinator(
        ctx, inputs, run_resolver_fn=resolver_fn, push_fn=lambda *_a: (True, None)
    ).run(settled_status)

    assert reran == ["301", "302"] and rerun_ids == ("301", "302")
    assert outcome.error is None
    assert len(dispatched) == 1 and UNIT in dispatched[0]


def test_late_reviewer_finding_joins_the_same_consolidated_push(tmp_path: Path) -> None:
    poll1 = _status(_check(HYGIENE, "fail", "101"), _check(UNIT, "pending"))
    poll3 = _status(_check(HYGIENE, "fail", "101"), _check(UNIT, "pass"))
    seen_findings: list[str] = []
    holder: dict[str, _StreamingCoordinator] = {}
    polls_seen = [1]

    def probe() -> dict[str, Any]:
        polls_seen[0] += 1
        if polls_seen[0] == 2:
            holder["coord"].submit_findings([LATE_ROW])
            return poll3
        return poll1

    def resolver_fn(*, findings: list[FindingRow], **_kwargs: Any) -> ResolverOutcome:
        summary = findings[0].summary
        seen_findings.append(summary)
        if HYGIENE in summary:
            return ResolverOutcome(head_sha="b" * 40, pushed=False, tests_passed=True, test_summary="hygiene ok")
        return ResolverOutcome(head_sha="a" * 40, pushed=False, tests_passed=True, test_summary="review ok")

    ctx = FlowContext(repo_dir=str(tmp_path), agent="a", model="m", token_reduce=False)
    inputs = _ci_inputs(probe, steps={HYGIENE: ["Run hygiene"]})
    coord = _coordinator(ctx, inputs, run_resolver_fn=resolver_fn, push_fn=lambda *_a: (True, None))
    holder["coord"] = coord
    outcome, _settled, _rerun, _resolved, _unseen = coord.run(poll1)

    assert outcome.error is None
    assert any(LATE_ROW.summary in summary for summary in seen_findings)
    assert "hygiene ok" in (outcome.test_summary or "") and "review ok" in (outcome.test_summary or "")


def test_a_broken_initial_transition_listener_never_aborts_the_streaming_run(tmp_path: Path) -> None:
    poll1 = _status(_check(HYGIENE, "fail", "101"), _check(UNIT, "pending"))
    poll3 = _status(_check(HYGIENE, "fail", "101"), _check(UNIT, "pass"))
    polls_seen = [1]

    def probe() -> dict[str, Any]:
        polls_seen[0] += 1
        return poll3 if polls_seen[0] >= 2 else poll1

    resolved = ResolverOutcome(head_sha="b" * 40, pushed=False, tests_passed=True, test_summary="ok")
    ctx = FlowContext(repo_dir="/nonexistent", agent="a", model="m", token_reduce=False)
    inputs = _ci_inputs(probe, steps={HYGIENE: ["Run hygiene"]})
    coord = _coordinator(ctx, inputs, run_resolver_fn=lambda **_kwargs: resolved, push_fn=lambda *_a: (False, None))

    def broken(_finished: list[dict[str, Any]]) -> None:
        raise RuntimeError("listener exploded")

    coord.on_transition = broken
    outcome, settled, _rerun, _resolved, _unseen = coord.run(poll1)

    assert settled["pending"] == 0
    assert outcome.error is None and outcome.pushed is False


def test_push_is_released_when_the_ci_wait_budget_is_spent(tmp_path: Path) -> None:
    pending_forever = _status(_check(HYGIENE, "fail", "101"), _check(LINT, "pending"))
    pushes: list[str] = []

    resolved = ResolverOutcome(head_sha="b" * 40, pushed=False, tests_passed=True, test_summary="hygiene ok")
    ctx = FlowContext(repo_dir=str(tmp_path), agent="a", model="m", token_reduce=False)
    inputs = _ci_inputs(lambda: pending_forever, steps={HYGIENE: ["Run hygiene"]}, budget=15.0)

    def push_fn(_ctx: FlowContext, _tgt: ReviewTarget, sha: str, _err: str | None) -> tuple[bool, str | None]:
        pushes.append(sha)
        return True, None

    outcome, settled, _rerun, _resolved, _unseen = _coordinator(
        ctx, inputs, run_resolver_fn=lambda **_kwargs: resolved, push_fn=push_fn
    ).run(pending_forever)

    assert settled["pending"] == 1
    assert pushes == ["b" * 40]
    assert outcome.pushed is True and outcome.tests_passed is True


def _init_git_repo(tmp_path: Path, files: dict[str, str]) -> tuple[Path, Path, str]:
    remote, repo = tmp_path / "remote.git", tmp_path / "repo"
    repo.mkdir(parents=True)
    env = _review_git_env(os.environ)
    run_git(["init", "--bare", str(remote)], cwd=str(tmp_path))
    run_git(["init", "-b", "feature/streaming"], cwd=str(repo))
    run_git(["remote", "add", "origin", str(remote)], cwd=str(repo))
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    run_git(["add", "-A"], cwd=str(repo))
    run_git(["commit", "-m", "initial commit"], cwd=str(repo), env=env)
    run_git(["push", "-u", "origin", "feature/streaming"], cwd=str(repo))
    return repo, remote, run_git(["rev-parse", "HEAD"], cwd=str(repo)).stdout.strip()


def _one_line_patch(value: str) -> str:
    return "diff --git a/alpha.py b/alpha.py\n--- a/alpha.py\n+++ b/alpha.py\n@@ -1 +1 @@\n-VAL = 1\n" + f"+{value}\n"


def test_parallel_worktree_resolvers_land_in_one_verified_atomic_commit(tmp_path: Path) -> None:
    repo, _remote, base_sha = _init_git_repo(tmp_path, {"alpha.py": "VAL = 1\n", "beta.py": "VAL = 1\n"})
    failing = _status(_check(HYGIENE, "fail", "201"), _check(UNIT, "fail", "202"))
    barrier = threading.Barrier(2, timeout=5.0)

    def resolver_fn(*, findings: list[FindingRow], worktree: str, **_kwargs: Any) -> ResolverOutcome:
        barrier.wait()
        target_file = Path(worktree) / ("alpha.py" if HYGIENE in findings[0].summary else "beta.py")
        target_file.write_text("VAL = 2\n", encoding="utf-8")
        return ResolverOutcome(head_sha=base_sha, pushed=False, tests_passed=True, test_summary="local ok")

    ctx = FlowContext(
        repo_dir=str(repo), execution_branch="feature/streaming", agent="a", model="m", token_reduce=False
    )
    inputs = _ci_inputs(lambda: failing, steps={HYGIENE: ["Hygiene"], UNIT: ["Unit"]})
    cfg = _StreamingConfig(
        context=ctx,
        target=replace(STREAMING_TARGET, head_sha=base_sha),
        iteration=1,
        ci_inputs=inputs,
        run_resolver_fn=resolver_fn,
    )
    outcome, settled, _rerun, resolved, unseen = _StreamingCoordinator(cfg).run(failing)

    assert outcome.error is None and outcome.pushed is True and outcome.tests_passed is True
    assert outcome.head_sha != base_sha
    assert (repo / "alpha.py").read_text(encoding="utf-8") == "VAL = 2\n"
    assert (repo / "beta.py").read_text(encoding="utf-8") == "VAL = 2\n"
    assert run_git(["rev-list", "--count", f"{base_sha}..{outcome.head_sha}"], cwd=str(repo)).stdout.strip() == "1"
    assert settled["pending"] == 0 and resolved == (HYGIENE, UNIT) and unseen == ()
    message = run_git(["log", "-1", "--format=%B", outcome.head_sha], cwd=str(repo)).stdout
    assert "Action-Origin: pr_review" in message and "Review-Iteration: 1" in message
    assert "Review-Finding-Ids: FIND-CI-001-RUN" in message
    assert "Review-Severity: important" in message


CARRIED_ROW = FindingRow(
    id="FIND-CARRY-001",
    severity="important",
    path="carry.py",
    line=1,
    reviewers=(),
    summary="carried finding from an earlier iteration",
    recommendation="fix",
)


def test_carried_findings_join_the_streaming_input_and_survive_undisposed(tmp_path: Path) -> None:
    repo, _remote, base_sha = _init_git_repo(tmp_path, {"alpha.py": "VAL = 1\n"})
    poll1 = _status(_check(HYGIENE, "fail", "101"), _check(LINT, "pending"))
    poll3 = _status(_check(HYGIENE, "fail", "101"), _check(LINT, "pass"))
    polls_seen = [1]

    def probe() -> dict[str, Any]:
        polls_seen[0] += 1
        return poll3 if polls_seen[0] >= 2 else poll1

    seen: list[str] = []

    def resolver_fn(*, findings: list[FindingRow], **_kwargs: Any) -> ResolverOutcome:
        seen.extend(f.summary for f in findings)
        return ResolverOutcome(head_sha=base_sha, pushed=False, tests_passed=True, test_summary="ok")

    ctx = FlowContext(repo_dir=str(repo), agent="a", model="m", token_reduce=False)
    inputs = _ci_inputs(probe, steps={HYGIENE: ["Run hygiene"]})
    state = _ReviewLoopState.create(2, 5, False, review_target="feature/streaming")
    state.iteration = 2
    state.resolved_target = replace(STREAMING_TARGET, head_sha=base_sha)
    state.last_ci_status = poll1
    state.carried_rows = [CARRIED_ROW]

    class _Recorder:
        def record(self, _iteration: int, _dispositions: Any) -> int:
            return 0

    class _Gate:
        def accept_resolver_evidence(self, _sha: str, _rejected: Any) -> None:
            return None

    rt = SimpleNamespace(
        context=ctx,
        repo_dir=str(repo),
        resolver_enabled=True,
        effective_dry_run=False,
        ci_seams=inputs,
        run_resolver_fn=resolver_fn,
        test_gate=_Gate(),
        recorder=_Recorder(),
    )

    assert _run_streaming_pass(rt, state, []) is True
    assert any(CARRIED_ROW.summary in summary for summary in seen)
    assert [row.id for row in state.carried_rows] == [CARRIED_ROW.id]


def test_a_patch_that_does_not_apply_is_refused_instead_of_committed(tmp_path: Path) -> None:
    repo, _remote, base_sha = _init_git_repo(tmp_path, {"alpha.py": "VAL = 1\n"})
    bad_only = _ConsolidationRequest(
        str(repo),
        "feature/streaming",
        base_sha,
        [("bad", _one_line_patch("VAL = 9").replace("-VAL = 1", "-VAL = 999"))],
        "consolidate",
    )
    sha, applied, error = _consolidate_with_verification(bad_only, None)
    assert sha == base_sha and applied == () and error
    assert (repo / "alpha.py").read_text(encoding="utf-8") == "VAL = 1\n"
    assert run_git(["rev-list", "--count", f"{base_sha}..HEAD"], cwd=str(repo)).stdout.strip() == "0"

    drops: list[Any] = []
    patches = [("a", _one_line_patch("VAL = 2")), ("b", _one_line_patch("VAL = 9"))]
    request = _ConsolidationRequest(str(repo), "feature/streaming", base_sha, patches, "consolidate", drops=drops)
    sha2, applied2, error2 = _consolidate_with_verification(request, None)

    assert sha2 != base_sha and applied2 == ("a",) and error2 is None
    assert (repo / "alpha.py").read_text(encoding="utf-8") == "VAL = 2\n"
    assert len(drops) == 1 and drops[0].issue_key == "b" and drops[0].reason == "conflict"
    assert "alpha.py" in drops[0].paths


def test_test_run_of_a_worker_resolver_lands_in_the_ledger_of_the_loop(tmp_path: Path, monkeypatch) -> None:
    ctx = FlowContext(repo_dir=str(tmp_path), agent="a", model="m", token_reduce=False)
    ledger = str(tmp_path / "executions.jsonl")
    rt = SimpleNamespace(context=ctx, exec_file=ledger, review_target="feature/streaming", effective_dry_run=False)

    def noting_pass(worker_ctx: FlowContext, _target: ReviewTarget, iteration: int, *_rest: Any) -> ResolverOutcome:
        reported = {"test_mode": "targeted", "test_seconds": 1.5}
        _note_test_run(worker_ctx, _started_test_run(_SOURCE_RESOLVER_PRE_PUSH, reported, iteration))
        return ResolverOutcome(head_sha="b" * 40, pushed=worker_ctx is ctx)

    monkeypatch.setattr(streaming_dispatch, "_run_resolver_pass", noting_pass)
    coord = _coordinator(ctx, _ci_inputs(_status))
    with _recording_test_runs(rt, 1):
        issue = coord._resolve_issue(_Issue("issue-1", (LATE_ROW,)))
        assert not [line for line in ctx.logs if "Test run" in line]

    assert issue.outcome.pushed is False
    rows = [row for row in read_merged_rows(ledger) if row.get("test_run_source") == "resolver_pre_push"]
    assert [(row["test_mode"], row["test_seconds"], row["review_iteration"]) for row in rows] == [("targeted", 1.5, 1)]
    assert len([line for line in ctx.logs if "source resolver_pre_push, test_mode=targeted" in line]) == 1
