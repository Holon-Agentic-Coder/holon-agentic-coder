from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.flow import ReviewMode, run_review_loop
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci_policy import summarise_ci_checks
from sandbox_executor.flow.review.fixed_run_failures import FIXED_RUN_SETTLE_BUDGET_SECONDS, fixed_run_handover
from sandbox_executor.flow.target_sync_result import SyncResult
from sandbox_executor.review_ensemble import (
    ConsensusVerdict,
    ParsedTrailer,
    ReviewCounts,
    ReviewerResult,
    ReviewerVerdict,
    ReviewFinding,
    serialize_review_outcome,
)
from sandbox_executor.review_target import DiffVerdict, ReviewTarget

from tests.flow.github.fake_github import FakeGitHub, ci_checks_payload, merge_view
from tests.test_review_dispatch import EXEC_TARGET, _make_context

FIXED_HEAD, PUSHED_HEAD = "a" * 40, "b" * 40
HYGIENE, UNIT, LINT = "Test - Hygiene", "Test - Unit", "Lint"
FAILED_STEPS = {HYGIENE: ["Run hygiene checks"], UNIT: ["Run unit tests"]}
UNIT_TEST_ID = "tests/test_app.py::test_handler"
FAILED_LOGS = {UNIT: f"Unit\tRun unit tests\t2026-12-01T04:50:07.1Z FAILED {UNIT_TEST_ID} - assert 1 == 2\n"}


def _check(name: str, bucket: str, run_id: str = "") -> dict[str, Any]:
    link = f"https://github.com/o/r/actions/runs/{run_id}/job/1" if run_id else ""
    return {"name": name, "bucket": bucket, "state": bucket.upper(), "link": link}


FIXED_RUN_POLLS = [
    summarise_ci_checks([_check(HYGIENE, "fail", "101"), _check(UNIT, "pending"), _check(LINT, "pending")]),
    summarise_ci_checks([_check(HYGIENE, "fail", "101"), _check(UNIT, "pending"), _check(LINT, "pass")]),
    summarise_ci_checks([_check(HYGIENE, "fail", "101"), _check(UNIT, "fail", "102"), _check(LINT, "pass")]),
]
PUSHED_RUN_POLLS = [
    summarise_ci_checks([_check(HYGIENE, "pass"), _check(UNIT, "pending"), _check(LINT, "pass")]),
    summarise_ci_checks([_check(HYGIENE, "pass"), _check(UNIT, "pass"), _check(LINT, "pass")]),
]
GREEN = summarise_ci_checks([_check(HYGIENE, "pass", "201"), _check(UNIT, "pass", "201"), _check(LINT, "pass", "201")])


class Scenario:
    def __init__(
        self,
        fixed_polls: list[dict[str, Any]],
        pushed_polls: list[dict[str, Any]],
        *,
        objecting: bool,
        ci_wait_budget: float = 600.0,
    ):
        self.fixed_polls, self.pushed_polls = fixed_polls, pushed_polls
        self.objecting = objecting
        self.events: list[tuple[str, Any]] = []
        self.payloads: list[dict[str, Any]] = []
        self.pushed = False
        self.now = 0.0
        self.probe_times: list[float] = []
        self.push_times: list[float] = []
        self.ci_wait_budget = ci_wait_budget

    def probe(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        polls = self.pushed_polls if self.pushed else self.fixed_polls
        index = sum(1 for kind, value in self.events if kind == "probe" and value[0] == self.pushed)
        status = polls[min(index, len(polls) - 1)]
        self.events.append(("probe", (self.pushed, index + 1, status)))
        self.probe_times.append(self.now)
        return status

    def push(self, *_args: Any) -> None:
        self.pushed = True
        self.events.append(("push", None))
        self.push_times.append(self.now)

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def detail_lookup(self, *_args: Any) -> Any:
        return lambda check: {"name": check["name"], "failed_steps": FAILED_STEPS.get(check["name"], [])}

    def log_lookup(self, *_args: Any) -> Any:
        return lambda check: FAILED_LOGS.get(check["name"])

    def dispatch(self, _role, _runner, _model, positional_args, **kwargs) -> int:
        result_file = kwargs["result_file"]
        if "--resolve" in positional_args:
            return self._resolve(result_file)
        if self.objecting:
            finding = ReviewFinding("important", "src/app.py", 12, "important problem in the handler")
            parsed = ParsedTrailer(ReviewerVerdict.CHANGES_REQUESTED, ReviewCounts(important=1), (finding,))
            verdict = ConsensusVerdict.CHANGES_REQUESTED
        else:
            parsed, verdict = ParsedTrailer(ReviewerVerdict.APPROVED, ReviewCounts(), ()), ConsensusVerdict.APPROVED
        reviewers = [ReviewerResult.completed(i, "test-agent", "test-model", f"r{i}.md", "", parsed) for i in (1, 2, 3)]
        Path(result_file).write_text(json.dumps(serialize_review_outcome(reviewers, verdict)), encoding="utf-8")
        return 0 if verdict is ConsensusVerdict.APPROVED else 1

    def _resolve(self, result_file: str) -> int:
        payload = json.loads(Path(result_file).read_text(encoding="utf-8"))
        self.payloads.append(payload)
        self.events.append(("resolve", len(self.payloads)))
        dispositions = [{**item, "disposition": "applied", "rejection_reason": None} for item in payload["findings"]]
        outcome = {"resolver": True, "dispositions": dispositions, "head_sha": PUSHED_HEAD, "error": None}
        Path(result_file).write_text(json.dumps(outcome), encoding="utf-8")
        return 0


def _forbid_subprocess(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("the loop ran a subprocess")


def _patch_host_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    github = FakeGitHub(standing_view=merge_view(), checks=ci_checks_payload(passed=1), head_sha=FIXED_HEAD)
    target = ReviewTarget(raw=EXEC_TARGET, head_branch=EXEC_TARGET, head_sha=FIXED_HEAD)
    git_head = SimpleNamespace(returncode=0, stdout=f"{FIXED_HEAD}\n")
    monkeypatch.setattr("shutil.which", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("sandbox_executor.flow.review.loop.GitHubAdapter", lambda *_args, **_kwargs: github)
    monkeypatch.setattr("sandbox_executor.flow.review.ensemble.resolve_review_target", lambda *_args, **_kwargs: target)
    monkeypatch.setattr("sandbox_executor.flow.review.local_tests.run_git", lambda *_args, **_kwargs: git_head)
    monkeypatch.setattr(
        "sandbox_executor.review_target.verify_review_diff",
        lambda *_args, **_kwargs: (DiffVerdict.VERIFIED, "1 path"),
    )


def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: Scenario, ctx=None) -> dict[str, Any]:
    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)
    ctx = ctx or _make_context(tmp_path, dispatcher=scenario.dispatch)
    _patch_host_loop(monkeypatch)
    monkeypatch.setattr("subprocess.run", _forbid_subprocess)
    monkeypatch.setattr("sandbox_executor.flow.review.loop_runtime.probe_ci_checks", scenario.probe)
    monkeypatch.setattr("sandbox_executor.flow.review.resolver.push_commit", scenario.push)
    monkeypatch.setattr("sandbox_executor.flow.review.fixed_run_failures.gh_detail_lookup", scenario.detail_lookup)
    monkeypatch.setattr("sandbox_executor.flow.review.fixed_run_failures.gh_failed_log_lookup", scenario.log_lookup)
    monkeypatch.setattr(
        "sandbox_executor.flow.review.loop_iteration._commit_pending_ledger_rows", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        "sandbox_executor.flow.review.loop_finalize._commit_pending_ledger_rows", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        "sandbox_executor.flow.review.sync_points.sync_review_head",
        lambda *_args, **_kwargs: SyncResult("unchanged", "", "", ""),
    )
    monkeypatch.setattr(
        "sandbox_executor.flow.review.loop_iteration.approval_fingerprint_of", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        "sandbox_executor.flow.review.loop_finalize.approval_fingerprint_of", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        "sandbox_executor.flow.review.delta_review._decide_from_git",
        lambda *_args, **_kwargs: ReviewMode("full", "delta check stubbed"),
    )
    return run_review_loop(
        ctx,
        target=EXEC_TARGET,
        max_iterations=2,
        ensemble_size=3,
        auto_pr=False,
        ci_wait_budget=scenario.ci_wait_budget,
        clock=lambda: scenario.now,
        sleep=scenario.sleep,
    )


def _findings_by_id(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["id"]: item for item in payload["findings"]}


def test_the_push_waits_for_the_fixed_run_and_hands_its_later_failure_to_the_next_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = Scenario(FIXED_RUN_POLLS, PUSHED_RUN_POLLS, objecting=True)
    ctx = _make_context(tmp_path, dispatcher=scenario.dispatch)

    _run(tmp_path, monkeypatch, scenario, ctx)

    kinds = [kind if kind != "probe" else f"probe:{value[0]}:{value[1]}" for kind, value in scenario.events]
    first_resolve, first_push = kinds.index("resolve"), kinds.index("push")
    assert kinds[:first_resolve] == ["probe:False:1"]
    assert kinds[first_resolve:first_push] == ["resolve", "probe:False:2", "probe:False:3"]
    assert len(scenario.payloads) == 2
    assert HYGIENE in str(_findings_by_id(scenario.payloads[0]).get("FIND-CI-001"))
    assert UNIT not in json.dumps(scenario.payloads[0])
    handover = _findings_by_id(scenario.payloads[1]).get("FIND-CI-002-RUN")
    assert handover is not None
    assert f"Test - Unit (run 102; failed steps: Run unit tests; failing tests: {UNIT_TEST_ID})" in handover["summary"]
    assert f"log tail:\nFAILED {UNIT_TEST_ID} - assert 1 == 2" in handover["summary"]
    assert HYGIENE not in handover["summary"]
    second_resolve = kinds.index("resolve", first_push)
    pushed_head_statuses = [
        value[2] for kind, value in scenario.events[:second_resolve] if kind == "probe" and value[0]
    ]
    assert all(check["bucket"] != "fail" for status in pushed_head_statuses for check in status["checks"])
    record = ctx.review_state["fixed_runs"][FIXED_HEAD]
    assert [entry["name"] for entry in record["checks"]] == [HYGIENE, UNIT]
    assert record["handed"] == [HYGIENE, UNIT]


def test_an_approved_head_is_never_blocked_by_a_recorded_fixed_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = Scenario([GREEN], [GREEN], objecting=False)
    ctx = _make_context(tmp_path, dispatcher=scenario.dispatch)
    unseen = {"name": UNIT, "run_id": "102", "conclusion": "fail", "failed_steps": [], "classification": "defect"}
    record = {"checks": [unseen], "handed": [], "pending": [], "recorded_at": "2026-12-01T00:00:00Z"}
    ctx.review_state.update({"fixed_runs": {"c" * 40: record}, "last_fixed_head": "c" * 40})

    res = _run(tmp_path, monkeypatch, scenario, ctx)

    assert res["consensus"]["approved"] is True
    assert scenario.payloads == []
    assert ctx.review_state["fixed_runs"]["c" * 40]["handed"] == []


def test_a_spent_wait_budget_logs_the_pending_checks_and_still_pushes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stuck = [summarise_ci_checks([_check(HYGIENE, "fail", "101"), _check(UNIT, "pending")])]
    scenario = Scenario(stuck, PUSHED_RUN_POLLS, objecting=True, ci_wait_budget=30.0)
    ctx = _make_context(tmp_path, dispatcher=scenario.dispatch)

    _run(tmp_path, monkeypatch, scenario, ctx)

    assert ("push", None) in scenario.events
    assert any("before the resolver push; still pending: Test - Unit" in line for line in ctx.logs)
    assert ctx.review_state["fixed_runs"][FIXED_HEAD]["pending"] == [UNIT]


def test_the_recorded_log_evidence_survives_a_checkpoint_into_the_next_handover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = Scenario(FIXED_RUN_POLLS, PUSHED_RUN_POLLS, objecting=True)
    ctx = _make_context(tmp_path, dispatcher=scenario.dispatch)
    _run(tmp_path, monkeypatch, scenario, ctx)
    ctx.review_state["fixed_runs"][FIXED_HEAD]["handed"] = [HYGIENE]

    restored = FlowContext.from_dict(json.loads(json.dumps(ctx.to_dict())))

    [unit] = [entry for entry in restored.review_state["fixed_runs"][FIXED_HEAD]["checks"] if entry["name"] == UNIT]
    assert unit["failing_test_ids"] == [UNIT_TEST_ID]
    assert unit["log_tail"] == f"FAILED {UNIT_TEST_ID} - assert 1 == 2"
    [row] = fixed_run_handover(restored, 3, summarise_ci_checks([]))
    assert row.id == "FIND-CI-003-RUN"
    assert UNIT_TEST_ID in row.summary


def _first_pre_push_probe_time(scenario: Scenario) -> float:
    first_resolve = next(index for index, (kind, _value) in enumerate(scenario.events) if kind == "resolve")
    probes_before_resolve = sum(1 for kind, _value in scenario.events[:first_resolve] if kind == "probe")
    return scenario.probe_times[probes_before_resolve]


def test_a_queued_leg_on_the_fixed_head_holds_the_push_for_at_most_the_settle_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    macos_unit = "Test - Unit (macos-latest)"
    unit_pending = summarise_ci_checks(
        [_check(HYGIENE, "fail", "101"), _check(UNIT, "pending"), _check(macos_unit, "pending")]
    )
    unit_failed = summarise_ci_checks(
        [_check(HYGIENE, "fail", "101"), _check(UNIT, "fail", "102"), _check(macos_unit, "pending")]
    )
    fixed_polls = [unit_pending, unit_pending, unit_failed]
    scenario = Scenario(fixed_polls, PUSHED_RUN_POLLS, objecting=True, ci_wait_budget=1800.0)
    ctx = _make_context(tmp_path, dispatcher=scenario.dispatch)

    _run(tmp_path, monkeypatch, scenario, ctx)

    assert scenario.push_times[0] - _first_pre_push_probe_time(scenario) == FIXED_RUN_SETTLE_BUDGET_SECONDS
    record = ctx.review_state["fixed_runs"][FIXED_HEAD]
    assert [entry["name"] for entry in record["checks"]] == [HYGIENE, UNIT]
    assert record["pending"] == [macos_unit]
    handover = _findings_by_id(scenario.payloads[1]).get("FIND-CI-002-RUN")
    assert handover is not None
    assert "Test - Unit (run 102" in handover["summary"]


def _finalize_state(**overrides: Any) -> SimpleNamespace:
    fields: dict[str, Any] = {
        "consensus_reached": False,
        "pr_refusal_error": None,
        "infra_error": None,
        "iteration": 2,
        "last_label": 2,
        "budget": 2,
        "tests_not_measured": False,
        "passes": 1,
        "finding_ids": ["F1"],
        "ensemble_verdict": None,
        "halted_before_loop": False,
        "is_dirty": False,
        "reviewed_head_sha": None,
        "effective_base_branch": "main",
        "pr_res": {},
        "carried_head_changed": False,
        "carried_failed": False,
        "blocked_on": None,
    }
    return SimpleNamespace(**{**fields, **overrides})


def _finalize_runtime(logs: list[str], *, dry_run: bool = False) -> SimpleNamespace:
    context = SimpleNamespace(log=logs.append, agent="test-agent", model="test-model", intent_data={})
    return SimpleNamespace(
        context=context, effective_dry_run=dry_run, repo_dir="/repo", review_target=EXEC_TARGET, ensemble_size=3
    )


def _stub_finalize_collaborators(monkeypatch: pytest.MonkeyPatch, resolve: Any, mounted: bool = False) -> list[Any]:
    from sandbox_executor.flow.review import loop_finalize

    consensus_metadata: list[Any] = []

    def capture_consensus_data(_state: Any, metadata: Any) -> dict[str, Any]:
        consensus_metadata.append(metadata)
        return {}

    def ignore(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(loop_finalize, "_flush_post_loop_dispositions", lambda *_args: [])
    monkeypatch.setattr(loop_finalize, "_build_consensus_data", capture_consensus_data)
    monkeypatch.setattr(
        loop_finalize, "_post_terminal_consensus", lambda _rt, _state, _data, status: ({}, None, None, status, 0.0)
    )
    monkeypatch.setattr(loop_finalize, "review_calibration_freshness", ignore)
    monkeypatch.setattr(loop_finalize.loop_state, "_build_halt_reasons", lambda *_args: [])
    monkeypatch.setattr(loop_finalize, "_record_final_ledger_rows", ignore)
    monkeypatch.setattr(loop_finalize.ledger_commit, "_suppress_if_empty_pre_iter", ignore)
    monkeypatch.setattr(loop_finalize, "_commit_pending_ledger_rows", ignore)
    monkeypatch.setattr(loop_finalize, "gates_summary", lambda _context: {})
    monkeypatch.setattr(loop_finalize, "approval_fingerprint_of", ignore)
    monkeypatch.setattr(loop_finalize, "_build_loop_result", lambda _state, inputs: {"inputs": inputs})
    monkeypatch.setattr(loop_finalize, "_resolve_review_commit", resolve)
    monkeypatch.setattr(loop_finalize, "workspace_mounted", lambda: mounted)
    return consensus_metadata


def _unexpected_resolve(*_args: Any, **_kwargs: Any) -> str:
    raise AssertionError("the reviewed commit was resolved")


EXHAUSTED_LINE = "[Review Loop] Iteration budget (2) exhausted without consensus."


@pytest.mark.parametrize(
    ("overrides", "logged"),
    [
        ({}, True),
        ({"iteration": 3}, True),
        ({"consensus_reached": True}, False),
        ({"pr_refusal_error": "refused"}, False),
        ({"infra_error": "docker down"}, False),
        ({"iteration": 1}, False),
    ],
)
def test_finalize_logs_an_exhausted_budget_only_without_consensus_or_errors(
    monkeypatch: pytest.MonkeyPatch, overrides: dict[str, Any], logged: bool
) -> None:
    from sandbox_executor.flow.review.loop_finalize import _finalize_loop

    _stub_finalize_collaborators(monkeypatch, lambda *_args, **_kwargs: FIXED_HEAD)
    logs: list[str] = []

    _finalize_loop(_finalize_runtime(logs), _finalize_state(reviewed_head_sha=FIXED_HEAD, **overrides))

    assert (EXHAUSTED_LINE in logs) is logged


def test_finalize_uses_the_recorded_reviewed_head_without_resolving(monkeypatch: pytest.MonkeyPatch) -> None:
    from sandbox_executor.flow.review.loop_finalize import _finalize_loop

    metadata = _stub_finalize_collaborators(monkeypatch, _unexpected_resolve)

    _finalize_loop(_finalize_runtime([]), _finalize_state(reviewed_head_sha=FIXED_HEAD))

    assert metadata[0].target_commit == FIXED_HEAD


@pytest.mark.parametrize(
    ("dry_run", "mounted", "fetch"),
    [(False, False, True), (True, False, False), (False, True, False)],
)
def test_finalize_resolves_the_reviewed_commit_when_none_is_recorded(
    monkeypatch: pytest.MonkeyPatch, dry_run: bool, mounted: bool, fetch: bool
) -> None:
    from sandbox_executor.flow.review.loop_finalize import _finalize_loop

    calls: list[tuple[Any, ...]] = []

    def resolve(repo_dir: str, target: str, *, fetch: bool) -> str:
        calls.append((repo_dir, target, fetch))
        return PUSHED_HEAD

    metadata = _stub_finalize_collaborators(monkeypatch, resolve, mounted=mounted)

    _finalize_loop(_finalize_runtime([], dry_run=dry_run), _finalize_state())

    assert calls == [("/repo", EXEC_TARGET, fetch)]
    assert metadata[0].target_commit == PUSHED_HEAD


def test_finalize_keeps_head_when_the_reviewed_commit_cannot_be_resolved(monkeypatch: pytest.MonkeyPatch) -> None:
    from sandbox_executor.flow.review.loop_finalize import _finalize_loop

    def failing_resolve(*_args: Any, **_kwargs: Any) -> str:
        raise RuntimeError("no remote")

    metadata = _stub_finalize_collaborators(monkeypatch, failing_resolve)

    result = _finalize_loop(_finalize_runtime([]), _finalize_state())

    assert metadata[0].target_commit == "HEAD"
    assert result["inputs"].review_target == EXEC_TARGET
