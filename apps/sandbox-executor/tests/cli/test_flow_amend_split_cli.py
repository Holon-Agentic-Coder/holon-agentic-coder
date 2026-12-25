from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.cli import main
from sandbox_executor.cli.commands._flow_amend_record import record_amendment_row
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.checkpoint import load_checkpoint
from sandbox_executor.flow.checkpoint_discovery import _checkpoint_names, get_default_checkpoint_path
from sandbox_executor.flow.child_progress import FAILED, MERGED, PENDING, PROGRESS_KEY, REVIEW_DONE
from sandbox_executor.flow.github.merge import MergeResult
from sandbox_executor.flow.pipeline import PipelineEngine
from sandbox_executor.flow.stages.split_amendment import _decomposition_payload
from sandbox_executor.ledger.merged import read_merged_rows_at_ref

from tests.cli import test_flow_amend_in_place as in_place
from tests.cli.test_flow_amend_in_place import InPlaceRepos, repos
from tests.flow.decomposition_fakes import UNSYNCED_GATE, child_branch, publish_child
from tests.flow.test_amended_split_resume import AMENDED_CONSTRAINTS, HALTED_CHILD, approved_child_results, split
from tests.process_helpers import checked_git

__all__ = ["repos", "split"]

PIPELINE, CHILDREN = "sandbox_executor.flow.pipeline", "sandbox_executor.flow.stages.children"
PARENT, EXECUTE = "amend-in-place", FlowStage.EXECUTE
GRANDCHILD = child_branch(HALTED_CHILD, 1797598001)
FAKED_STAGES = (FlowStage.INTENT, FlowStage.PLAN, FlowStage.REVIEW, FlowStage.CALIBRATE)
SLUGS = ("merged-child", "halted-child", "pending-child")
REREVIEWED_GRANDCHILD = "'grandchild' finished its review before the amendment and is reviewed again"
REREVIEWED = "'halted-child' finished its review before the amendment and is reviewed again with the amended text"
FINAL_CORRECTION = "already merged are neither run again nor rewritten; what the amendment changes for their work"
AMENDED_TEXTS = [in_place._AMENDED_GOAL, *AMENDED_CONSTRAINTS, *in_place._AMENDED_CRITERIA]
AMENDED_FIELDS = {"goal": in_place._AMENDED_GOAL, "constraints": AMENDED_CONSTRAINTS}
AMENDED_FIELDS["acceptance_criteria"] = in_place._AMENDED_CRITERIA


@dataclass
class RoleAgents:
    calls: list[tuple[str, str, str]] = field(default_factory=list)

    def stage(self, stage: FlowStage) -> Callable[[PipelineEngine], StageResult]:
        def run(engine: PipelineEngine) -> StageResult:
            intent = engine.context.intent_data
            prompt = json.dumps([intent.get(name) for name in AMENDED_FIELDS])
            self.calls.append((str(intent.get("slug")), stage.value, prompt))
            done = StageResult(stage, StageStatus.SUCCESS)
            return approved_child_results()["review"] if stage == FlowStage.REVIEW else done

        return run

    def execute(self, real: Callable[[PipelineEngine], StageResult]) -> Callable[[PipelineEngine], StageResult]:
        def run(engine: PipelineEngine) -> StageResult:
            if _decomposition_payload(engine.context) is not None:
                self.calls.append((str(engine.context.intent_data.get("slug")), "children", ""))
                return real(engine)
            return self.stage(FlowStage.EXECUTE)(engine)

        return run

    def stages_of(self, slug: str) -> list[str]:
        return [stage for who, stage, _ in self.calls if who == slug]


def _stop_before_the_save(*_args: Any, **_kwargs: Any) -> None:
    raise OSError("the run stopped before the checkpoint save")


def _record_calibration(_context: Any, run_once: Any, record: Any) -> StageResult:
    result = run_once(FlowStage.CALIBRATE)
    record(FlowStage.CALIBRATE, result)
    return result


@pytest.fixture
def agents(monkeypatch: pytest.MonkeyPatch) -> RoleAgents:
    fakes = RoleAgents()
    for stage in FAKED_STAGES:
        monkeypatch.setitem(PipelineEngine.STAGE_HANDLERS, stage, fakes.stage(stage))
    real_execute = PipelineEngine.STAGE_HANDLERS[FlowStage.EXECUTE]
    monkeypatch.setitem(PipelineEngine.STAGE_HANDLERS, FlowStage.EXECUTE, fakes.execute(real_execute))
    seams = ("pre_run_guard_error", "_resume_context_error", "at_stage_boundary", "validate_stage_ledger")
    for name in (*seams, "_back_up_uncommitted_worktree_edits"):
        monkeypatch.setattr(f"{PIPELINE}.{name}", lambda *_a, **_k: None)
    monkeypatch.setattr(f"{PIPELINE}.rerun_calibration", lambda _context, result, _run: result)
    monkeypatch.setattr(f"{PIPELINE}.calibrate_with_review_restart", _record_calibration)
    monkeypatch.setattr(f"{PIPELINE}.finish_flow", lambda *_a, **_k: SimpleNamespace(blocked=False, clean=True))
    for name in ("at_turn_boundary", "check_child_plan_base_ci", "_fetch_refspecs_error"):
        monkeypatch.setattr(f"{CHILDREN}.{name}", lambda *_a, **_k: None)
    monkeypatch.setattr(f"{CHILDREN}.reconcile_with_origin", lambda *_a, **_k: [])
    monkeypatch.setattr(f"{CHILDREN}._sync_and_retest_child", lambda *_a, **_k: UNSYNCED_GATE)
    monkeypatch.setattr(f"{CHILDREN}.merge_child_pr", lambda *_a, **_k: MergeResult(True, "m1"))
    integrated = lambda _c, _s, payload: StageResult(EXECUTE, StageStatus.SUCCESS, payload=payload)  # noqa: E731
    monkeypatch.setattr(f"{CHILDREN}.integrate_children", integrated)
    monkeypatch.setattr("sandbox_executor.cli.commands.flow.pr_watch_scope", lambda *_a, **_k: nullcontext())
    monkeypatch.setattr("sandbox_executor.cli.commands.flow.apply_terminal_gate", lambda _c, code, _r: code)
    monkeypatch.setattr("sandbox_executor.cli.preflight_gate", lambda *_a, **_k: None)
    monkeypatch.setenv("HOLON_AGENT", "claude-agent")
    monkeypatch.setenv("HOLON_MODEL", "claude-opus-5-5")
    return fakes


@dataclass(frozen=True)
class Shape:
    statuses: tuple[str, str, str]
    stage: str
    child: str | None = None
    flags: tuple[str, ...] = ()


SHAPES = {
    "completed-parent-all-merged": Shape((MERGED, MERGED, MERGED), "completed"),
    "parent-in-review": Shape((MERGED, MERGED, MERGED), "review"),
    "child-halted-in-stage-3": Shape((MERGED, FAILED, PENDING), "execute", "execute", ("--from-stage", "plan")),
    "child-halted-in-stage-4": Shape((MERGED, REVIEW_DONE, PENDING), "execute", "completed"),
    "no-child-run-yet": Shape((PENDING, PENDING, PENDING), "execute", None, ("--from-stage", "execute")),
    "split-child": Shape((MERGED, FAILED, PENDING), "execute", "split"),
    "split-child-with-reviewed-grandchild": Shape((MERGED, FAILED, PENDING), "execute", "split-reviewed"),
}


def _child_checkpoint(flow: InPlaceRepos, text: str | None = None, branch: str = HALTED_CHILD) -> Path:
    path = Path(get_default_checkpoint_path(str(flow.host), branch.removesuffix("/_")))
    if text is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return path


def _write_grandchild_checkpoint(flow: InPlaceRepos) -> None:
    publish_child(flow.host, GRANDCHILD, HALTED_CHILD, "grandchild", "Add the tokens")
    checked_git(flow.host, "checkout", "-q", in_place._EXECUTION_BRANCH)
    grandchild = FlowContext(target_worktree=str(flow.host), intent_data={"slug": "grandchild", "goal": "Tokens"})
    grandchild.intent_branch = grandchild.plan_branch = GRANDCHILD
    grandchild.stage_results[FlowStage.REVIEW.value] = approved_child_results()["review"]
    _child_checkpoint(flow, json.dumps({"context": grandchild.to_dict(), "current_stage": "completed"}), GRANDCHILD)


def _write_child_checkpoint(flow: InPlaceRepos, kind: str) -> None:
    child = FlowContext(target_worktree=str(flow.host), intent_data={"slug": "halted-child", "goal": "Add the lexer"})
    child.intent_branch = child.plan_branch = HALTED_CHILD
    child.stage_results[FlowStage.PLAN.value] = StageResult(FlowStage.PLAN, StageStatus.SUCCESS)
    if kind.startswith("split"):
        status = REVIEW_DONE if kind == "split-reviewed" else PENDING
        grandchild = {"index": 1, "slug": "grandchild", "intent_branch": GRANDCHILD, "status": status}
        payload = {"decomposed": True, "plan_branch": HALTED_CHILD, PROGRESS_KEY: [grandchild]}
        payload["sub_intents"] = [{"slug": "grandchild", "goal": "Add the tokens"}]
        child.stage_results[FlowStage.EXECUTE.value] = StageResult(EXECUTE, StageStatus.FAILED, payload=payload)
    if kind == "split-reviewed":
        _write_grandchild_checkpoint(flow)
    stage = FlowStage.EXECUTE.value if kind.startswith("split") else kind
    _child_checkpoint(flow, json.dumps({"context": child.to_dict(), "current_stage": stage}))


def _shape(flow: InPlaceRepos, shape: Shape) -> Path:
    context = flow.checkpoint_context()
    payload = context.stage_results[FlowStage.EXECUTE.value].payload
    for entry, status in zip(payload[PROGRESS_KEY], shape.statuses, strict=True):
        entry["status"] = status
        entry["pr_number"] = 9 if status in (MERGED, REVIEW_DONE) else None
    status = StageStatus.SUCCESS if all(status == MERGED for status in shape.statuses) else StageStatus.FAILED
    context.stage_results[FlowStage.EXECUTE.value] = StageResult(EXECUTE, status, payload=payload)
    if shape.stage in ("review", "completed"):
        context.stage_results[FlowStage.REVIEW.value] = approved_child_results()["review"]
    if shape.child is not None:
        _write_child_checkpoint(flow, shape.child)
    checkpoint = flow.checkpoint
    if "execute" in shape.flags:
        checkpoint = Path(get_default_checkpoint_path(str(flow.host), _checkpoint_names(in_place._user_fields())[1]))
    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    checkpoint.write_text(json.dumps({"context": context.to_dict(), "current_stage": shape.stage}), encoding="utf-8")
    return checkpoint


def _flow(monkeypatch: pytest.MonkeyPatch, flow: InPlaceRepos, *flags: str, **fields: Any) -> int:
    flow.intent_file.write_text(json.dumps(in_place._amended(**{**AMENDED_FIELDS, **fields})), encoding="utf-8")
    run_logs = ["--flow-log-dir", str(flow.host.parent / "run-logs")]
    monkeypatch.setattr(sys, "argv", ["holon", *run_logs, "flow", str(flow.intent_file), "--amend-intent", *flags])
    with pytest.raises(SystemExit) as exited:
        main()
    return int(exited.value.code)


def _amended_rows(flow: InPlaceRepos, branch: str) -> list[dict[str, Any]]:
    rows = read_merged_rows_at_ref(str(flow.origin), f"refs/heads/{branch}", "intents.jsonl")
    return [row for row in rows if row.get("status") == "amended"]


def _written(flow: InPlaceRepos) -> tuple[Any, ...]:
    files = [path for path in [*(flow.host / "holon-knowledge").rglob("*"), _child_checkpoint(flow)] if path.is_file()]
    return *flow.written_state(), {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in files}


@pytest.mark.parametrize("name", list(SHAPES))
def test_an_amended_split_flow_continues_through_the_command_line(
    split: InPlaceRepos, agents: RoleAgents, monkeypatch: pytest.MonkeyPatch, caplog: Any, name: str
) -> None:
    shape = SHAPES[name]
    checkpoint = _shape(split, shape)
    branches_before = checked_git(split.origin, "for-each-ref", "--format=%(refname)")
    flags = ["--checkpoint", str(checkpoint), *shape.flags]
    if "execute" in shape.flags:
        flags = [*shape.flags, "--target-worktree", str(split.host)]
    code = _flow(monkeypatch, split, *flags)
    assert code == 0, caplog.text
    unfinished = [slug for slug, status in zip(SLUGS, shape.statuses, strict=True) if status != MERGED]
    assert agents.stages_of(PARENT) == ["children"] * bool(unfinished) + ["review", "calibrate"]
    parent_review = agents.calls.index(next(call for call in agents.calls if call[:2] == (PARENT, "review")))
    assert all(agents.stages_of(slug) for slug in unfinished)
    assert all(who == PARENT or index < parent_review for index, (who, _, _) in enumerate(agents.calls))
    assert all(text in prompt for _, stage, prompt in agents.calls if stage != "children" for text in AMENDED_TEXTS)
    if shape.child == "split":
        assert agents.stages_of("grandchild")[0] == "intent"
    if shape.child == "split-reviewed":
        assert agents.stages_of("halted-child")[0] == "children"
        assert agents.stages_of("grandchild")[0] == "review"
        assert REREVIEWED_GRANDCHILD in caplog.text
    if shape.child == "completed":
        assert agents.stages_of("halted-child")[0] == "review"
    assert checked_git(split.origin, "for-each-ref", "--format=%(refname)") == branches_before
    for branch in (in_place._INTENT_BRANCH, in_place._EXECUTION_BRANCH):
        assert [("amended_split_flow" in row) for row in _amended_rows(split, branch)] == [True]
    assert len(_amended_rows(split, HALTED_CHILD)) == (1 if shape.child else 0)
    assert _amended_rows(split, in_place._PLAN_BRANCH) == []
    logs = "\n".join(load_checkpoint(str(checkpoint)).context.logs)
    assert (REVIEW_DONE in shape.statuses, MERGED in shape.statuses) == (REREVIEWED in logs, FINAL_CORRECTION in logs)


def _refuse_the_grandchild_row(context: FlowContext, row: dict[str, Any]) -> None:
    if context.intent_branch == GRANDCHILD:
        raise CliRefusal("Error: the push of the grandchild amendment row was refused.")
    record_amendment_row(context, row)


STOPS = {
    "child-halted-in-stage-3": ("save_checkpoint", _stop_before_the_save),
    "split-child-with-reviewed-grandchild": ("record_amendment_row", _refuse_the_grandchild_row),
}


@pytest.mark.parametrize("name", list(STOPS))
def test_a_stop_before_the_checkpoint_save_records_no_row_twice_and_keeps_every_review_done_sub_intent(
    split: InPlaceRepos, agents: RoleAgents, monkeypatch: pytest.MonkeyPatch, caplog: Any, name: str
) -> None:
    checkpoint, (seam, stop) = _shape(split, SHAPES[name]), STOPS[name]
    with monkeypatch.context() as stopped:
        stopped.setattr(f"sandbox_executor.cli.commands._flow_amend.{seam}", stop)
        assert _flow(monkeypatch, split, "--checkpoint", str(checkpoint)) == 1
    assert agents.calls == []
    caplog.clear()
    assert _flow(monkeypatch, split, "--checkpoint", str(checkpoint)) == 0
    branches = (in_place._INTENT_BRANCH, in_place._EXECUTION_BRANCH, HALTED_CHILD)
    assert [len(_amended_rows(split, branch)) for branch in branches] == [1, 1, 1]
    assert agents.stages_of(PARENT) == ["children", "review", "calibrate"]
    if name.startswith("split"):
        assert agents.stages_of("grandchild")[0] == "review"
        assert REREVIEWED_GRANDCHILD in caplog.text


DRY_RUNS = {
    "completed-parent-all-merged": ("no sub-intent would be reviewed again", "review"),
    "child-halted-in-stage-4": ("sub-intent(s) halted-child would be reviewed again", "execute"),
    "split-child-with-reviewed-grandchild": ("no sub-intent would be reviewed again", "execute"),
}


@pytest.mark.parametrize("name", list(DRY_RUNS))
def test_a_dry_run_reports_the_decision_and_leaves_every_file_byte_for_byte(
    split: InPlaceRepos, agents: RoleAgents, monkeypatch: pytest.MonkeyPatch, capsys: Any, name: str
) -> None:
    checkpoint, (reviewed_again, stage) = _shape(split, SHAPES[name]), DRY_RUNS[name]
    monkeypatch.chdir(split.host)
    files_before = in_place.every_file(split.host, split.origin, checkpoint)
    code = _flow(monkeypatch, split, "--checkpoint", str(checkpoint), "--dry-run")
    files_after = in_place.every_file(split.host, split.origin, checkpoint)
    assert files_after == files_before
    report = capsys.readouterr().err
    assert (code, agents.calls) == (0, []), report
    assert "field(s) goal, acceptance_criteria, constraints would be amended" in report
    assert reviewed_again in report and f"would start at stage '{stage}'" in report
    if "grandchild" in name:
        assert REREVIEWED_GRANDCHILD in report


def test_a_second_amendment_replaces_the_first_in_every_prompt(
    split: InPlaceRepos, agents: RoleAgents, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkpoint = _shape(split, SHAPES["child-halted-in-stage-3"])
    with monkeypatch.context() as first:
        first.setattr("sandbox_executor.cli.run_flow_pipeline", lambda **_kwargs: {})
        _flow(monkeypatch, split, "--checkpoint", str(checkpoint), goal="An earlier amended goal")

    assert _flow(monkeypatch, split, "--checkpoint", str(checkpoint)) == 0

    assert agents.calls
    assert all("An earlier amended goal" not in prompt for *_, prompt in agents.calls)
    assert all(text in prompt for _, stage, prompt in agents.calls if stage != "children" for text in AMENDED_TEXTS)


def _sub_intent_flow(_flow: InPlaceRepos, context: FlowContext) -> None:
    context.intent_data["parent_intent_id"] = "I-1-parent"


def _unpublished_plan_branch(_flow: InPlaceRepos, context: FlowContext) -> None:
    missing = in_place._PLAN_BRANCH.replace("P-1797595056", "P-1797595057")
    context.plan_branch = missing
    context.stage_results[FlowStage.EXECUTE.value].payload["plan_branch"] = missing


def _unpushed_child_commit(flow: InPlaceRepos, _context: FlowContext) -> None:
    checked_git(flow.host, "checkout", "-q", HALTED_CHILD)
    (flow.host / "src" / "lexer.py").write_text("lex = 1\n", encoding="utf-8")
    checked_git(flow.host, "add", "-A")
    checked_git(flow.host, "commit", "-qm", "child work origin does not have")
    checked_git(flow.host, "checkout", "-q", in_place._EXECUTION_BRANCH)


UNCHANGED_GOAL = {name: in_place._user_fields()[name] for name in ("goal", "acceptance_criteria")}
REFUSALS = {
    "narrowing": (lambda *_: None, {"scope": ["src/app.py"]}, "narrows the scope"),
    "sub-intent": (_sub_intent_flow, UNCHANGED_GOAL, "field(s) constraints of the sub-intent flow"),
    "plan-branch": (_unpublished_plan_branch, {}, "exists neither on origin nor locally"),
    "child-checkpoint": (lambda flow, _: _child_checkpoint(flow, "not json"), {}, "of sub-intent 'halted-child'"),
    "unpushed-child-work": (_unpushed_child_commit, {}, "holds work origin does not have"),
    "uncommitted-child-work": (lambda flow, _: (flow.host / "src" / "app.py").write_text("e"), {}, "uncommitted work"),
}


@pytest.mark.parametrize("case", [(name, mode) for name in REFUSALS for mode in ("real", "--dry-run")], ids=str)
def test_every_refusal_precedes_the_first_write(
    split: InPlaceRepos, agents: RoleAgents, monkeypatch: pytest.MonkeyPatch, capsys: Any, case: tuple[str, str]
) -> None:
    prepare, changes, named = REFUSALS[case[0]]
    dry_run = [case[1]] if case[1] == "--dry-run" else []
    context = split.checkpoint_context()
    prepare(split, context)
    split.write_checkpoint(context)
    written_before = _written(split)
    code = _flow(monkeypatch, split, "--checkpoint", str(split.checkpoint), *dry_run, **changes)
    assert (code, agents.calls) == (1, [])
    assert named in capsys.readouterr().err
    assert _written(split) == written_before
