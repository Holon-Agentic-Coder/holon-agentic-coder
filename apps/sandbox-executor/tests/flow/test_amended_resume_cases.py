from __future__ import annotations

import argparse
import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.cli.commands._flow_amend import _user_authored_fields, apply_intent_amendment
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus, run_execute_stage, run_plan_stage
from sandbox_executor.flow.admission_decision import AdmissionDecision
from sandbox_executor.flow.checkpoint import load_checkpoint, save_checkpoint
from sandbox_executor.flow.github.pr_halt import is_flow_approved
from sandbox_executor.flow.pipeline_replan import _ReplanMixin
from sandbox_executor.flow.review import local_tests
from sandbox_executor.flow.stages import codemod_executor
from sandbox_executor.flow.stages.plan_amend import AMENDMENT_IN_PLACE_KEY
from sandbox_executor.flow.stages.touch_set_guard import TOUCH_SET_VIOLATION
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.naming import parse_stage_id
from sandbox_executor.plan_paths import split_plan_branch

from tests.flow.helpers import _git
from tests.flow.stage_templates import StageStart
from tests.flow.stages.test_execute_amend import _amended_and_replanned, _continue_token, _push_foreign_commit
from tests.flow.stages.test_plan_amend import LEDGER_DIR, AmendedFlow, amended_flow_from

AMENDED_GOAL = "Change the application and greet the caller by name"
AMENDED_CRITERIA = ["The application greets the caller by name"]
NOTHING_WRITTEN = "Nothing was written"
PIPELINE_REPLAN = "sandbox_executor.flow.pipeline_replan"
PASSING_TESTS = TestMeasurement(1.0, 2, 0, 0, 0, None, "")
CALIBRATION_REPORT = "_calibration.md"
CODEMOD = {"op": "replace_text", "path": "src/app.py", "old": "implemented", "new": "rewritten by the codemod"}


def _checkpoint_path(flow: AmendedFlow) -> Path:
    return flow.host.parent / "amended-checkpoint.json"


def _write_checkpoint(flow: AmendedFlow) -> dict[str, Any]:
    save_checkpoint(flow.context, str(_checkpoint_path(flow)))
    return _written_state(flow)


def _amend(flow: AmendedFlow, dry_run: bool = False, **changes: Any) -> FlowContext:
    context = load_checkpoint(str(_checkpoint_path(flow))).context
    context.dispatcher = flow.agents
    intent_file = flow.host.parent / "amended-intent.json"
    intent_file.write_text(json.dumps({**_user_authored_fields(context.intent_data), **changes}), encoding="utf-8")
    args = argparse.Namespace(intent_file=str(intent_file), amend_intent=True, dry_run=dry_run, from_stage=None)
    apply_intent_amendment(args, context, str(_checkpoint_path(flow)))
    return context


def _worktree_digest(root: Path) -> dict[str, str]:
    listed = _git(root, "ls-files", "-co", "--exclude-standard").splitlines()
    ignored = _git(root, "ls-files", "-oi", "--exclude-standard").splitlines()
    records = (path for path in ignored if path.startswith(LEDGER_DIR) or path.endswith(CALIBRATION_REPORT))
    paths = {*listed, *records}
    return {path: hashlib.sha256((root / path).read_bytes()).hexdigest() for path in paths if (root / path).is_file()}


def _written_state(flow: AmendedFlow) -> dict[str, Any]:
    refs = ("for-each-ref", "--format=%(refname) %(objectname)")
    checkpoint = _checkpoint_path(flow)
    return {
        "origin refs": _git(flow.origin, *refs),
        "local refs": _git(flow.host, *refs),
        "checkpoint": checkpoint.read_bytes() if checkpoint.exists() else b"",
        **{f"file {path}": digest for path, digest in _worktree_digest(flow.host).items()},
    }


def _written_since(before: dict[str, Any], flow: AmendedFlow) -> list[str]:
    after = _written_state(flow)
    return sorted(key for key in before.keys() | after.keys() if before.get(key) != after.get(key))


def _refusal_of(flow: AmendedFlow, **changes: Any) -> str:
    written_before = _written_state(flow)
    with pytest.raises(CliRefusal) as refusal:
        _amend(flow, **changes)
    assert NOTHING_WRITTEN in refusal.value.message
    assert _written_since(written_before, flow) == []
    return refusal.value.message


class _Replanner(_ReplanMixin):
    def __init__(self, context: FlowContext) -> None:
        self.context = context

    def _run_stage_once(self, stage: FlowStage) -> StageResult:
        return run_plan_stage(self.context) if stage is FlowStage.PLAN else run_execute_stage(self.context)

    def _record_stage(self, stage: FlowStage, result: StageResult) -> None:
        self.context.stage_results[stage.value] = result

    def save_checkpoint(self) -> str:
        return ""


def _replan_after(flow: AmendedFlow, refused: StageResult, monkeypatch: pytest.MonkeyPatch) -> StageResult:
    monkeypatch.setattr(f"{PIPELINE_REPLAN}.at_turn_boundary", lambda *_args: None)
    monkeypatch.setattr(f"{PIPELINE_REPLAN}.try_preserve_passing_widening", lambda *_args, **_kw: (False, [], None))
    return _Replanner(flow.context)._replan_after_over_budget(refused)


def _declare_codemod(flow: AmendedFlow, monkeypatch: pytest.MonkeyPatch, gate: str) -> None:
    flow.context.intent_data["codemods"] = [CODEMOD]
    monkeypatch.setattr(codemod_executor, "VERIFICATION_GATES", ((gate,), (gate,)))
    monkeypatch.setattr(local_tests, "run_measurement", lambda *_args, **_kw: PASSING_TESTS)


def _epoch_of_plan(branch: str) -> int:
    parsed = parse_stage_id(split_plan_branch(branch)[1])
    assert parsed is not None
    return parsed.epoch


def _push_goal_amendment_row(flow: AmendedFlow, amended_at: int) -> None:
    intent_branch = str(flow.context.intent_branch)
    rows = read_merged_rows_at_ref(str(flow.origin), f"refs/heads/{intent_branch}", "intents.jsonl")
    stamp = datetime.fromtimestamp(amended_at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    amended = {**rows[-1], "goal": AMENDED_GOAL, "status": "amended", "amended_at": stamp}
    _push_foreign_commit(flow, intent_branch, "intents.jsonl", amended)
    _git(flow.host, "fetch", "-q", "origin")
    flow.context.intent_data["goal"] = AMENDED_GOAL


def _over_budget() -> StageResult:
    payload = {"over_budget": True, "entropy": 12.6, "entropy_budget": 5.0}
    error = "Execute stage failed: over budget"
    return StageResult(FlowStage.EXECUTE, StageStatus.FAILED, error=error, payload=payload)


@pytest.fixture
def planned(stage_start: Callable[..., StageStart], tmp_path: Path) -> AmendedFlow:
    flow = amended_flow_from(stage_start("plan"), tmp_path)
    assert flow.revisions() == [1]
    return flow


@pytest.fixture
def executed(stage_start: Callable[..., StageStart], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AmendedFlow:
    # why: the repositories of this fixture have no GitHub, which the admission of an amended scope would ask
    monkeypatch.setattr(
        "sandbox_executor.cli.commands._flow_amend_widening.decide_admission",
        lambda *_args, **_kw: AdmissionDecision(True),
    )
    flow = amended_flow_from(stage_start("execute"), tmp_path)
    assert flow.execution_branches(flow.origin) == {flow.context.execution_branch}
    return flow


def test_case_a_over_budget_replan_revises_existing_plan_branch(
    executed: AmendedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    branch = _amended_and_replanned(executed, "goal")

    result = _replan_after(executed, _over_budget(), monkeypatch)

    assert result.status == StageStatus.SUCCESS, result.error
    plan_branch, context = executed.plan_branch, executed.context
    assert executed.agents.revised_branches == [plan_branch, plan_branch]
    assert executed.revisions() == [1, 2, 3]
    assert executed.plan_branches(executed.origin) == executed.plan_branches(executed.host) == {plan_branch}
    assert executed.execution_branches(executed.origin) == {branch}
    assert executed.executor_dispatches() == [[plan_branch, context.agent, context.model, _continue_token(branch)]]
    assert (context.plan_branch, context.execution_branch) == (plan_branch, branch)
    assert context.amendment_superseded_execution != branch


def test_case_a_touch_set_replan_continues_execution_branch_and_pr(
    executed: AmendedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    branch = _amended_and_replanned(executed, "acceptance_criteria")
    assert run_execute_stage(executed.context).status == StageStatus.SUCCESS
    violation = {TOUCH_SET_VIOLATION: ["src/other.py"], "execution_branch": branch, "replan_requested": True}
    refused = StageResult(FlowStage.EXECUTE, StageStatus.FAILED, error="outside the touch set", payload=violation)

    result = _replan_after(executed, refused, monkeypatch)

    assert result.status == StageStatus.SUCCESS, result.error
    plan_branch, context = executed.plan_branch, executed.context
    assert executed.agents.revised_branches == [plan_branch, plan_branch]
    assert executed.revisions() == [1, 2, 3]
    assert executed.plan_branches(executed.origin) == {plan_branch}
    continued = [plan_branch, context.agent, context.model, _continue_token(branch)]
    assert executed.executor_dispatches() == [continued, continued]
    assert executed.execution_branches(executed.origin) == executed.execution_branches(executed.host) == {branch}
    assert context.amendment_superseded_execution != branch


def test_case_b_codemod_continues_existing_execution_branch(
    executed: AmendedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    branch = _amended_and_replanned(executed, "goal")
    earlier_tip = _git(executed.origin, "rev-parse", branch)
    revised_plan = _git(executed.origin, "rev-parse", executed.plan_branch)
    _declare_codemod(executed, monkeypatch, "true")

    result = run_execute_stage(executed.context)

    assert result.status == StageStatus.SUCCESS, result.error
    assert executed.executor_dispatches() == []
    assert executed.execution_branches(executed.origin) == executed.execution_branches(executed.host) == {branch}
    new_tip = _git(executed.origin, "rev-parse", branch)
    assert _git(executed.origin, "rev-parse", f"{new_tip}~2") == earlier_tip
    assert _git(executed.origin, "rev-parse", f"{new_tip}~1^2") == revised_plan
    assert "rewritten by the codemod" in _git(executed.origin, "show", f"{new_tip}:src/app.py")
    assert result.payload["execution_branch"] == executed.context.execution_branch == branch


def test_case_b_failed_codemod_restores_tip_and_keeps_branch(
    executed: AmendedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    branch = _amended_and_replanned(executed, "goal")
    local_tip, origin_tip = (_git(repo, "rev-parse", branch) for repo in (executed.host, executed.origin))
    checked_out = _git(executed.host, "rev-parse", "--abbrev-ref", "HEAD")
    _declare_codemod(executed, monkeypatch, "false")

    result = run_execute_stage(executed.context)

    assert result.status == StageStatus.FAILED
    assert executed.execution_branches(executed.host) == executed.execution_branches(executed.origin) == {branch}
    assert (_git(executed.host, "rev-parse", branch), _git(executed.origin, "rev-parse", branch)) == (
        local_tip,
        origin_tip,
    )
    assert _git(executed.host, "rev-parse", "--abbrev-ref", "HEAD") == checked_out
    assert _git(executed.host, "status", "--porcelain", "--untracked-files=no") == ""


def test_case_d_local_only_plan_branch_refused_names_branch(executed: AmendedFlow) -> None:
    _write_checkpoint(executed)
    _git(executed.origin, "update-ref", "-d", f"refs/heads/{executed.plan_branch}")
    _git(executed.host, "update-ref", "-d", f"refs/remotes/origin/{executed.plan_branch}")

    message = _refusal_of(executed, goal=AMENDED_GOAL)

    assert f"plan branch '{executed.plan_branch}' recorded in the checkpoint exists only locally" in message


def test_case_f_missing_plan_branch_refused_names_branch(executed: AmendedFlow) -> None:
    missing = f"{executed.intent_prefix}/P-1797000000-CLA-CO5.5/_"
    executed.context.plan_branch = missing
    _write_checkpoint(executed)

    message = _refusal_of(executed, acceptance_criteria=AMENDED_CRITERIA)

    assert f"plan branch '{missing}' recorded in the checkpoint exists neither on origin nor locally" in message


def test_case_f_stage2_never_adopts_older_plan_branch(planned: AmendedFlow) -> None:
    older = planned.plan_branch
    _push_goal_amendment_row(planned, _epoch_of_plan(older) + 30)
    planned.context.plan_branch = None
    planned.agents.clock_offset = 60

    result = run_plan_stage(planned.context)

    assert result.status == StageStatus.SUCCESS, result.error
    context = planned.context
    assert planned.planner_dispatches() == [[context.intent_branch, context.agent, context.model]]
    assert context.plan_branch != older
    assert planned.plan_branches(planned.origin) == {older, context.plan_branch}
    assert f"plan branch '{older}' predates the amendment of goal and is not adopted" in planned.stage_2_log

    resumed = run_plan_stage(planned.context)

    assert resumed.status == StageStatus.SUCCESS, resumed.error
    assert len(planned.planner_dispatches()) == 1
    assert resumed.payload["plan_branch"] == context.plan_branch


def test_case_f_in_place_flow_without_its_plan_branch_never_adopts(
    planned: AmendedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    planned.amend("goal")
    _unpublish_plan_branch(planned, monkeypatch)

    def refused_adoption(*_args: Any) -> tuple[str, str | None]:
        raise AssertionError("Stage 2 must not adopt a plan for an amendment applied in place")

    monkeypatch.setattr("sandbox_executor.flow.stages.plan.adopt_existing_plan", refused_adoption)

    result = run_plan_stage(planned.context)

    assert result.status == StageStatus.FAILED
    assert f"origin no longer holds the plan branch '{planned.plan_branch}'" in str(result.error)
    assert planned.planner_dispatches() == []


def test_scope_only_amendment_unchanged(executed: AmendedFlow) -> None:
    _write_checkpoint(executed)
    origin_heads = executed.heads(executed.origin)
    widened = [*executed.context.intent_data.get("scope", []), "src/extra.py"]

    context = _amend(executed, scope=widened)

    assert AMENDMENT_IN_PLACE_KEY not in context.intent_data
    assert AMENDMENT_IN_PLACE_KEY not in load_checkpoint(str(_checkpoint_path(executed))).context.intent_data
    plan_branch = executed.plan_branch
    assert executed.heads(executed.origin)[plan_branch] == origin_heads[plan_branch]
    assert set(executed.heads(executed.origin)) == set(origin_heads)


def test_an_approval_of_the_earlier_intent_is_withdrawn_by_the_amendment(executed: AmendedFlow) -> None:
    approved = {"consensus": {"approved": True, "target_commit": "a" * 40}}
    executed.context.stage_results["review"] = StageResult(FlowStage.REVIEW, StageStatus.APPROVED, payload=approved)
    executed.context.review_state = {"delta": {"last_reviewed_head": "a" * 40}}
    _write_checkpoint(executed)
    assert is_flow_approved(executed.context)

    amended = _amend(executed, goal=AMENDED_GOAL)

    assert not is_flow_approved(amended) and amended.review_state["delta"]["last_reviewed_head"] == ""
    assert not is_flow_approved(load_checkpoint(str(_checkpoint_path(executed))).context)


def test_resume_without_amendment_unchanged(executed: AmendedFlow) -> None:
    written_before = _write_checkpoint(executed)

    context = _amend(executed)

    assert context.intent_amended is False
    assert _written_since(written_before, executed) == []


def test_old_checkpoint_without_in_place_record_loads(planned: AmendedFlow) -> None:
    _write_checkpoint(planned)
    saved = json.loads(_checkpoint_path(planned).read_text(encoding="utf-8"))
    saved["context"].pop("amendment_superseded_execution", None)
    saved["context"]["intent_data"].pop(AMENDMENT_IN_PLACE_KEY, None)
    _checkpoint_path(planned).write_text(json.dumps(saved), encoding="utf-8")
    heads = planned.heads(planned.origin)

    context = load_checkpoint(str(_checkpoint_path(planned))).context
    context.dispatcher = planned.agents
    result = run_plan_stage(context)

    assert result.status == StageStatus.SUCCESS, result.error
    assert planned.planner_dispatches() == []
    assert result.payload["plan_branch"] == planned.plan_branch
    assert planned.heads(planned.origin) == heads


def _unpublish_plan_branch(flow: AmendedFlow, _monkeypatch: pytest.MonkeyPatch) -> None:
    _git(flow.origin, "update-ref", "-d", f"refs/heads/{flow.plan_branch}")
    _git(flow.host, "update-ref", "-d", f"refs/remotes/origin/{flow.plan_branch}")
