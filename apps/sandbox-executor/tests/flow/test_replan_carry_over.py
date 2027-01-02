from __future__ import annotations

import functools
import json
import time
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.calibration_outcome import latest_summary_row
from sandbox_executor.calibration_predicted import select_plans_row
from sandbox_executor.entrypoint.execution_workspace import resolve_partial_head
from sandbox_executor.entrypoint.partial_resume import RESUMED
from sandbox_executor.flow import FlowContext, PipelineEngine, StageStatus, admission
from sandbox_executor.flow.admission import check_admission as REAL_CHECK
from sandbox_executor.flow.stages.execute import ExecuteStage
from sandbox_executor.git import GitRepository
from sandbox_executor.ledger import build_execution_id, read_merged_rows_at_ref
from sandbox_executor.ref_names import execution_id_of, from_branch_ref, to_branch_ref

from tests.flow.helpers import (
    FakeGh,
    FakeRoleAgents,
    _configure_identity,
    _dispatch_context,
    _git,
    no_worktrees,
    stage4_halts_at_consensus,
)

PLANS_LEDGER = "holon-knowledge/ledger/plans.jsonl"
EXECUTIONS_LEDGER = "holon-knowledge/ledger/executions.jsonl"


@pytest.fixture
def fake_gh(monkeypatch: pytest.MonkeyPatch) -> FakeGh:
    gh = FakeGh([], {})
    monkeypatch.setattr(admission, "check_admission", functools.partial(REAL_CHECK, run_gh=gh, run_git=no_worktrees))
    return gh


class CarryOverRoleAgents(FakeRoleAgents):
    def __init__(self, root: Path, origin: Path, plan_touch_sets: list[list[str]], **options: Any):
        super().__init__(root, origin)
        self.plan_touch_sets = plan_touch_sets
        self.plan_entropies: list[float] = options.get("plan_entropies") or [2.0] * len(plan_touch_sets)
        self.plan_code_edits: dict[int, tuple[str, str]] = options.get("plan_code_edits") or {}
        self.first_test_pass_rate: float | None = options.get("first_test_pass_rate", 1.0)
        self.second_changes_code: bool = bool(options.get("second_changes_code", False))
        self.extra_files: tuple[str, ...] = tuple(options.get("extra_files", ("lib/extra.py",)))
        self.planner_calls = 0
        self.executor_calls = 0
        self.executor_args_seen: list[list[str]] = []
        self.first_exec_branch: str | None = None
        self.first_exec_code_sha: str | None = None

    def _plan(self, work: Path, args: list[str], kwargs: dict[str, Any]) -> int:
        self.clock_offset += 1
        idx = self.planner_calls
        exit_code = super()._plan(work, args, kwargs)
        if idx in self.plan_code_edits:
            rel, content = self.plan_code_edits[idx]
            branch = _git(work, "rev-parse", "--abbrev-ref", "HEAD")
            (work / rel).parent.mkdir(parents=True, exist_ok=True)
            (work / rel).write_text(content, encoding="utf-8")
            _git(work, "add", rel)
            _git(work, "commit", "-q", "-m", f"plan edit {rel}")
            _git(work, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
        self.planner_calls += 1
        return exit_code

    def _recorded(self, work: Path, row: dict[str, Any], plan_content: str) -> dict[str, Any]:
        idx = min(self.planner_calls, len(self.plan_touch_sets) - 1)
        entropy = self.plan_entropies[min(self.planner_calls, len(self.plan_entropies) - 1)]
        return {
            **super()._recorded(work, row, plan_content),
            "touch_set": [{"path": path} for path in self.plan_touch_sets[idx]],
            "entropy": entropy,
            "entropy_budget": 10.0,
            "decomposition_decision": "over_budget" if entropy > 10.0 else "execute",
        }

    def _execute(self, work: Path, args: list[str], kwargs: dict[str, Any]) -> int:
        self.executor_calls += 1
        self.executor_args_seen.append(list(args))
        plan_branch, agent, model = args[:3]
        partial_branch = args[3] if len(args) > 3 else None
        self.clock_offset += 2
        plan_prefix = from_branch_ref(plan_branch)
        exec_id = build_execution_id(int(time.time()) + self.clock_offset, plan_prefix, agent, model)
        exec_branch = to_branch_ref(f"{plan_prefix}/{exec_id}")
        _git(work, "fetch", "-q", "origin")
        start_ref = f"origin/{partial_branch}" if partial_branch else f"origin/{plan_branch}"
        _git(work, "checkout", "-q", "-B", exec_branch, start_ref)
        if self.executor_calls == 1:
            self.first_exec_branch = exec_branch
            (work / "src/app.py").write_text("x = 1\n# executed\n", encoding="utf-8")
            for rel in self.extra_files:
                (work / rel).parent.mkdir(parents=True, exist_ok=True)
                (work / rel).write_text("extra = 42\n", encoding="utf-8")
            _git(work, "add", "src/app.py", *self.extra_files)
            _git(work, "commit", "-q", "-m", "first execution code")
            self.first_exec_code_sha = _git(work, "rev-parse", "HEAD")
        elif self.second_changes_code or not partial_branch:
            (work / "src/app.py").write_text("x = 2\n# second execution\n", encoding="utf-8")
            _git(work, "add", "src/app.py")
            _git(work, "commit", "-q", "-m", "second execution code")
        row: dict[str, Any] = {
            "entry_type": "summary",
            "execution_id": exec_id,
            "plan_branch": plan_branch,
            "agent": agent,
            "model": model,
            "status": "success",
            "summary": f"run {self.executor_calls}",
            "created_at": "2027-01-01T00:00:00Z",
            "ledger_revision": 1,
        }
        if self.executor_calls == 1:
            if self.first_test_pass_rate is not None:
                row["test_pass_rate"] = self.first_test_pass_rate
        else:
            row["test_pass_rate"] = 1.0
        with (work / EXECUTIONS_LEDGER).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row) + "\n")
        _git(work, "add", EXECUTIONS_LEDGER)
        _git(work, "commit", "-q", "-m", f"record summary {exec_id}")
        _git(work, "push", "-q", "origin", f"HEAD:refs/heads/{exec_branch}")
        return 0


def _is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    import subprocess

    res = subprocess.run(
        ["git", "merge-base", "--is-ancestor", ancestor, descendant],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    return res.returncode == 0


def test_passing_execution_is_carried_over_with_ledger_conflict_resolution_and_a1_a2_a3_a4(
    flow_repos: tuple[Path, Path], tmp_path: Path, fake_gh: FakeGh
):
    host, origin = flow_repos
    agents = CarryOverRoleAgents(
        tmp_path,
        origin,
        plan_touch_sets=[["src/app.py"], ["src/app.py", "lib/extra.py"]],
        second_changes_code=False,
    )
    ctx = _dispatch_context(host, agents)
    with stage4_halts_at_consensus():
        results = PipelineEngine(ctx).run()

    assert results["execute"].status == StageStatus.SUCCESS
    assert ctx.replan_attempts == 1
    assert ctx.replan_carry_over_execution is None
    assert agents.first_exec_branch is not None
    assert len(agents.executor_args_seen) == 2
    assert len(agents.executor_args_seen[1]) == 4
    carried_branch = agents.executor_args_seen[1][3]
    assert carried_branch.startswith(f"{from_branch_ref(str(ctx.plan_branch))}/E-")

    _git(host, "fetch", "-q", "origin")
    old_tip = _git(host, "rev-parse", f"origin/{agents.first_exec_branch}")
    new_exec_tip = _git(host, "rev-parse", f"origin/{ctx.execution_branch}")
    assert _is_ancestor(host, old_tip, new_exec_tip)

    # why: validates A1 using the container's own resolve_partial_head function.
    plan_tip = _git(host, "rev-parse", f"origin/{ctx.plan_branch}")
    resolved = resolve_partial_head(
        GitRepository(str(host)),
        carried_branch,
        plan_tip,
        from_branch_ref(str(ctx.plan_branch)),
    )
    assert resolved.head is not None and resolved.reason == RESUMED
    assert _is_ancestor(host, old_tip, resolved.head)

    # why: validates A4 that ledger rows from old plan, old execution, and new plan are all preserved.
    plan_rows = read_merged_rows_at_ref(str(host), f"origin/{ctx.execution_branch}", "plans.jsonl")
    exec_rows = read_merged_rows_at_ref(str(host), f"origin/{ctx.execution_branch}", "executions.jsonl")
    plan_ids = {row.get("plan_id") for row in plan_rows if row.get("plan_id")}
    exec_ids = {row.get("execution_id") for row in exec_rows if row.get("execution_id")}
    assert len(plan_ids) >= 2
    assert execution_id_of(agents.first_exec_branch) in exec_ids
    assert execution_id_of(carried_branch) in exec_ids
    assert execution_id_of(str(ctx.execution_branch)) in exec_ids

    # why: validates A3 that calibration readers select the delivered plan and execution rows cleanly.
    assert select_plans_row(plan_rows, str(ctx.plan_branch)) is not None
    delivered_id = execution_id_of(str(ctx.execution_branch))
    delivered = latest_summary_row([row for row in exec_rows if row.get("execution_id") == delivered_id])
    assert delivered is not None and delivered["status"] == "success"


def test_carry_over_persists_across_over_budget_first_replan(
    flow_repos: tuple[Path, Path], tmp_path: Path, fake_gh: FakeGh
):
    host, origin = flow_repos
    agents = CarryOverRoleAgents(
        tmp_path,
        origin,
        plan_touch_sets=[["src/app.py"], ["src/app.py", "lib/extra.py"], ["src/app.py", "lib/extra.py"]],
        plan_entropies=[2.0, 20.0, 3.0],
        second_changes_code=False,
    )
    ctx = _dispatch_context(host, agents)
    ctx.intent_data["entropy_budget"] = 10.0
    with stage4_halts_at_consensus():
        results = PipelineEngine(ctx).run()

    assert results["execute"].status == StageStatus.SUCCESS
    assert ctx.replan_attempts == 2
    assert len(agents.executor_args_seen) == 2
    assert len(agents.executor_args_seen[1]) == 4
    _git(host, "fetch", "-q", "origin")
    old_tip = _git(host, "rev-parse", f"origin/{agents.first_exec_branch}")
    new_exec_tip = _git(host, "rev-parse", f"origin/{ctx.execution_branch}")
    assert _is_ancestor(host, old_tip, new_exec_tip)


def test_carry_over_works_for_sub_intent_replan_keeping_same_plan_branch_and_targeted_tests(
    flow_repos: tuple[Path, Path], tmp_path: Path, fake_gh: FakeGh
):
    host, _origin = flow_repos
    _configure_identity(host)
    plan_branch = "I-1-sub/P-1-a-b/_"
    old_exec_branch = "I-1-sub/P-1-a-b/E-100-CLA-CO5.5/_"
    _git(host, "checkout", "-q", "-B", plan_branch, "main")
    plan_row = {
        "plan_id": "P-1-a-b",
        "intent_branch": "I-1-sub/_",
        "touch_set": [{"path": "src/app.py"}, {"path": "lib/extra.py"}],
        "decomposition_decision": "execute",
        "entropy_budget": 10.0,
    }
    with (host / PLANS_LEDGER).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(plan_row) + "\n")
    _git(host, "commit", "-q", "-am", "sub-intent plan")
    _git(host, "push", "-q", "origin", f"HEAD:refs/heads/{plan_branch}")

    _git(host, "checkout", "-q", "-B", old_exec_branch, plan_branch)
    (host / "lib").mkdir(parents=True, exist_ok=True)
    (host / "lib/extra.py").write_text("sub = 1\n", encoding="utf-8")
    exec_row = {
        "entry_type": "summary",
        "execution_id": "E-100-CLA-CO5.5",
        "plan_branch": plan_branch,
        "agent": "claude-agent",
        "model": "claude-opus-5-5",
        "status": "success",
        "test_pass_rate": 1.0,
        "created_at": "2027-01-01T00:00:00Z",
        "ledger_revision": 1,
    }
    with (host / EXECUTIONS_LEDGER).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(exec_row) + "\n")
    _git(host, "add", "lib/extra.py", EXECUTIONS_LEDGER)
    _git(host, "commit", "-q", "-m", "sub-intent passing execution")
    _git(host, "push", "-q", "origin", f"HEAD:refs/heads/{old_exec_branch}")
    old_tip = _git(host, "rev-parse", "HEAD")
    _git(host, "checkout", "-q", "main")
    _git(host, "fetch", "-q", "origin")

    ctx = FlowContext(
        target_worktree=str(host),
        plan_branch=plan_branch,
        replan_carry_over_execution=old_exec_branch,
        intent_data={"slug": "sub-child", "target_branch": "main", "parent_intent_id": "I-0-root"},
        agent="claude-agent",
        model="claude-opus-5-5",
        targeted_execute_tests=True,
        token_reduce=False,
        checkpoint_path=str(tmp_path / "cp.json"),
    )
    stage = ExecuteStage(ctx)
    assert stage.preflight() is None
    stage.state.target_branch = "main"
    assert stage.resume_point() is None
    assert stage.carry_over_replan() is None
    assert len(stage.state.executor_args) == 4
    carried = stage.state.executor_args[3]
    assert carried != old_exec_branch
    assert ctx.replan_carry_over_execution is None
    carried_tip = _git(host, "rev-parse", f"origin/{carried}")
    assert _is_ancestor(host, old_tip, carried_tip)

    # why: a second resume must reuse the existing carried branch instead of creating a second one.
    ctx.replan_carry_over_execution = old_exec_branch
    stage2 = ExecuteStage(ctx, resume_partial=True)
    assert stage2.preflight() is None
    stage2.state.target_branch = "main"
    assert stage2.resume_point() is None
    branches_before = set(stage2.state.existing_executions)
    assert stage2.carry_over_replan() is None
    assert stage2.state.executor_args[3] == carried
    assert stage2.state.existing_executions == branches_before


def test_amended_continuation_skips_carry_over_and_creates_no_second_branch(
    flow_repos: tuple[Path, Path], tmp_path: Path
):
    host, _origin = flow_repos
    ctx = FlowContext(
        target_worktree=str(host),
        plan_branch="I-1-a/P-1-a-b/_",
        replan_carry_over_execution="I-1-a/P-0-a-b/E-1-a-b/_",
        intent_data={"slug": "amended", "target_branch": "main"},
        agent="claude-agent",
        model="claude-opus-5-5",
        token_reduce=False,
        checkpoint_path=str(tmp_path / "cp.json"),
    )
    stage = ExecuteStage(ctx)
    stage.state.repo_dir = str(host)
    stage.state.continued_branch = "I-1-a/P-1-a-b/E-2-a-b/_"
    stage.state.executor_args = [
        str(ctx.plan_branch),
        ctx.agent,
        ctx.model,
        "--continue-execution=I-1-a/P-1-a-b/E-2-a-b/_",
    ]

    assert stage.carry_over_replan() is None
    assert len(stage.state.executor_args) == 4
    assert ctx.replan_carry_over_execution is None


@pytest.mark.parametrize("pass_rate", [0.5, None], ids=["failed-tests", "unmeasured-tests"])
def test_failed_or_unmeasured_execution_is_not_carried_over(
    pass_rate: float | None, flow_repos: tuple[Path, Path], tmp_path: Path, fake_gh: FakeGh
):
    host, origin = flow_repos
    agents = CarryOverRoleAgents(
        tmp_path,
        origin,
        plan_touch_sets=[["src/app.py"], ["src/app.py", "lib/extra.py"]],
        first_test_pass_rate=pass_rate,
        second_changes_code=True,
    )
    ctx = _dispatch_context(host, agents)
    with stage4_halts_at_consensus():
        results = PipelineEngine(ctx).run()

    assert results["execute"].status == StageStatus.SUCCESS
    assert len(agents.executor_args_seen) == 2
    assert len(agents.executor_args_seen[1]) == 3


@pytest.mark.parametrize("list_name", ["out_of_scope", "reserved"])
def test_execution_changing_excluded_or_reserved_file_is_not_carried_over(
    list_name: str, flow_repos: tuple[Path, Path], tmp_path: Path, fake_gh: FakeGh
):
    host, origin = flow_repos
    agents = CarryOverRoleAgents(
        tmp_path,
        origin,
        plan_touch_sets=[["src/app.py"], ["src/app.py"]],
        second_changes_code=True,
    )
    ctx = _dispatch_context(host, agents)
    ctx.intent_data[list_name] = ["lib/"]
    with stage4_halts_at_consensus():
        PipelineEngine(ctx).run()

    assert len(agents.executor_args_seen) >= 2
    assert len(agents.executor_args_seen[1]) == 3
    assert ctx.replan_carry_over_execution is None


def test_decomposed_new_plan_does_not_carry_over_and_logs_branch_and_reason(
    flow_repos: tuple[Path, Path], tmp_path: Path
):
    host, _origin = flow_repos
    from sandbox_executor.decomposition_rule import DECISION_DECOMPOSED, DecompositionDecision

    old_branch = "I-1-d/P-1-a-b/E-1-a-b/_"
    ctx = FlowContext(
        target_worktree=str(host),
        plan_branch="I-1-d/P-2-a-b/_",
        replan_carry_over_execution=old_branch,
        intent_data={"slug": "decomposed", "target_branch": "main"},
        agent="claude-agent",
        model="claude-opus-5-5",
        token_reduce=False,
        checkpoint_path=str(tmp_path / "cp.json"),
    )
    stage = ExecuteStage(ctx)
    stage.state.repo_dir = str(host)
    stage.state.precheck = DecompositionDecision(decision=DECISION_DECOMPOSED)
    stage.state.executor_args = [str(ctx.plan_branch), ctx.agent, ctx.model]

    assert stage.carry_over_replan() is None
    assert len(stage.state.executor_args) == 3
    assert ctx.replan_carry_over_execution is None
    assert any(old_branch in line and "sub-intent" in line for line in ctx.logs)


def test_code_conflict_outside_ledgers_aborts_cleanly_logs_files_and_keeps_old_branch(
    flow_repos: tuple[Path, Path], tmp_path: Path, fake_gh: FakeGh
):
    host, origin = flow_repos
    agents = CarryOverRoleAgents(
        tmp_path,
        origin,
        plan_touch_sets=[["src/app.py"], ["src/app.py", "lib/extra.py"]],
        plan_code_edits={1: ("src/app.py", "x = 999\n# conflicting plan edit\n")},
        second_changes_code=True,
    )
    ctx = _dispatch_context(host, agents)
    with stage4_halts_at_consensus():
        results = PipelineEngine(ctx).run()

    assert results["execute"].status == StageStatus.SUCCESS
    assert agents.first_exec_branch is not None
    assert len(agents.executor_args_seen) == 2
    assert len(agents.executor_args_seen[1]) == 3
    assert any(agents.first_exec_branch in line and "conflict" in line and "src/app.py" in line for line in ctx.logs)
    assert _git(host, "status", "--porcelain") == ""
    assert not (host / ".git" / "MERGE_HEAD").exists()
    _git(host, "fetch", "-q", "origin")
    assert _git(host, "rev-parse", f"origin/{agents.first_exec_branch}") != ""
