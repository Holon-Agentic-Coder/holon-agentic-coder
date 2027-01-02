from __future__ import annotations

import json
import os
import sys
from collections import namedtuple
from contextlib import chdir
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.cli import main
from sandbox_executor.cli.commands._flow_amend_record import record_amendment_row
from sandbox_executor.ensemble_size import DEFAULT_ENSEMBLE_SIZE
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.checkpoint import load_checkpoint, save_checkpoint
from sandbox_executor.flow.child_progress import FAILED, MERGED, PENDING, PROGRESS_KEY, REVIEW_DONE
from sandbox_executor.flow.github.merge import MergeResult
from sandbox_executor.flow.pipeline import PipelineEngine
from sandbox_executor.flow.stages.split_amendment import _child_checkpoint_path, _decomposition_payload
from sandbox_executor.git import run_git
from sandbox_executor.ledger.merged import read_merged_rows_at_ref
from sandbox_executor.review_intent_section import INTENT_SECTION_HEADING, intent_section_of

from tests.cli import test_flow_amend_in_place as in_place
from tests.cli.test_flow_amend_in_place import InPlaceRepos, repos
from tests.flow.decomposition_fakes import AGENT, MODEL
from tests.flow.test_amended_split_resume import (
    AMENDED_CONSTRAINTS,
    GRANDCHILD,
    HALTED_CHILD,
    _default_checkpoint,
    _publish_execution,
    _write_default_checkpoint,
    approved_child_results,
    split,
)
from tests.process_helpers import checked_git
from tests.test_resolver_prompt_delivery import RECORDER_SOURCE, stubbed_credentials

__all__ = ["repos", "split", "stubbed_credentials"]

PARENT, EXECUTE, REVIEWERS = "amend-in-place", FlowStage.EXECUTE, DEFAULT_ENSEMBLE_SIZE
FAKED_STAGES = (FlowStage.INTENT, FlowStage.PLAN, EXECUTE, FlowStage.CALIBRATE)
REAL_EXECUTE = PipelineEngine.STAGE_HANDLERS[EXECUTE]
AGENT_SOURCE = """#!{python}
import fcntl, re, sys
sys.argv[1:1] = [{records!r}, "0", "[]"]
fcntl.flock(lock := open({records!r} + "/lock", "w"), fcntl.LOCK_EX)
{recorder}
report = Path(re.search(rb"`(tmp/review/[^`]*report.md)`", prompt).group(1).decode())
with (record_dir / "calls").open("a") as calls:
    calls.write(f"agent {{report}}\\n")
report.parent.mkdir(parents=True, exist_ok=True)
verdict = '{{"verdict": "APPROVED", "critical": 0, "important": 0, "nit": 0, "findings": []}}'
report.write_text(f"No findings.\\n<!-- holon-review-trailer -->\\n{{verdict}}\\n<!-- /holon-review-trailer -->\\n")
"""
GH_SOURCE = """#!{python}
import json, subprocess, sys
from pathlib import Path
calls, args = Path({records!r}) / "calls", sys.argv[1:]
with calls.open("a") as log:
    log.write("gh " + " ".join(args[:4]) + "\\n")
head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
number = int(args[2]) if args[2].isdigit() else sum(args[2].encode())
view = dict(number=number, state="OPEN", mergeable="MERGEABLE", mergeStateStatus="CLEAN", comments=[], headRefOid=head)
view["isDraft"] = f"gh pr ready {{number}}" not in calls.read_text()
check = dict(bucket="pass", name="test", state="SUCCESS", link="https://github.com/o/r/actions/runs/1/job/1")
print(json.dumps([check] if args[1] == "checks" else view) if "--json" in args else "https://github.com/o/r/pull/7")
"""
REAL_GH_SOURCE = """#!{python}
import json, subprocess, sys
from pathlib import Path
records, args = Path({records!r}), sys.argv[1:]
calls = records / "calls"
seen = calls.read_text(encoding="utf-8") if calls.exists() else ""
with calls.open("a", encoding="utf-8") as log:
    log.write("gh " + " ".join(args[:4]) + "\\n")
pending_file = records / "pending_ledger_row.json"
if pending_file.exists() and "gh pr review" in seen and args[:2] == ["pr", "view"]:
    ledger = Path.cwd() / "holon-knowledge/ledger/executions.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write(pending_file.read_text(encoding="utf-8"))
    pending_file.unlink()
head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
if args[:1] == ["api"]:
    print("[]")
    raise SystemExit(0)
if args[:2] == ["repo", "view"]:
    print(json.dumps({{"nameWithOwner": "o/r"}}))
    raise SystemExit(0)
if args[:2] == ["pr", "list"]:
    print(json.dumps([{{"number": 7, "headRefOid": head, "state": "OPEN", "url": "https://github.com/o/r/pull/7"}}]))
    raise SystemExit(0)
number = int(args[2]) if len(args) > 2 and args[2].isdigit() else 7
view = dict(
    number=number,
    state="OPEN",
    mergeable="MERGEABLE",
    mergeStateStatus="CLEAN",
    comments=[],
    headRefOid=head,
    url=f"https://github.com/o/r/pull/{{number}}",
)
view["isDraft"] = f"gh pr ready {{number}}" not in calls.read_text(encoding="utf-8")
check = dict(bucket="pass", name="test", state="SUCCESS", link="https://github.com/o/r/actions/runs/1/job/1")
print(json.dumps([check] if len(args) > 1 and args[1] == "checks" else view) if "--json" in args else view["url"])
"""
NPX_SOURCE = """#!{python}
import sys
from pathlib import Path
args = sys.argv[1:]
if not any(arg.startswith("prettier") for arg in args):
    raise SystemExit(1)
target = Path(args[-1])
text = target.read_text(encoding="utf-8")
clean = "\\n".join(line.rstrip() for line in text.split("\\n"))
if "--write" in args:
    target.write_text(clean, encoding="utf-8")
    raise SystemExit(0)
raise SystemExit(0 if clean == text else 1)
"""
MERGE, RUN = "merged a sub-intent\n", "agent tmp/review/"
REFS = ("for-each-ref", "--format=%(refname)")
REREVIEWED_GRANDCHILD = "'grandchild' finished its review before the amendment and is reviewed again"
REREVIEWED = "'halted-child' finished its review before the amendment and is reviewed again with the amended text"
EARLIER_GOAL = "An earlier amended goal; code is self-explaining."
FINAL_CORRECTION = "already merged are neither run again nor rewritten; what the amendment changes for their work"
AMENDED_TEXTS = [in_place._AMENDED_GOAL, *AMENDED_CONSTRAINTS, *in_place._AMENDED_CRITERIA]
AMENDED_FIELDS = {"goal": in_place._AMENDED_GOAL, "constraints": AMENDED_CONSTRAINTS}
AMENDED_FIELDS["acceptance_criteria"] = in_place._AMENDED_CRITERIA


@dataclass
class RoleAgents:
    records: Path
    calls: list[tuple[str, str, str]] = field(default_factory=list)

    def run(self, stage: FlowStage, engine: PipelineEngine) -> StageResult:
        intent = engine.context.intent_data
        if stage == EXECUTE and _decomposition_payload(engine.context) is not None:
            self.calls.append((str(intent.get("slug")), "children", ""))
            return REAL_EXECUTE(engine)
        if stage == EXECUTE:
            _publish_execution(engine.context)
        prompt = json.dumps([intent.get(name) for name in AMENDED_FIELDS])
        self.calls.append((str(intent.get("slug")), stage.value, prompt))
        return StageResult(stage, StageStatus.SUCCESS)

    def integrate(self, context: FlowContext, _start: str, payload: dict[str, Any]) -> StageResult:
        _publish_execution(context)
        return StageResult(EXECUTE, StageStatus.SUCCESS, payload=payload)

    def merge(self, *_args: Any, **_kwargs: Any) -> MergeResult:
        with (self.records / "calls").open("a", encoding="utf-8") as log:
            log.write(MERGE)
        return MergeResult(True, "m1")

    @property
    def log(self) -> str:
        return (self.records / "calls").read_text(encoding="utf-8")

    def prompts(self) -> list[str]:
        return [path.read_text(encoding="utf-8") for path in sorted(self.records.glob("prompt-*"))]

    def stages_of(self, slug: str) -> list[str]:
        return [stage for who, stage, _ in self.calls if who == slug]


@pytest.fixture
def gh_write_guard() -> list[str]:
    # why: the suite guard refuses every gh write verb, and here the gh first on the search path is the fake one
    return []


@pytest.fixture
def agents(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stubbed_credentials: None) -> RoleAgents:
    fakes = RoleAgents(tmp_path / "records")
    for name, source in (("records/calls", ""), ("bin/claude", AGENT_SOURCE), ("bin/gh", GH_SOURCE)):
        tool = tmp_path / name
        tool.parent.mkdir(exist_ok=True)
        tool.write_text(source.format(python=sys.executable, records=str(fakes.records), recorder=RECORDER_SOURCE))
        tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"), prepend=os.pathsep)
    monkeypatch.setenv("HOLON_IN_SANDBOX", "1")
    monkeypatch.setattr("sandbox_executor.flow.review.local_tests.run_git", run_git)
    for stage in FAKED_STAGES:
        monkeypatch.setitem(PipelineEngine.STAGE_HANDLERS, stage, partial(fakes.run, stage))
    monkeypatch.setattr("sandbox_executor.flow.stages.children.merge_child_pr", fakes.merge)
    monkeypatch.setattr("sandbox_executor.flow.stages.children.integrate_children", fakes.integrate)
    return fakes


def _refuse_the_grandchild_row(context: FlowContext, row: dict[str, Any]) -> None:
    if context.intent_branch == GRANDCHILD:
        raise CliRefusal("Error: the push of the grandchild amendment row was refused.")
    record_amendment_row(context, row)


def _stop_before_the_save(*_args: Any, **_kwargs: Any) -> None:
    raise OSError("the run stopped before the checkpoint save")


def _stop_before_the_parent_save(context: FlowContext, *args: Any, **kwargs: Any) -> str:
    if context.intent_branch == in_place._INTENT_BRANCH:
        raise OSError("the run stopped before the parent checkpoint save")
    return save_checkpoint(context, *args, **kwargs)


Shape = namedtuple("Shape", "statuses stage child flags first stop", defaults=(None, (), (), ()))
FIRST_CHILD, FIRST = ("halted-child", "calibrate", HALTED_CHILD), ("grandchild", "calibrate", GRANDCHILD)
HALTED, ROW_REFUSED = (MERGED, FAILED, PENDING), ("record_amendment_row", _refuse_the_grandchild_row)
SAVE_STOPPED, COMPLETED_CHILD = ("save_checkpoint", _stop_before_the_save), (HALTED, "execute", "completed", ())
PARENT_SAVE_STOPPED = ("save_checkpoint", _stop_before_the_parent_save)
SHAPES = {
    "completed-parent-all-merged": Shape((MERGED, MERGED, MERGED), "completed"),
    "parent-in-review": Shape((MERGED, MERGED, MERGED), "review"),
    "child-halted-in-stage-3": Shape(HALTED, "execute", "execute", ("--from-stage", "plan")),
    "child-halted-in-stage-4": Shape((MERGED, REVIEW_DONE, PENDING), "execute", "completed", (), FIRST_CHILD),
    "child-completed-under-a-failed-entry": Shape(*COMPLETED_CHILD, FIRST_CHILD),
    "no-child-run-yet": Shape((PENDING, PENDING, PENDING), "execute", None, ("--from-stage", "execute")),
    "split-child": Shape(HALTED, "execute", "split", (), ("grandchild", "intent", GRANDCHILD)),
    "split-child-with-reviewed-grandchild": Shape(HALTED, "execute", "split-reviewed", (), FIRST),
    "stop-before-the-checkpoint-save": Shape(HALTED, "execute", "execute", (), (), SAVE_STOPPED),
    "stop-at-the-grandchild-row": Shape(HALTED, "execute", "split-reviewed", (), FIRST, ROW_REFUSED),
    "stop-after-the-completed-child-is-saved-at-review": Shape(*COMPLETED_CHILD, FIRST_CHILD, PARENT_SAVE_STOPPED),
}


def _shape(flow: InPlaceRepos, shape: Shape) -> Path:
    context = flow.checkpoint_context()
    context.agent, context.model = AGENT, MODEL
    payload = context.stage_results[EXECUTE.value].payload
    for entry, status in zip(payload[PROGRESS_KEY], shape.statuses, strict=True):
        entry["status"] = status
        entry["pr_number"] = 9 if status in (MERGED, REVIEW_DONE) else None
    status = StageStatus.SUCCESS if all(status == MERGED for status in shape.statuses) else StageStatus.FAILED
    context.stage_results[EXECUTE.value] = StageResult(EXECUTE, status, payload=payload)
    if shape.stage in ("review", "completed"):
        context.stage_results[FlowStage.REVIEW.value] = approved_child_results()["review"]
    if shape.child is not None:
        _write_default_checkpoint(flow, shape.child)
    text = json.dumps({"context": context.to_dict(), "current_stage": shape.stage})
    if "execute" in shape.flags:
        return _default_checkpoint(flow, text, PARENT)
    flow.checkpoint.write_text(text, encoding="utf-8")
    return flow.checkpoint


def _flow(flow: InPlaceRepos, *flags: str, amend: bool = True, **fields: Any) -> int:
    flow.intent_file.write_text(json.dumps(in_place._amended(**{**AMENDED_FIELDS, **fields})), encoding="utf-8")
    command = ["flow", *([str(flow.intent_file), "--amend-intent"] if amend else []), *flags]
    with pytest.raises(SystemExit) as exited:
        main(["--flow-log-dir", str(flow.host.parent / "run-logs"), *command])
    return int(exited.value.code)


def _amended_rows(flow: InPlaceRepos, branch: str) -> list[dict[str, Any]]:
    rows = read_merged_rows_at_ref(str(flow.origin), f"refs/heads/{branch}", "intents.jsonl")
    return [row for row in rows if row.get("status") == "amended"]


def _assert_amendment_row_names(row: dict[str, Any]) -> None:
    intent_id = row["intent_id"]
    assert not intent_id.endswith("/_")
    assert row["intent_branch"] == f"{intent_id}/_"
    assert row["branch"] == intent_id


def _assert_split_amendment_rows(split: InPlaceRepos, shape: Shape) -> None:
    for branch in (in_place._INTENT_BRANCH, in_place._EXECUTION_BRANCH):
        rows = _amended_rows(split, branch)
        assert [("amended_split_flow" in row) for row in rows] == [True]
        _assert_amendment_row_names(rows[0])
    child_rows = _amended_rows(split, HALTED_CHILD)
    assert len(child_rows) == (1 if shape.child else 0)
    if shape.child:
        _assert_amendment_row_names(child_rows[0])
        assert child_rows[0]["parent_intent_id"] == in_place._INTENT_PREFIX
        assert child_rows[0]["parent_intent_branch"] == in_place._INTENT_BRANCH
        assert child_rows[0]["deciding_branch"] == in_place._PLAN_BRANCH
        assert child_rows[0]["parent_plan_id"] == in_place._PLAN_ID
        assert "parent_execution_id" not in child_rows[0]
    if shape.child == "split-reviewed":
        grandchild_rows = _amended_rows(split, GRANDCHILD)
        assert len(grandchild_rows) == 1
        _assert_amendment_row_names(grandchild_rows[0])
        halted_bare = HALTED_CHILD.removesuffix("/_")
        assert grandchild_rows[0]["parent_intent_id"] == halted_bare
        assert grandchild_rows[0]["parent_intent_branch"] == HALTED_CHILD
        assert grandchild_rows[0]["deciding_branch"] == HALTED_CHILD
        assert grandchild_rows[0]["parent_plan_id"] == halted_bare.rpartition("/")[2]
        assert "parent_execution_id" not in grandchild_rows[0]
    assert _amended_rows(split, in_place._PLAN_BRANCH) == []


def _reviewed_in_full(review: str) -> bool:
    before, _, after = review.rpartition(RUN)
    return review.count(RUN) == REVIEWERS and "--approve" in after and not {"--approve", "ready"} & set(before.split())


def _holds_the_amended_section_once(prompt: str, goal: str = in_place._AMENDED_GOAL) -> bool:
    texts = [goal, *AMENDED_TEXTS[1:], *in_place._user_fields()["out_of_scope"]]
    return prompt.count(INTENT_SECTION_HEADING) == 1 and all(text in intent_section_of(prompt) for text in texts)


def test_an_amended_completed_parent_is_reviewed_in_full(split: InPlaceRepos, agents: RoleAgents, caplog: Any) -> None:
    resume = ("--checkpoint", str(_shape(split, SHAPES["completed-parent-all-merged"])))
    assert _flow(split, *resume, "--from-stage", "review", amend=False) == 0, caplog.text
    assert _flow(split, *resume, goal=EARLIER_GOAL) == 0, caplog.text
    assert "the resume starts at stage 'review'" in caplog.text
    assert _flow(split, *resume, amend=False) == 0, caplog.text
    assert _flow(split, *resume) == 0, caplog.text
    reviews, prompts = agents.log.split("gh pr edit")[1:], agents.prompts()
    assert [review.count(RUN) for review in reviews] == [REVIEWERS, REVIEWERS, 0, REVIEWERS]
    assert all(_reviewed_in_full(review) for review in (reviews[0], reviews[1], reviews[3]))
    assert "gh pr ready" not in agents.log and "--approve" in reviews[2]
    earlier, first, second = (prompts[start : start + REVIEWERS] for start in range(0, 3 * REVIEWERS, REVIEWERS))
    assert not any(goal in prompt for prompt in earlier for goal in (EARLIER_GOAL, in_place._AMENDED_GOAL))
    assert all(_holds_the_amended_section_once(prompt, EARLIER_GOAL) for prompt in first)
    assert all(_holds_the_amended_section_once(prompt) and EARLIER_GOAL not in prompt for prompt in second)


@pytest.mark.parametrize("shape", SHAPES.values(), ids=list(SHAPES))
def test_an_amended_split_flow_continues_through_the_command_line(
    split: InPlaceRepos, agents: RoleAgents, caplog: Any, capsys: Any, shape: Shape
) -> None:
    checkpoint = _shape(split, shape)
    branches_before = set(checked_git(split.origin, *REFS).split())
    flags = ["--checkpoint", str(checkpoint), *shape.flags]
    if "execute" in shape.flags:
        flags = [*shape.flags, "--target-worktree", str(split.host)]
    unfinished = [status for status in shape.statuses if status != MERGED]
    files_before = in_place.every_file(split.host, split.origin, checkpoint)
    with chdir(split.host):
        assert _flow(split, *flags, "--dry-run") == 0
    report = capsys.readouterr().err
    assert in_place.every_file(split.host, split.origin, checkpoint) == files_before, report
    approved_before = REVIEW_DONE in shape.statuses or shape.child == "completed"
    reviewed_again = "sub-intent(s) halted-child" if approved_before else "no sub-intent"
    assert f"{reviewed_again} would be reviewed again" in report
    assert f"would start at stage '{'execute' if unfinished else 'review'}'" in report
    assert "field(s) goal, acceptance_criteria, constraints would be amended" in report
    assert (REREVIEWED_GRANDCHILD in report) == (shape.child == "split-reviewed")
    if shape.stop:
        with pytest.MonkeyPatch.context() as stopped:
            stopped.setattr(f"sandbox_executor.cli.commands._flow_amend.{shape.stop[0]}", shape.stop[1])
            assert _flow(split, *flags) == 1
    assert (agents.calls, agents.log) == ([], "")
    caplog.clear()
    assert _flow(split, *flags) == 0, caplog.text
    reviews, prompts = agents.log.split(MERGE), agents.prompts()
    assert len(reviews) == 1 + len(unfinished) + str(shape.child).startswith("split")
    assert all(_reviewed_in_full(review) for review in reviews) and in_place._EXECUTION_BRANCH in reviews[-1]
    assert len(prompts) == REVIEWERS * len(reviews)
    assert all(_holds_the_amended_section_once(prompt) for prompt in prompts)
    assert agents.stages_of(PARENT) == ["children"] * bool(unfinished) + ["calibrate"]
    assert all(text in prompt for _, stage, prompt in agents.calls if stage != "children" for text in AMENDED_TEXTS)
    if shape.first:
        slug, stage, branch = shape.first
        assert agents.stages_of(slug)[0] == stage and f"{branch[:-2]}/E-" in reviews[0]
    if shape.child == "split-reviewed":
        assert agents.stages_of("halted-child")[0] == "children" and REREVIEWED_GRANDCHILD in caplog.text
    created = set(checked_git(split.origin, *REFS).split()) - branches_before
    assert all(f"{in_place._PLAN_BRANCH[:-2]}/P-" in branch for branch in created)
    _assert_split_amendment_rows(split, shape)
    logs = "\n".join(load_checkpoint(str(checkpoint)).context.logs)
    assert (approved_before, MERGED in shape.statuses) == (REREVIEWED in logs, FINAL_CORRECTION in logs)


def _unpublished_plan_branch(_flow: InPlaceRepos, context: FlowContext) -> None:
    missing = in_place._PLAN_BRANCH.replace("P-1797595056", "P-1797595057")
    context.plan_branch = context.stage_results[EXECUTE.value].payload["plan_branch"] = missing


def _unpushed_execution_work(flow: InPlaceRepos, _context: FlowContext) -> None:
    (flow.host / "src" / "app.py").write_text("unpushed = 1\n", encoding="utf-8")
    in_place._commit_all(flow.host, "work origin does not have")


INTENT_TIP_MOVED = ("branch", "-f", in_place._INTENT_BRANCH, "HEAD")
UNPUSHED_PARENT_WORK = "of the flow split into sub-intents holds work origin"
UNCHANGED_GOAL = {name: in_place._user_fields()[name] for name in ("goal", "acceptance_criteria")}
REFUSALS = {
    "narrowing": (lambda *_: None, {"scope": ["src/app.py"]}, "narrows the scope"),
    "sub-intent": (lambda _, c: c.intent_data.update(parent_intent_id="I-1"), UNCHANGED_GOAL, "of the sub-intent flow"),
    "plan-branch": (_unpublished_plan_branch, {}, "exists neither on origin nor locally"),
    "child-checkpoint": (lambda flow, _: _default_checkpoint(flow, "not json"), {}, "of sub-intent 'halted-child'"),
    "unpushed-work": (lambda f, _: checked_git(f.host, "branch", "-f", HALTED_CHILD, "HEAD"), {}, "holds work origin"),
    "unpushed-intent-work": (lambda f, _: checked_git(f.host, *INTENT_TIP_MOVED), {}, UNPUSHED_PARENT_WORK),
    "unpushed-execution-work": (_unpushed_execution_work, {}, f"branch '{in_place._EXECUTION_BRANCH}' of the flow"),
    "uncommitted-child-work": (lambda flow, _: (flow.host / "src" / "app.py").write_text("e"), {}, "uncommitted work"),
}


@pytest.mark.parametrize("dry_run", [(), ("--dry-run",)], ids=["real", "dry-run"])
@pytest.mark.parametrize("name", list(REFUSALS))
def test_every_refusal_precedes_the_first_write(
    split: InPlaceRepos, agents: RoleAgents, capsys: Any, name: str, dry_run: tuple[str, ...]
) -> None:
    prepare, changes, named = REFUSALS[name]
    context = split.checkpoint_context()
    prepare(split, context)
    split.write_checkpoint(context)
    files_before = in_place.every_file(split.host, split.origin, split.checkpoint)
    code = _flow(split, "--checkpoint", str(split.checkpoint), *dry_run, **changes)
    assert (code, agents.calls, agents.log) == (1, [], "")
    assert named in capsys.readouterr().err
    changed = in_place.every_file(split.host, split.origin, split.checkpoint).items() ^ files_before.items()
    assert {Path(path).name for path, _ in changed} <= (set() if dry_run else {"FETCH_HEAD"})


@pytest.fixture
def real_stage_tools(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stubbed_credentials: None) -> Path:
    records = tmp_path / "real-records"
    tools = (
        ("real-records/calls", ""),
        ("real-bin/claude", AGENT_SOURCE),
        ("real-bin/gh", REAL_GH_SOURCE),
        ("real-bin/npx", NPX_SOURCE),
    )
    for name, source in tools:
        tool = tmp_path / name
        tool.parent.mkdir(exist_ok=True)
        tool.write_text(source.format(python=sys.executable, records=str(records), recorder=RECORDER_SOURCE))
        tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path / "real-bin"), prepend=os.pathsep)
    monkeypatch.setenv("HOLON_IN_SANDBOX", "1")
    monkeypatch.setattr("sandbox_executor.flow.review.local_tests.run_git", run_git)
    return records


def _prepare_sub_intent_exec_branch(split: InPlaceRepos) -> tuple[str, str]:
    sub_exec = f"{HALTED_CHILD[:-2]}/E-1797599000-CLA-X/_"
    checked_git(split.host, "checkout", "-qb", sub_exec, HALTED_CHILD)
    ledger = split.host / in_place._LEDGER_DIR / "executions.jsonl"
    sub_row = json.dumps({"entry_type": "action", "execution_id": "E-1797599000-CLA-X", "action": "ACT-SUB"})
    ledger.write_text(ledger.read_text(encoding="utf-8") + f"{sub_row}\n", encoding="utf-8")
    in_place._commit_all(split.host, "sub-intent execution ledger row")
    checked_git(split.host, "push", "-q", "origin", sub_exec)
    return sub_exec, checked_git(split.host, "rev-parse", sub_exec)


def test_amended_split_resume_on_sub_intent_branch_runs_real_review_and_calibrate(
    split: InPlaceRepos, real_stage_tools: Path, caplog: Any
) -> None:
    checkpoint = _shape(split, SHAPES["completed-parent-all-merged"])
    sub_exec, sub_exec_before = _prepare_sub_intent_exec_branch(split)
    pending_row = json.dumps(
        {"entry_type": "action", "execution_id": in_place._EXECUTION_ID, "action": "ACT-UNCOMMITTED"}
    )
    (real_stage_tools / "pending_ledger_row.json").write_text(f"{pending_row}\n", encoding="utf-8")
    user_file = split.host / "user-scratch.txt"
    user_file.write_text("keep my user file\n", encoding="utf-8")

    assert checked_git(split.host, "symbolic-ref", "--short", "HEAD") == sub_exec
    assert _flow(split, "--checkpoint", str(checkpoint)) == 0, caplog.text

    saved = load_checkpoint(str(checkpoint)).context
    assert saved.stage_results["review"].status == StageStatus.APPROVED
    assert saved.stage_results["calibrate"].status == StageStatus.SUCCESS
    assert checked_git(split.host, "symbolic-ref", "--short", "HEAD") == in_place._EXECUTION_BRANCH
    assert checked_git(split.host, "rev-parse", sub_exec) == sub_exec_before
    ledger_rel = f"{in_place._LEDGER_DIR}/executions.jsonl"
    assert pending_row in checked_git(split.host, "show", f"{in_place._EXECUTION_BRANCH}:{ledger_rel}")
    assert pending_row in checked_git(split.origin, "show", f"refs/heads/{in_place._EXECUTION_BRANCH}:{ledger_rel}")
    assert pending_row not in checked_git(split.host, "show", f"{sub_exec}:{ledger_rel}")
    assert user_file.read_text(encoding="utf-8") == "keep my user file\n"


def test_amended_split_resume_on_outside_branch_restores_outside_branch_after_real_calibrate(
    split: InPlaceRepos, real_stage_tools: Path, caplog: Any
) -> None:
    checkpoint = _shape(split, SHAPES["completed-parent-all-merged"])
    checked_git(split.host, "checkout", "-qb", "operator-work", "main")
    pending_row = json.dumps({"entry_type": "action", "execution_id": in_place._EXECUTION_ID, "action": "ACT-OUTSIDE"})
    (real_stage_tools / "pending_ledger_row.json").write_text(f"{pending_row}\n", encoding="utf-8")
    user_file = split.host / "user-scratch.txt"
    user_file.write_text("keep outside user file\n", encoding="utf-8")

    assert _flow(split, "--checkpoint", str(checkpoint)) == 0, caplog.text

    saved = load_checkpoint(str(checkpoint)).context
    assert saved.stage_results["review"].status == StageStatus.APPROVED
    assert saved.stage_results["calibrate"].status == StageStatus.SUCCESS
    assert checked_git(split.host, "symbolic-ref", "--short", "HEAD") == "operator-work"
    ledger_rel = f"{in_place._LEDGER_DIR}/executions.jsonl"
    assert pending_row in checked_git(split.origin, "show", f"refs/heads/{in_place._EXECUTION_BRANCH}:{ledger_rel}")
    assert user_file.read_text(encoding="utf-8") == "keep outside user file\n"


def test_split_child_amendment_row_derives_lineage_when_older_checkpoint_lacks_it(
    split: InPlaceRepos, agents: RoleAgents, caplog: Any
) -> None:
    shape = SHAPES["child-halted-in-stage-3"]
    checkpoint = _shape(split, shape)
    parent_context = load_checkpoint(str(checkpoint)).context
    halted_entry = next(
        entry
        for entry in parent_context.stage_results[EXECUTE.value].payload[PROGRESS_KEY]
        if entry["intent_branch"] == HALTED_CHILD
    )
    child_path = Path(_child_checkpoint_path(parent_context, halted_entry))
    child_checkpoint = json.loads(child_path.read_text(encoding="utf-8"))
    for key in ("parent_intent_branch", "deciding_branch", "parent_plan_id"):
        child_checkpoint["context"]["intent_data"].pop(key, None)
    child_path.write_text(json.dumps(child_checkpoint), encoding="utf-8")

    assert _flow(split, "--checkpoint", str(checkpoint), *shape.flags) == 0, caplog.text

    child_rows = _amended_rows(split, HALTED_CHILD)
    assert len(child_rows) == 1
    _assert_amendment_row_names(child_rows[0])
    assert child_rows[0]["parent_intent_id"] == in_place._INTENT_PREFIX
    assert child_rows[0]["parent_intent_branch"] == in_place._INTENT_BRANCH
    assert child_rows[0]["deciding_branch"] == in_place._PLAN_BRANCH
    assert child_rows[0]["parent_plan_id"] == in_place._PLAN_ID
    assert "parent_execution_id" not in child_rows[0]
