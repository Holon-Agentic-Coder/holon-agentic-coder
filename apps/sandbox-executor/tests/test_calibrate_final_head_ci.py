"""Stage 5's final-head CI report: every outcome from fakes, with no real gh, docker, git remote or model call."""

from __future__ import annotations

import functools
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.calibrate_target_sync import sync_before_calibration
from sandbox_executor.flow.github import ci_final_head
from sandbox_executor.flow.github.ci_failure_detail import gh_detail_lookup, parse_run_id
from sandbox_executor.flow.github.ci_final_head import (
    FinalHeadSeams,
    check_final_head_ci,
    format_final_head_ci,
)
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review.approval_gates import DiffGate, record_diff_gate
from sandbox_executor.flow.review.consensus_withdrawal import WithdrawalSeams
from sandbox_executor.flow.review.main_baseline_guard import BaselineSeams, baseline_sync_refusal
from sandbox_executor.flow.review.merged_head_gate import MergedHeadSeams
from sandbox_executor.flow.review_restart import (
    _settle_deferred_head,
    calibrate_with_review_restart,
    stage5_merged_head_gate,
)
from sandbox_executor.flow.stages.calibrate import run_calibrate_stage

from tests.calibrate_scenarios import approved_at_execution_head
from tests.flow.github.fake_github import FakeGitHub
from tests.flow.sync_boundary_repos import CLEAN_TARGET_MOVE, CODE_BASE, FLOW_CODE
from tests.flow_repo_templates import flow_history_copy
from tests.ledger_conflict_repos import FLOW_BRANCH

BRANCH = "I-1-x/P-2-y/E-3-z/_"
GATE = "CI Timing Gate (Check <= 5 min)"


def _status(checks: list[dict], source: str = "github_cli") -> dict:
    failed = sum(c["bucket"] == "fail" for c in checks)
    pending = sum(c["bucket"] == "pending" for c in checks)
    return {
        "source": source,
        "total": len(checks),
        "failed": failed,
        "pending": pending,
        "all_passed": bool(checks) and not failed and not pending,
        "checks": checks,
    }


def _check(name: str, bucket: str) -> dict:
    return {"name": name, "bucket": bucket, "link": f"https://github.com/o/r/actions/runs/42/job/{name}"}


def _detail(name: str, steps: list[str] | None, seconds: float | None = 360.0) -> dict | None:
    if steps is None:
        return None
    gate = bool(steps) and all(s.startswith("CI Timing Gate") for s in steps)
    return {"name": name, "failed_steps": steps, "duration_seconds": seconds, "timing_gate": gate}


class Fakes:
    def __init__(self, *statuses: dict, steps: dict[str, list[str] | None] | None = None) -> None:
        self.statuses = list(statuses)
        self.probes = 0
        self.now = 0.0
        self.sleeps: list[float] = []
        self.steps = steps or {}

    def probe(self) -> dict:
        self.probes += 1
        return self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def seams(self, budget: float = 600.0) -> FinalHeadSeams:
        return FinalHeadSeams(
            policy=CiWaitPolicy(budget, clock=lambda: self.now, sleep=self.sleep),
            probe=self.probe,
            detail_lookup=lambda check: _detail(check["name"], self.steps.get(check["name"])),
            registration_timeout=0,
            pushed_head=lambda: None,
        )


def _ctx(tmp_path: Path, **kwargs: bool) -> FlowContext:
    return FlowContext(repo_dir=str(tmp_path), execution_branch=BRANCH, agent="a", model="m", **kwargs)


def _run(tmp_path: Path, fakes: Fakes, budget: float = 600.0, **kwargs: bool) -> dict:
    return check_final_head_ci(_ctx(tmp_path, **kwargs), str(tmp_path), BRANCH, fakes.seams(budget))


def test_all_green_is_success(tmp_path: Path) -> None:
    record = _run(tmp_path, Fakes(_status([_check("unit", "pass")])))
    assert record["state"] == "success"
    assert format_final_head_ci(record) == "final head CI: success"


def test_failing_test_job_lists_its_name(tmp_path: Path) -> None:
    fakes = Fakes(_status([_check("unit", "fail")]), steps={"unit": ["Run tests"]})
    record = _run(tmp_path, fakes)
    assert record["state"] == "failed"
    assert record["failed_checks"] == ["unit"]
    assert "unit" in format_final_head_ci(record)


def test_timing_gate_only_failure_fails_the_final_head_check(tmp_path: Path) -> None:
    fakes = Fakes(_status([_check("macos-unit", "fail")]), steps={"macos-unit": [GATE]})
    record = _run(tmp_path, fakes)
    assert record["state"] == "failed"
    assert record["failed_checks"] == ["macos-unit"]
    assert record["failed_details"][0]["timing_gate"] is True
    assert format_final_head_ci(record) == "final head CI: failed: macos-unit (CI Timing Gate, 6.0 min)"
    assert "timing gate only" not in format_final_head_ci(record)


def test_mixed_failure_is_a_test_failure(tmp_path: Path) -> None:
    fakes = Fakes(_status([_check("unit", "fail")]), steps={"unit": [GATE, "Run tests"]})
    assert _run(tmp_path, fakes)["state"] == "failed"


def test_unknown_steps_are_a_plain_failure(tmp_path: Path) -> None:
    assert _run(tmp_path, Fakes(_status([_check("unit", "fail")])))["state"] == "failed"


def test_pending_then_green_within_budget_is_success(tmp_path: Path) -> None:
    fakes = Fakes(_status([_check("unit", "pending")]), _status([_check("unit", "pass")]))
    assert _run(tmp_path, fakes)["state"] == "success"
    assert fakes.sleeps


def test_pending_past_budget_is_unknown_not_success(tmp_path: Path) -> None:
    fakes = Fakes(_status([_check("unit", "pending")]))
    record = _run(tmp_path, fakes, budget=30.0)
    assert record["state"] == "unknown"
    assert "unit" in record["reason"]
    assert record["ci_wait"]["state"] == "pending"


def test_local_tests_source_is_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fakes = Fakes(_status([_check("local_tests", "pass")], source="local_tests"))
    monkeypatch.setattr(ci_final_head, "_wait_for_ci_registration", lambda *_a, **_kw: None)
    assert _run(tmp_path, fakes)["state"] == "unknown"


def test_dry_run_and_skip_push_do_not_probe_or_wait(tmp_path: Path) -> None:
    for flag in ({"dry_run": True}, {"skip_push": True}):
        fakes = Fakes(_status([_check("unit", "pending")]))
        assert _run(tmp_path, fakes, **flag)["state"] == "skipped"
        assert fakes.probes == 0
        assert fakes.sleeps == []


def test_probe_exception_is_unknown(tmp_path: Path) -> None:
    def _boom() -> dict:
        raise RuntimeError("boom")

    fakes = Fakes(_status([]))
    fakes.probe = _boom  # type: ignore[method-assign]
    record = _run(tmp_path, fakes)
    assert record["state"] == "unknown"
    assert "boom" in record["reason"]


def test_parse_run_id_and_gh_step_lookup() -> None:
    assert parse_run_id("https://github.com/o/r/actions/runs/123/job/9") == "123"
    assert parse_run_id("https://example.com") is None
    steps = [{"name": "s", "conclusion": "success"}, {"name": "CI Timing Gate (x)", "conclusion": "failure"}]
    job = {"name": "u", "steps": steps, "startedAt": "2026-01-01T00:00:00Z", "completedAt": "2026-01-01T00:06:00Z"}
    jobs = json.dumps({"jobs": [job]})
    should_fail = False

    def _run(*_args, **_kwargs):
        if should_fail:
            raise OSError("no gh")
        return SimpleNamespace(returncode=0, stdout=jobs)

    lookup = gh_detail_lookup("/tmp", {}, _run)
    detail = lookup({"name": "u", "link": "https://x/actions/runs/7/job/1"})
    assert detail == {
        "name": "u",
        "failed_steps": ["CI Timing Gate (x)"],
        "duration_seconds": 360.0,
        "timing_gate": True,
    }
    assert lookup({"name": "u", "link": "nope"}) is None
    should_fail = True
    assert lookup({"name": "u", "link": "https://x/actions/runs/7/job/1"}) is None


def _run_stage(tmp_path: Path, record: dict, monkeypatch: pytest.MonkeyPatch) -> object:
    ctx = _ctx(tmp_path)
    ctx.target_worktree = str(tmp_path)
    report = SimpleNamespace(calibrated_branch=BRANCH + "calibrated", to_dict=lambda: {})
    ok = SimpleNamespace(returncode=0, stdout="", stderr="")
    with approved_at_execution_head(ctx), monkeypatch.context() as mp:
        mp.setattr("sandbox_executor.flow.stages.calibrate._checkout_execution_branch", lambda *_a, **_kw: None)
        mp.setattr("sandbox_executor.flow.stages.calibrate.sync_before_calibration", lambda *_a, **_kw: None)
        mp.setattr("sandbox_executor.flow.stages.calibrate.run_calibrate", lambda *_a, **_kw: report)
        mp.setattr("sandbox_executor.flow.stages.calibrate.run_git", lambda *_a, **_kw: ok)
        mp.setattr("sandbox_executor.flow.calibrate_sync.run_git", lambda *_a, **_kw: ok)
        mp.setattr("sandbox_executor.flow.stages.calibrate.check_final_head_ci", lambda *_a, **_kw: record)
        return run_calibrate_stage(ctx)


def test_stage_is_blocked_by_a_red_final_head_and_names_the_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    detail = _detail("macos-unit", [GATE])
    failed = {"state": "failed", "failed_checks": ["macos-unit"], "failed_details": [detail], "ci_wait": None}
    result = _run_stage(tmp_path, failed, monkeypatch)
    assert result.status == StageStatus.FAILED
    assert "macos-unit (CI Timing Gate, 6.0 min)" in result.error
    assert result.payload["final_head_ci"] == failed
    assert result.payload["ci_verdict"]["verdict"] == "red"


def test_stage_succeeds_on_a_green_final_head_after_the_push(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    result = _run_stage(tmp_path, {"state": "success", "failed_checks": [], "ci_wait": None}, monkeypatch)
    assert result.status == StageStatus.SUCCESS
    assert result.payload["ci_verdict"]["verdict"] == "green"


def test_stage_with_unverified_ci_is_never_reported_merge_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _run_stage(
        tmp_path, {"state": "unknown", "failed_checks": [], "reason": "pending", "ci_wait": None}, monkeypatch
    )
    report = result.payload["ci_verdict"]["report"]
    assert result.payload["ci_verdict"]["verdict"] == "unverified"
    assert "not verified" in report
    assert "Not merge-ready" in report


def _commit_check_runs(*runs: dict) -> FakeGitHub:
    stdout = "".join(json.dumps(run) + "\n" for run in runs)
    return FakeGitHub(cli=lambda args, cwd: subprocess.CompletedProcess(["gh", *args], 0, stdout, ""))


def test_stale_prior_head_checks_are_not_reported_as_success(tmp_path: Path) -> None:
    fakes = Fakes(_status([_check("hygiene", "pass")]))
    run = {"id": 1, "name": "unit", "status": "completed", "conclusion": "success", "head_sha": "new"}
    github = _commit_check_runs(run, {**run, "id": 2, "conclusion": "failure", "head_sha": "old"})
    seams = FinalHeadSeams(
        policy=CiWaitPolicy(600.0, clock=lambda: fakes.now, sleep=fakes.sleep),
        probe=fakes.probe,
        detail_lookup=lambda check: None,
        registration_timeout=60,
        pushed_head=lambda: "new",
        pr_head=lambda: "old",
        github=github,
    )
    record = check_final_head_ci(_ctx(tmp_path), str(tmp_path), BRANCH, seams)
    assert record["state"] == "success"
    assert fakes.sleeps == []
    assert fakes.probes == 0
    assert github.methods() == ["gh"]


def test_pr_head_never_matching_pushed_head_is_unknown(tmp_path: Path) -> None:
    fakes = Fakes(_status([_check("hygiene", "pass")]))
    seams = FinalHeadSeams(
        policy=CiWaitPolicy(600.0, clock=lambda: fakes.now, sleep=fakes.sleep),
        probe=fakes.probe,
        registration_timeout=20,
        pushed_head=lambda: "new",
        pr_head=lambda: "old",
        github=_commit_check_runs(),
    )
    record = check_final_head_ci(_ctx(tmp_path), str(tmp_path), BRANCH, seams)
    assert record["state"] == "unknown"
    assert "pull request head lagged the pushed head" in record["reason"]
    assert fakes.probes == 0
    assert len(fakes.sleeps) == 1


def test_failure_ends_the_wait_early_while_other_checks_are_pending(tmp_path: Path) -> None:
    fakes = Fakes(
        _status([_check("lint", "fail"), _check("unit", "pending")]),
        _status([_check("lint", "fail"), _check("unit", "fail")]),
    )
    record = _run(tmp_path, fakes)
    assert record["state"] == "failed"
    assert record["failed_checks"] == ["lint"]
    assert fakes.sleeps == []
    assert fakes.probes == 1


# --- the merged-head CI gate runs before any calibration commit is pushed --------------------------------------------

APPROVED = "a" * 40
MERGED = "b" * 40
FINAL = "c" * 40


def _approved_ctx(tmp_path: Path) -> FlowContext:
    (tmp_path / "holon-knowledge" / "ledger").mkdir(parents=True, exist_ok=True)
    ctx = _ctx(tmp_path)
    ctx.target_worktree = str(tmp_path)
    consensus = {"approved": True, "target_commit": APPROVED, "pr_number": 7}
    checks = {"checks": [{"name": "unit", "bucket": "pass", "link": "https://x/actions/runs/5/job/1"}]}
    ctx.stage_results["review"] = StageResult(
        stage=FlowStage.REVIEW,
        status=StageStatus.APPROVED,
        payload={"consensus": consensus, "posting": {"dual_posted": True}, "ci_checks": checks},
    )
    return ctx


class ScriptedMergedHead:
    def __init__(self, head: str, conclusion: str) -> None:
        self.head = head
        self.conclusion = conclusion
        self.probed: list[str] = []
        self.comments: list[str] = []
        self.events: list[str] = []
        self.publish_calls: list[tuple[tuple, dict]] = []

    def probe(self, sha: str) -> list[dict]:
        self.probed.append(sha)
        self.events.append(f"probe:{sha}")
        check = {"check_run_id": 1, "name": "unit", "status": "completed", "conclusion": self.conclusion}
        return [{**check, "run_id": "9"}]

    def publish(self, *args, **kwargs) -> bool:
        self.publish_calls.append((args, kwargs))
        self.events.append("publish")
        self.head = FINAL
        return True

    def seams(self) -> MergedHeadSeams:
        return MergedHeadSeams(
            policy=CiWaitPolicy(60.0, clock=lambda: 0.0, sleep=lambda _s: None),
            probe=self.probe,
            registration_timeout=0,
            head_reader=lambda: self.head,
            bookkeeping_move=lambda _a, _h: False,
            withdrawal=WithdrawalSeams(
                lister=lambda _pr: list(self.comments), poster=lambda _t, b: self.comments.append(b) or True
            ),
        )


def _run_gated_stage(
    tmp_path: Path, head: str, conclusion: str, monkeypatch: pytest.MonkeyPatch
) -> tuple[FlowContext, StageResult, ScriptedMergedHead]:
    ctx, ci = _approved_ctx(tmp_path), ScriptedMergedHead(head, conclusion)
    seams = ci.seams()
    report = SimpleNamespace(calibrated_branch=BRANCH + "calibrated", to_dict=lambda: {})
    ok = SimpleNamespace(returncode=0, stdout="", stderr="")
    green = {"state": "success", "failed_checks": [], "ci_wait": None}

    with monkeypatch.context() as mp:
        mp.setattr("sandbox_executor.flow.stages.calibrate._stage5_conflict_gate", lambda *_a, **_kw: None)
        mp.setattr(
            "sandbox_executor.flow.stages.calibrate.stage5_merged_head_gate",
            functools.partial(stage5_merged_head_gate, seams=seams),
        )
        mp.setattr(
            "sandbox_executor.flow.stages.calibrate._settle_deferred_head",
            functools.partial(_settle_deferred_head, seams=seams),
        )
        mp.setattr("sandbox_executor.flow.stages.calibrate._checkout_execution_branch", lambda *_a, **_kw: None)
        mp.setattr("sandbox_executor.flow.stages.calibrate.sync_before_calibration", lambda *_a, **_kw: None)
        mp.setattr("sandbox_executor.flow.stages.calibrate.run_calibrate", lambda *_a, **_kw: report)
        mp.setattr("sandbox_executor.flow.stages.calibrate.run_git", lambda *_a, **_kw: ok)
        mp.setattr("sandbox_executor.flow.calibrate_sync.run_git", lambda *_a, **_kw: ok)
        mp.setattr("sandbox_executor.flow.stages.calibrate.publish_calibration", ci.publish)
        mp.setattr("sandbox_executor.flow.stages.calibrate.check_final_head_ci", lambda *_a, **_kw: green)
        mp.setattr(
            "sandbox_executor.flow.stages.calibrate.reverify_and_report", lambda *_a, **_kw: {"verdict": "green"}
        )
        result = run_calibrate_stage(ctx)
    return ctx, result, ci


def test_an_unmerged_green_head_calibrates_as_before_without_an_extra_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, result, ci = _run_gated_stage(tmp_path, APPROVED, "failure", monkeypatch)
    assert result.status == StageStatus.SUCCESS
    assert len(ci.publish_calls) == 1
    assert ci.probed == []
    assert result.payload["merged_head_ci"]["state"] == "stage4"
    assert any(f"Stage 5 relies on Stage 4 CI for head {APPROVED}" in line for line in ctx.logs)
    assert ci.events == ["publish"]
    assert "deferred_merged_head" not in ctx.review_state


def test_a_red_final_head_after_the_calibration_push_asks_for_a_review_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, result, ci = _run_gated_stage(tmp_path, MERGED, "failure", monkeypatch)
    assert ci.events == ["publish", f"probe:{FINAL}"]
    assert MERGED not in ci.probed
    assert result.status == StageStatus.SKIPPED
    assert result.payload["review_restart"] is True
    assert result.payload["merged_head_ci"]["head_sha"] == FINAL
    assert result.payload["consensus_withdrawal"]["merged_head"] == FINAL
    assert result.payload["calibration_pushed"] is True
    assert len(ci.comments) == 1
    assert "This head carries the pushed calibration commits." in ci.comments[0]
    assert "No calibration commit was pushed for this head." not in ci.comments[0]
    assert ctx.review_iterations_done == 0

    approved_again = StageResult(stage=FlowStage.REVIEW, status=StageStatus.APPROVED)
    capped = calibrate_with_review_restart(
        ctx, lambda stage: result if stage == FlowStage.CALIBRATE else approved_again, lambda _stage, _result: None
    )
    assert capped.status == StageStatus.FAILED
    assert str(capped.error).endswith("the calibration commits are already pushed.")


def test_a_green_merged_head_is_calibrated_and_the_record_names_its_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, result, ci = _run_gated_stage(tmp_path, MERGED, "success", monkeypatch)
    assert ci.events == ["publish", f"probe:{FINAL}"]
    assert result.status == StageStatus.SUCCESS
    record = result.payload["merged_head_ci"]
    assert (record["state"], record["head_sha"]) == ("passed", FINAL)
    assert record["runs"] == [{"run_id": "9", "check_run_id": 1, "name": "unit", "conclusion": "success"}]
    assert any(FINAL in line and "unit (run 9, check run 1): success" in line for line in ctx.logs)
    waits_once = f"Stage 5 waits once for CI on final head {FINAL} (deferred merged head {MERGED})."
    assert any(waits_once in line for line in ctx.logs)


# --- an approval carried over a target merge is not a bookkeeping move ------------------------------------------------


def _carried_timing_check(tmp_path: Path, changed: list[str]) -> ci_final_head._FinalHeadCheck:
    """A final-head check whose approval of A carried over by fingerprint to the merged head B."""
    approved, merged = "a" * 40, "b" * 40
    context = FlowContext(repo_dir=str(tmp_path), execution_branch=BRANCH, agent="a", model="m")
    consensus = {
        "approved": True,
        "target_commit": approved,
        "approval_fingerprint": "pf1:" + "f" * 40,
        "carried_from": approved,
        "carried_to": merged,
    }
    context.stage_results["review"] = StageResult(
        stage=FlowStage.REVIEW, status=StageStatus.APPROVED, payload={"consensus": consensus}
    )
    seams = ci_final_head.FinalHeadSeams(pr_head=lambda: merged, changed_paths=lambda _a, _h: list(changed))
    return ci_final_head._FinalHeadCheck(context, str(tmp_path), BRANCH, seams, FakeGitHub())


def test_a_fingerprint_carried_merged_head_is_not_eligible_for_the_automatic_timing_rerun(tmp_path: Path) -> None:
    record = {"failed_checks": ["unit"], "failed_details": [{"name": "unit", "timing_gate": True}]}
    ci_status = {"checks": [{"name": "unit", "link": "https://github.com/o/r/actions/runs/77/job/1"}]}
    merged_main = ["src/from_main.py", "holon-knowledge/ledger/executions.jsonl"]

    carried = _carried_timing_check(tmp_path, merged_main)
    bookkeeping = _carried_timing_check(tmp_path, ["holon-knowledge/ledger/executions.jsonl"])

    # ci_final_head stays bookkeeping-only: a merge of main is not a bookkeeping move, even when the approval carried.
    assert ci_final_head._eligible_run_ids(carried, record, ci_status) is None
    assert ci_final_head._eligible_run_ids(bookkeeping, record, ci_status) == ["77"]  # The positive control.
    assert ci_final_head._eligible_run_ids(_carried_timing_check(tmp_path, []), record, ci_status) == [
        "77"
    ]  # Unchanged.


# --- 15-second poll ceiling, fail-early, and timing-rerun pending guard ---------------------------------------------


def test_final_head_ci_caps_poll_interval_at_15s_and_fails_early(tmp_path: Path) -> None:
    pending = _status([_check("unit", "pending")])
    passed = _status([_check("unit", "pass")])
    fakes_cap = Fakes(pending, pending, pending, passed)
    rec_cap = _run(tmp_path, fakes_cap)
    assert rec_cap["state"] == "success"
    assert fakes_cap.sleeps == [15.0, 15.0, 15.0]

    mixed = _status([_check("lint", "fail"), _check("unit", "pending")])
    both_failed = _status([_check("lint", "fail"), _check("unit", "fail")])
    fakes_initial = Fakes(mixed, both_failed)
    rec_initial = _run(tmp_path, fakes_initial)
    assert rec_initial["state"] == "failed"
    assert rec_initial["failed_checks"] == ["lint"]
    assert fakes_initial.sleeps == []
    assert fakes_initial.probes == 1

    fakes_later = Fakes(_status([_check("lint", "pending"), _check("unit", "pending")]), mixed, both_failed)
    rec_later = _run(tmp_path, fakes_later)
    assert rec_later["state"] == "failed"
    assert rec_later["failed_checks"] == ["lint"]
    assert fakes_later.sleeps == [15.0]
    assert fakes_later.probes == 2


def test_timing_gate_rerun_is_ineligible_while_sibling_checks_are_pending(tmp_path: Path) -> None:
    """Fail-early exit with a pending sibling check must not dispatch an automatic timing-gate rerun."""
    record = {"failed_checks": ["unit"], "failed_details": [{"name": "unit", "timing_gate": True}]}
    bookkeeping = _carried_timing_check(tmp_path, ["holon-knowledge/ledger/executions.jsonl"])
    pending_status = _status([_check("unit", "fail"), _check("lint", "pending")])
    settled_status = _status([_check("unit", "fail"), _check("lint", "pass")])

    assert ci_final_head._eligible_run_ids(bookkeeping, record, pending_status) is None
    assert ci_final_head._eligible_run_ids(bookkeeping, record, settled_status) == ["42"]

    dispatched: list[str] = []
    fakes = Fakes(pending_status, steps={"unit": [GATE]})
    seams = FinalHeadSeams(
        policy=CiWaitPolicy(600.0, clock=lambda: fakes.now, sleep=fakes.sleep),
        probe=fakes.probe,
        detail_lookup=lambda c: _detail(c["name"], fakes.steps.get(c["name"])),
        registration_timeout=0,
        pushed_head=lambda: None,
        pr_head=lambda: "b" * 40,
        approved_head=lambda: "a" * 40,
        changed_paths=lambda _a, _h: ["holon-knowledge/ledger/executions.jsonl"],
        rerun_dispatcher=lambda run_id: dispatched.append(run_id) or True,
    )
    out = check_final_head_ci(_ctx(tmp_path), str(tmp_path), BRANCH, seams)
    assert out["state"] == "failed"
    assert "timing_rerun" not in out
    assert dispatched == []


def _target_baseline(conclusion: str, pr_paths: tuple[str, ...] | None = None) -> BaselineSeams:
    target = [{"name": "unit", "status": "completed", "conclusion": conclusion, "run_id": "21"}]
    return BaselineSeams(
        target_head=lambda: "c" * 40,
        probe=lambda _sha: target,
        failing_paths=lambda _run_id: ("docs/clean.md",),
        changed_paths=None if pr_paths is None else lambda _target, _head: pr_paths,
    )


def _calibrate_sync_under_baseline(
    tmp_path: Path, tmp_path_factory: object, conclusion: str, monkeypatch: pytest.MonkeyPatch
) -> tuple:
    repos = flow_history_copy(tmp_path_factory, tmp_path, CODE_BASE, (CLEAN_TARGET_MOVE, FLOW_CODE))
    head, seams, gated = repos.shas[1], _target_baseline(conclusion), []
    ctx = FlowContext(
        target_worktree=str(repos.work),
        intent_data={"intent_id": "I-1", "slug": "x", "target_branch": "main"},
        execution_branch=FLOW_BRANCH,
        token_reduce=False,
    )
    record_diff_gate(ctx, DiffGate(True, head, None, "main"))

    def merged_head_gate(_context: FlowContext, *, defer_ci_wait: bool = False) -> tuple[None, dict]:
        gated.append((_rev_parse(repos.work, FLOW_BRANCH), defer_ci_wait))
        return None, {}

    with monkeypatch.context() as mp:
        mp.setattr(
            "sandbox_executor.flow.calibrate_target_sync.baseline_sync_refusal",
            lambda context, probe: baseline_sync_refusal(context, probe, seams),
        )
        mp.setattr("sandbox_executor.flow.review_restart.stage5_merged_head_gate", merged_head_gate)
        stopped = sync_before_calibration(ctx, "2026-11-24T00:00:00Z")
    return ctx, stopped, head, _rev_parse(repos.work, FLOW_BRANCH), gated


def _rev_parse(work: Path, ref: str) -> str:
    return subprocess.run(
        ["git", "rev-parse", ref], cwd=work, check=True, capture_output=True, text=True
    ).stdout.strip()


def test_a_red_target_is_not_merged_before_calibration_and_calibration_goes_on(
    tmp_path: Path, tmp_path_factory: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, stopped, head, head_after, gated = _calibrate_sync_under_baseline(
        tmp_path, tmp_path_factory, "failure", monkeypatch
    )
    assert stopped is None and head_after == head and gated == []
    assert _rev_parse(Path(ctx.target_worktree), f"origin/{FLOW_BRANCH}") == head
    assert ctx.review_state["main_baseline"]["head_sha"] == head
    assert ctx.review_state["main_baseline"]["failing_paths"] == ["docs/clean.md"]
    assert any("refused" in line and "main-baseline-failing" in line for line in ctx.logs)


def test_a_green_target_is_merged_before_calibration_as_before(
    tmp_path: Path, tmp_path_factory: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, stopped, head, head_after, gated = _calibrate_sync_under_baseline(
        tmp_path, tmp_path_factory, "success", monkeypatch
    )
    assert stopped is None and head_after != head and gated == [(head_after, True)]
    assert _rev_parse(Path(ctx.target_worktree), f"origin/{FLOW_BRANCH}") == head_after
    assert "main_baseline" not in ctx.review_state


def test_an_inherited_red_merged_head_stops_calibration_and_keeps_the_consensus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seams = _target_baseline("failure", pr_paths=("pkg/own_change.py",))
    monkeypatch.setattr("sandbox_executor.flow.review.merged_head_routing.diff_gate_holds", lambda *_a, **_kw: True)
    monkeypatch.setattr("sandbox_executor.flow.review.merged_head_routing.BaselineSeams", lambda *_a, **_kw: seams)
    ctx, result, ci = _run_gated_stage(tmp_path / "stage", MERGED, "failure", monkeypatch)
    assert result.status == StageStatus.FAILED
    assert ci.events == ["publish", f"probe:{FINAL}"]
    assert result.payload["merged_head_ci"]["blocked_on"] == "main-baseline-failing"
    assert result.payload["merged_head_ci"]["main_baseline"]["failing_paths"] == ["docs/clean.md"]
    assert "review_restart" not in result.payload and "consensus_withdrawal" not in result.payload
    assert result.payload["calibration_pushed"] is True
    assert "main-baseline-failing" in result.error and "the calibration commits are already pushed" in result.error
    assert "nothing was calibrated or pushed" not in result.error
    assert ctx.stage_results["review"].payload["consensus"]["approved"] is True

    settle_ctx, settle_ci = _approved_ctx(tmp_path / "settle"), ScriptedMergedHead(MERGED, "failure")
    gate_stopped, _ = stage5_merged_head_gate(settle_ctx, settle_ci.seams(), defer_ci_wait=True)
    assert gate_stopped is None and settle_ci.probed == []
    settle_ci.head = FINAL
    settled, _ = _settle_deferred_head(settle_ctx, settle_ci.seams(), pushed=True)
    assert settled is not None and settle_ci.probed == [FINAL]
    assert (settled.status, settled.error) == (result.status, result.error)
    assert settled.payload["merged_head_ci"] == result.payload["merged_head_ci"]


def _startup_failure_run(
    run_id: int,
    name: str,
    *,
    event: str = "pull_request",
    html_url: str | None = None,
) -> dict[str, object]:
    return {
        "id": run_id,
        "name": name,
        "event": event,
        "status": "completed",
        "conclusion": "startup_failure",
        "html_url": html_url or f"https://github.com/o/r/actions/runs/{run_id}",
    }


def _startup_failure_github(
    actions_runs_responses: list[list[dict[str, object]] | subprocess.CompletedProcess[str] | BaseException],
    *,
    check_runs: list[dict[str, object]] | None = None,
) -> tuple[FakeGitHub, list[list[str]]]:
    responses = list(actions_runs_responses)
    gh_calls: list[list[str]] = []

    def cli(args: list[str], _cwd: str) -> subprocess.CompletedProcess[str]:
        gh_calls.append(list(args))
        endpoint = next((arg for arg in args if arg.startswith("repos/")), "")
        if endpoint.endswith("/check-runs"):
            stdout = "".join(json.dumps(item) + "\n" for item in (check_runs or []))
            return subprocess.CompletedProcess(["gh", *args], 0, stdout, "")
        if "actions/runs?head_sha=" in endpoint:
            outcome = responses.pop(0) if len(responses) > 1 else (responses[0] if responses else [])
            if isinstance(outcome, BaseException):
                raise outcome
            if isinstance(outcome, subprocess.CompletedProcess):
                return outcome
            stdout = "".join(json.dumps(item) + "\n" for item in outcome)
            return subprocess.CompletedProcess(["gh", *args], 0, stdout, "")
        return subprocess.CompletedProcess(["gh", *args], 1, "", "unexpected endpoint")

    return FakeGitHub(checks=None, cli=cli), gh_calls


def test_commit_probe_detects_startup_failure_when_check_runs_empty(tmp_path: Path) -> None:
    fakes = Fakes()
    run = _startup_failure_run(901, "CI", event="push")
    github, _gh_calls = _startup_failure_github([[run]])
    observed_links: list[str] = []

    def detail_lookup(check: dict) -> dict | None:
        observed_links.append(str(check.get("link") or ""))
        return None

    seams = FinalHeadSeams(
        policy=CiWaitPolicy(600.0, clock=lambda: fakes.now, sleep=fakes.sleep),
        detail_lookup=detail_lookup,
        registration_timeout=180,
        pushed_head=lambda: "newhead1234",
        pr_head=lambda: "oldhead5678",
        github=github,
    )
    record = check_final_head_ci(_ctx(tmp_path), str(tmp_path), BRANCH, seams)
    assert record["state"] == "failed"
    assert record["failed_checks"] == ["CI"]
    assert observed_links == ["https://github.com/o/r/actions/runs/901"]
    assert fakes.sleeps == []


def test_branch_status_detects_startup_failure_before_registration_wait(tmp_path: Path) -> None:
    fakes = Fakes()
    run = _startup_failure_run(902, "Workflow Lint", event="pull_request")
    github, _gh_calls = _startup_failure_github([[run]])
    observed_links: list[str] = []

    def detail_lookup(check: dict) -> dict | None:
        observed_links.append(str(check.get("link") or ""))
        return None

    seams = FinalHeadSeams(
        policy=CiWaitPolicy(600.0, clock=lambda: fakes.now, sleep=fakes.sleep),
        detail_lookup=detail_lookup,
        registration_timeout=180,
        pushed_head=lambda: "abc1234567",
        pr_head=lambda: "abc1234567",
        github=github,
    )
    record = check_final_head_ci(_ctx(tmp_path), str(tmp_path), BRANCH, seams)
    assert record["state"] == "failed"
    assert record["failed_checks"] == ["Workflow Lint"]
    assert observed_links == ["https://github.com/o/r/actions/runs/902"]
    assert fakes.sleeps == []
    assert fakes.now == 0.0


def test_branch_status_detects_startup_failure_during_registration_poll(tmp_path: Path) -> None:
    fakes = Fakes()
    run = _startup_failure_run(903, "Core CI", event="pull_request")
    github, _gh_calls = _startup_failure_github([[], [], [run]])
    observed_links: list[str] = []

    def detail_lookup(check: dict) -> dict | None:
        observed_links.append(str(check.get("link") or ""))
        return None

    seams = FinalHeadSeams(
        policy=CiWaitPolicy(600.0, clock=lambda: fakes.now, sleep=fakes.sleep),
        detail_lookup=detail_lookup,
        registration_timeout=180,
        pushed_head=lambda: "abc1234567",
        pr_head=lambda: "abc1234567",
        github=github,
    )
    record = check_final_head_ci(_ctx(tmp_path), str(tmp_path), BRANCH, seams)
    assert record["state"] == "failed"
    assert record["failed_checks"] == ["Core CI"]
    assert observed_links == ["https://github.com/o/r/actions/runs/903"]
    assert len(fakes.sleeps) == 1
    assert fakes.now < 180.0


def test_branch_status_excludes_schedule_startup_failure(tmp_path: Path) -> None:
    fakes = Fakes()
    run = _startup_failure_run(904, "Nightly", event="schedule")
    github, _gh_calls = _startup_failure_github([[run]])
    seams = FinalHeadSeams(
        policy=CiWaitPolicy(600.0, clock=lambda: fakes.now, sleep=fakes.sleep),
        detail_lookup=lambda _check: None,
        registration_timeout=0,
        pushed_head=lambda: "abc1234567",
        pr_head=lambda: "abc1234567",
        github=github,
    )
    record = check_final_head_ci(_ctx(tmp_path), str(tmp_path), BRANCH, seams)
    assert record["state"] == "unknown"
    assert record["failed_checks"] == []


@pytest.mark.parametrize(
    "actions_runs_error",
    [
        subprocess.CompletedProcess(["gh"], 1, "", "api error"),
        OSError("gh missing"),
        subprocess.CompletedProcess(["gh"], 0, "{not-valid-json", ""),
    ],
    ids=["nonzero-exit", "os-error", "malformed-json"],
)
def test_branch_status_fails_safely_on_actions_runs_lookup_errors(
    tmp_path: Path,
    actions_runs_error: subprocess.CompletedProcess[str] | BaseException,
) -> None:
    fakes = Fakes()
    github, _gh_calls = _startup_failure_github([actions_runs_error])
    seams = FinalHeadSeams(
        policy=CiWaitPolicy(600.0, clock=lambda: fakes.now, sleep=fakes.sleep),
        detail_lookup=lambda _check: None,
        registration_timeout=0,
        pushed_head=lambda: "abc1234567",
        pr_head=lambda: "abc1234567",
        github=github,
    )
    record = check_final_head_ci(_ctx(tmp_path), str(tmp_path), BRANCH, seams)
    assert record["state"] == "unknown"
    assert record["failed_checks"] == []


def test_branch_status_skips_actions_runs_when_probe_injected_or_pushed_head_none(tmp_path: Path) -> None:
    fakes = Fakes(_status([], source="unregistered"))
    github_probe, calls_probe = _startup_failure_github([[_startup_failure_run(905, "CI")]])
    seams_probe = FinalHeadSeams(
        policy=CiWaitPolicy(600.0, clock=lambda: fakes.now, sleep=fakes.sleep),
        probe=fakes.probe,
        detail_lookup=lambda _check: None,
        registration_timeout=0,
        pushed_head=lambda: "abc1234567",
        pr_head=lambda: "abc1234567",
        github=github_probe,
    )
    record_probe = check_final_head_ci(_ctx(tmp_path), str(tmp_path), BRANCH, seams_probe)
    assert record_probe["state"] == "unknown"
    assert calls_probe == []

    github_no_sha, calls_no_sha = _startup_failure_github([[_startup_failure_run(906, "CI")]])
    seams_no_sha = FinalHeadSeams(
        policy=CiWaitPolicy(600.0, clock=lambda: fakes.now, sleep=fakes.sleep),
        detail_lookup=lambda _check: None,
        registration_timeout=0,
        pushed_head=lambda: None,
        pr_head=lambda: None,
        github=github_no_sha,
    )
    record_no_sha = check_final_head_ci(_ctx(tmp_path), str(tmp_path), BRANCH, seams_no_sha)
    assert record_no_sha["state"] == "unknown"
    assert calls_no_sha == []
