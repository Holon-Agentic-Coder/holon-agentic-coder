import json
import os
import shlex
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

import pytest
from sandbox_executor import flow as flow_module
from sandbox_executor.budgets import resolve_entropy_budget
from sandbox_executor.decomposition_rule import DecompositionDecision, should_decompose
from sandbox_executor.entrypoint.executor import OVER_BUDGET_EXIT_CODE
from sandbox_executor.entrypoint.test_failure_classify import NOT_RUN, RerunResult
from sandbox_executor.entrypoint.test_failure_record import recorded_failures
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.review import local_tests
from sandbox_executor.flow.review.background_test_measurement import BackgroundSuite
from sandbox_executor.git import run_git
from sandbox_executor.intent_assumption_rules import default_assumptions_fields
from sandbox_executor.ledger import read_merged_rows, read_merged_rows_at_ref
from sandbox_executor.naming import model_code, ticker_for
from sandbox_executor.review_ensemble import (
    ParsedTrailer,
    ReviewCounts,
    ReviewerResult,
    ReviewerVerdict,
    ReviewFinding,
    render_review_trailer,
)
from sandbox_executor.review_report import ROLES_CLOSE, ROLES_OPEN
from sandbox_executor.review_target import DiffVerdict

from tests.flow.github.fake_github import FakeGitHub, merge_view
from tests.gh_probe_stub import stubbed_mergeability_read

unreduced_agent_context = partial(FlowContext, agent="a", model="m", token_reduce=False)

_TEST_MODE_SWITCHES = ("--targeted-execute-tests", "--targeted-review-tests")

_REAL_RESOLVE_REVIEWED_TARGET = flow_module._resolve_reviewed_target


@contextmanager
def _verified_diff() -> Iterator[None]:
    # why: review-loop test repositories are not real git checkouts, so the empty-diff guard would refuse them
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            "sandbox_executor.review_target.verify_review_diff",
            lambda *_a, **_kw: (DiffVerdict.VERIFIED, "1 changed path(s)"),
        )
        yield


@contextmanager
def stage4_halts_at_consensus() -> Iterator[Callable[..., StageResult]]:
    halted = StageResult(
        stage=FlowStage.REVIEW, status=StageStatus.HALTED_FOR_HUMAN, payload={"halted_for_human": True}
    )

    def _run_review_stage(*_a: Any, **_kw: Any) -> StageResult:
        return halted

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("sandbox_executor.flow.pipeline.run_review_stage", _run_review_stage)
        yield _run_review_stage


@contextmanager
def _review_loop_gh_stubs() -> Iterator[FakeGitHub]:
    clean_merge = {"is_dirty": False, "merge_state_status": "CLEAN", "mergeable": "MERGEABLE", "source": "github_cli"}
    github = FakeGitHub(standing_view=merge_view())
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            "sandbox_executor.flow.stage_conflicts.check_pr_mergeability",
            lambda *_a, **_kw: dict(clean_merge),
        )
        mp.setattr("sandbox_executor.flow.stages.review.GitHubAdapter", lambda *_a, **_kw: github)
        mp.setattr("sandbox_executor.flow.review.loop.GitHubAdapter", lambda *_a, **_kw: github)
        yield github
    assert github.methods().count("post_review") == 1


class SteppingClock:
    def __init__(self, step):
        self.step = step
        self.now = 0.0

    def __call__(self):
        self.now += self.step
        return self.now


def _configure_identity(repo: Path) -> None:
    _git(repo, "config", "user.email", "test@holon.com")
    _git(repo, "config", "user.name", "Holon Test")
    _git(repo, "config", "commit.gpgsign", "false")


def _append_jsonl(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")


PLAN_MARKDOWN = """# Plan for {intent}

- **Plan ID:** {plan_id}

## Overall Plan Metrics

| metric              | value |
| ------------------- | ----- |
| p_success_pred      | 0.8   |
| entropy_pred        | 2.0   |
| impact_pred         | 50.0  |
| cost_pred           | 5.0   |
| learning_value_pred | 2.0   |
| ev_pred             | 35.4  |

## Touch Set

- `src/app.py`

## Step 1: Change the application

Edit src/app.py.
"""


@dataclass(eq=False)
class FakeRoleAgents:
    root: Path
    origin: Path
    planner_writes_plan: bool = True
    executor_mode: str = "change"
    # why: models host/container clock skew in the seconds that stamp branch names
    clock_offset: int = 0
    during_dispatch: Callable[[str, list[str]], None] | None = None
    recorded_test_pass_rate: Any = None
    # why: False models an older planner image that does not record the decomposition decision on its plan row
    planner_records_decision: bool = True
    calls: list[dict[str, Any]] = field(default_factory=list, init=False)
    intent_payloads: list[dict[str, Any]] = field(default_factory=list, init=False)

    def __call__(self, role: str, runner: str, model: str, positional_args: list[str], **kwargs: Any) -> int:
        self.calls.append({"role": role, "runner": runner, "model": model, "args": list(positional_args), **kwargs})
        work = Path(kwargs["target_worktree"])
        handler = {"intent-creator": self._intent, "planner": self._plan, "executor": self._execute}[role]
        # why: the dispatcher appends the test mode switch, which a role parser reads and a fake role ignores
        exit_code = handler(work, [arg for arg in positional_args if arg not in _TEST_MODE_SWITCHES], kwargs)
        if self.during_dispatch is not None:
            self.during_dispatch(role, list(positional_args))
        return exit_code

    def now(self) -> int:
        return int(time.time()) + self.clock_offset

    def _commit(self, work: Path, message: str) -> None:
        _git(work, "add", "-A")
        _git(work, "commit", "-q", "-m", message)

    def _intent(self, work: Path, _args: list[str], kwargs: dict[str, Any]) -> int:
        with open(kwargs["intent_file"], encoding="utf-8") as f:
            payload = json.load(f)
        self.intent_payloads.append(payload)
        intent_branch = f"{payload['branch']}/_"
        _git(work, "checkout", "-q", "-B", intent_branch, f"origin/{payload.get('target_branch', 'main')}")
        _append_jsonl(work / "holon-knowledge/ledger/intents.jsonl", {**payload, "status": "proposed"})
        self._commit(work, f"intent: created {intent_branch}")
        return 0

    def _plan(self, work: Path, args: list[str], _kwargs: dict[str, Any]) -> int:
        intent_branch, agent, model = args
        if not self.planner_writes_plan:
            return 0
        plan_id = f"P-{self.now()}-{ticker_for(agent)}-{model_code(model)}"
        plan_branch = f"{intent_branch.removesuffix('/_')}/{plan_id}/_"
        _git(work, "checkout", "-q", "-B", plan_branch, f"refs/remotes/origin/{intent_branch}")
        plan_rel = f"plans/{plan_id}.md"
        (work / "plans").mkdir(exist_ok=True)
        plan_content = PLAN_MARKDOWN.format(intent=intent_branch, plan_id=plan_id)
        (work / plan_rel).write_text(plan_content, encoding="utf-8")
        row = {
            "plan_id": plan_id,
            "intent_branch": intent_branch,
            "agent": agent,
            "model": model,
            "p_success": 0.8,
            "entropy": 2.0,
            "impact": 50.0,
            "cost": 5.0,
            "learning_value": 2.0,
            "ev": 35.4,
            "plan_file": plan_rel,
            "touch_set": [{"path": "src/app.py"}],
            "status": "proposed",
        }
        _append_jsonl(work / "holon-knowledge/ledger/plans.jsonl", self._recorded(work, row, plan_content))
        self._commit(work, f"plan: {plan_id} created by {agent} ({model})")
        return 0

    def _recorded(self, work: Path, row: dict[str, Any], plan_content: str) -> dict[str, Any]:
        if not self.planner_records_decision:
            return row
        intents_path = work / "holon-knowledge/ledger/intents.jsonl"
        intents = [json.loads(line) for line in intents_path.read_text().splitlines() if line.strip()]
        return {**row, **should_decompose(row, plan_content, intents[-1] if intents else None).to_plan_fields()}

    def _execute(self, work: Path, args: list[str], _kwargs: dict[str, Any]) -> int:
        plan_branch, agent, model = args
        exec_id = f"E-{self.now()}-{ticker_for(agent)}-{model_code(model)}"
        exec_branch = f"{plan_branch.removesuffix('/_')}/{exec_id}/_"
        _git(work, "checkout", "-q", "-B", exec_branch, f"refs/remotes/origin/{plan_branch}")
        if self.executor_mode in ("change", "change_failure"):
            (work / "src" / "app.py").write_text("print('implemented')\n", encoding="utf-8")
        status = "failure" if self.executor_mode in ("agent_failure", "change_failure") else "success"
        row = {
            "entry_type": "summary",
            "execution_id": exec_id,
            "plan_branch": plan_branch,
            "agent": agent,
            "model": model,
            "status": status,
            "summary": "Plan executed successfully" if status == "success" else "Plan execution failed",
            "agent_output_truncated": False,
            "agent_output_bytes": 12,
            "ledger_revision": 1,
        }
        if self.recorded_test_pass_rate is not None:
            row["test_pass_rate"] = self.recorded_test_pass_rate
        if self.executor_mode == "empty":
            row["test_pass_rate"] = 1.0
        if self.executor_mode == "empty_no_row":
            (work / "plans").mkdir(exist_ok=True)
            (work / "plans" / f"{exec_id}_notes.md").write_text("notes\n", encoding="utf-8")
        else:
            _append_jsonl(work / "holon-knowledge/ledger/executions.jsonl", row)
        self._commit(work, f"execute: {exec_id} completed for plan {plan_branch}")
        return 0

    def roles(self) -> list[str]:
        return [c["role"] for c in self.calls]


def _dispatch_context(host: Path, agents: FakeRoleAgents, **overrides: Any) -> FlowContext:
    params: dict[str, Any] = {
        "repo_dir": str(host),
        "intent_data": {
            **default_assumptions_fields(),
            "slug": "dispatch-test",
            "goal": "Change the application",
            "labels": ["flow"],
        },
        "agent": "claude-agent",
        "model": "claude-opus-5-5",
        "dry_run": False,
        "token_reduce": False,
        "skip_calibrate": True,
        "auto_calibrate": False,
        "dispatcher": agents,
    }
    params.update(overrides)
    return FlowContext(**params)


def _push_child_branch(tmp_path: Path, origin: Path, parent_branch: str, child_id: str) -> str:
    child_branch = f"{parent_branch.removesuffix('/_')}/{child_id}/_"
    work = tmp_path / f"other-{child_id}"
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True)
    _git(work, "checkout", "-q", "-b", child_branch, f"origin/{parent_branch}")
    folder = "plans" if child_id.startswith("P-") else "src"
    (work / folder).mkdir(exist_ok=True)
    (work / folder / f"{child_id}.md").write_text("# Other run\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", f"other run {child_id}")
    _git(work, "push", "-q", "origin", child_branch)
    return child_branch


REAL_EXECUTIONS_LEDGER = Path(__file__).resolve().parents[3] / "holon-knowledge" / "ledger" / "executions.jsonl"


HISTORICAL_REVIEW_KEYS = [
    "action_id",
    "execution_id",
    "action",
    "category",
    "target",
    "outcome",
    "entry_type",
    "action_origin",
    "review_severity",
    "review_iteration",
    "review_finding_ids",
    "labels",
    "error_context",
    "created_at",
]


HISTORICAL_RESOLVER_KEYS = [
    "action_id",
    "execution_id",
    "action",
    "category",
    "target",
    "outcome",
    "entry_type",
    "action_origin",
    "review_iteration",
    "labels",
    "created_at",
]


HISTORICAL_ITERATION_KEYS = [*HISTORICAL_REVIEW_KEYS[:-3], "review_convergence", *HISTORICAL_REVIEW_KEYS[-3:]]


HISTORICAL_KEYS_BY_PREFIX = {
    "ACT-REV": HISTORICAL_ITERATION_KEYS,
    "ACT-FIND": HISTORICAL_REVIEW_KEYS,
    "ACT-RES": HISTORICAL_RESOLVER_KEYS,
    "ACT-POST": HISTORICAL_RESOLVER_KEYS,
}


REVIEWER_ROW_KEYS = [
    "review_reviewer_index",
    "review_agent",
    "review_model",
    "review_status",
    "review_verdict",
    "review_counts",
]


EXECUTION_ID_PATTERNS = {
    "ACT-REV": r"^REV-ITR-\d+-\d+(-[0-9a-f]{8})?$",
    "ACT-FIND": r"^REV-FIND-\d+-\d+$",
    "ACT-RES": r"^REV-RES-\d+-\d+$",
    "ACT-POST": r"^REV-POST-\d+$",
}


def _ledger_fingerprint(path: Path) -> tuple[int, str]:
    import hashlib

    if not path.exists():
        return (-1, "")
    data = path.read_bytes()
    return (data.count(b"\n"), hashlib.sha256(data).hexdigest())


def seed_empty_ledger(repo: Path) -> Path:
    ledger = repo / "holon-knowledge" / "ledger" / "executions.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text("", encoding="utf-8")
    return ledger


def _prefixed_rows(ledger: Path) -> list[tuple[str, dict[str, Any]]]:
    return [(str(row.get("action_id", "")).rsplit("-", 2)[0], row) for row in read_merged_rows(str(ledger))]


# why: fixture commits must never depend on the host's global git identity or signing configuration
_TEST_GIT_CONFIG = [
    "-c",
    "user.name=Holon Test",
    "-c",
    "user.email=test@holon.invalid",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "tag.gpgsign=false",
]


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *_TEST_GIT_CONFIG, *args],
        cwd=repo,
        check=False,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, proc.args, proc.stdout, proc.stderr)
    return proc.stdout.strip()


def _init_mergeability_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "shared.txt").write_text("base line\n", encoding="utf-8")
    _git(repo, "add", "shared.txt")
    _git(repo, "commit", "-q", "-m", "base")

    _git(repo, "checkout", "-q", "-b", "clean-feature")
    (repo / "feature.txt").write_text("feature only\n", encoding="utf-8")
    _git(repo, "add", "feature.txt")
    _git(repo, "commit", "-q", "-m", "clean feature")

    _git(repo, "checkout", "-q", "main")
    _git(repo, "checkout", "-q", "-b", "conflict-feature")
    (repo / "shared.txt").write_text("feature change\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "conflicting feature")

    _git(repo, "checkout", "-q", "main")
    (repo / "shared.txt").write_text("main change\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "main change")
    return repo


class BudgetRoleAgents(FakeRoleAgents):
    def __init__(
        self,
        root: Path,
        origin: Path,
        plans: list[tuple[float, str]],
        row_budget: bool = False,
        fail_planning_for: str | None = None,
    ):
        super().__init__(root, origin)
        self.plans = list(plans)
        self.row_budget = row_budget
        self.fail_planning_for = fail_planning_for
        self.planner_calls = 0
        self.replan_feedback_seen: list[str | None] = []
        self.in_progress = False
        self.overlaps = 0
        self.executor_decision: DecompositionDecision | None = None

    def __call__(self, role: str, runner: str, model: str, positional_args: list[str], **kwargs: Any) -> int:
        if self.in_progress:
            self.overlaps += 1
        self.in_progress = True
        try:
            return super().__call__(role, runner, model, positional_args, **kwargs)
        finally:
            self.in_progress = False

    def _plan(self, work: Path, args: list[str], _kwargs: dict[str, Any]) -> int:
        intent_branch, agent, model = args
        self.replan_feedback_seen.append(os.environ.get("HOLON_REPLAN_FEEDBACK"))
        entropy, extra = self.plans[min(self.planner_calls, len(self.plans) - 1)]
        self.planner_calls += 1
        # why: a real planner run takes minutes, so plan branch names (stamped in seconds) never collide
        self.clock_offset += 1
        if self.fail_planning_for and self.fail_planning_for in intent_branch:
            return 0
        plan_id = f"P-{self.now()}-{ticker_for(agent)}-{model_code(model)}"
        plan_branch = f"{intent_branch.removesuffix('/_')}/{plan_id}/_"
        _git(work, "checkout", "-q", "-B", plan_branch, f"refs/remotes/origin/{intent_branch}")
        plan_rel = f"plans/{plan_id}.md"
        (work / "plans").mkdir(exist_ok=True)
        plan_content = (
            PLAN_MARKDOWN.format(intent=intent_branch, plan_id=plan_id).replace(
                "- `src/app.py`\n", "- `src/app.py`\n- `src/P_*.py`\n", 1
            )
            + extra
        )
        (work / plan_rel).write_text(plan_content, encoding="utf-8")
        row: dict[str, Any] = {
            "plan_id": plan_id,
            "intent_branch": intent_branch,
            "agent": agent,
            "model": model,
            "entropy": entropy,
            "plan_file": plan_rel,
            "touch_set": [{"path": "src/app.py"}, {"path": "src/P_*.py"}],
            "status": "proposed",
        }
        if self.row_budget:
            intents = [
                json.loads(line)
                for line in (work / "holon-knowledge/ledger/intents.jsonl").read_text().splitlines()
                if line.strip()
            ]
            row["entropy_budget"] = resolve_entropy_budget({}, intents[-1] if intents else None)
        _append_jsonl(work / "holon-knowledge/ledger/plans.jsonl", self._recorded(work, row, plan_content))
        self._commit(work, f"plan: {plan_id} created by {agent} ({model})")
        return 0

    def _execute(self, work: Path, args: list[str], kwargs: dict[str, Any]) -> int:
        plan_branch = args[0]
        plan_ref = f"refs/remotes/origin/{plan_branch}"
        plan_id = plan_branch.removesuffix("/_").rsplit("/", 1)[-1]
        plans = read_merged_rows_at_ref(str(work), plan_ref, "plans.jsonl")
        plan_row = next(r for r in reversed(plans) if r.get("plan_id") == plan_id)
        intent_rows = read_merged_rows_at_ref(str(work), plan_ref, "intents.jsonl")
        content = _git(work, "show", f"{plan_ref}:{plan_row['plan_file']}")
        # why: mirrors the real executor, which applies the rule only to an older plan row without a decision
        decision = self.executor_decision or DecompositionDecision.from_plan_row(plan_row)
        if decision is None:
            decision = should_decompose(plan_row, content, intent_rows[-1] if intent_rows else None)
        if decision.decision == "execute":
            # why: a child cut after an earlier sibling merged must still have an effective diff
            (work / "src" / f"{plan_id.replace('-', '_')}.py").write_text(f"PLAN = {plan_id!r}\n", encoding="utf-8")
            return super()._execute(work, args, kwargs)
        agent, model = args[1], args[2]
        exec_id = f"E-{self.now()}-{ticker_for(agent)}-{model_code(model)}"
        exec_branch = f"{plan_branch.removesuffix('/_')}/{exec_id}/_"
        _git(work, "checkout", "-q", "-B", exec_branch, plan_ref)
        row: dict[str, Any] = {
            "entry_type": "summary",
            "execution_id": exec_id,
            "plan_branch": plan_branch,
            "status": decision.decision,
            "entropy": decision.entropy,
            "entropy_budget": decision.entropy_budget,
            "ledger_revision": 1,
        }
        if decision.decision == "decomposed":
            # why: the summary refers to the plan row's sub-intent list and never copies it
            row["plan_decision"] = {
                "plan_id": plan_id,
                "plan_branch": plan_branch,
                "decision": "decomposed",
                "sub_intent_count": len(decision.sub_intents),
            }
        _append_jsonl(work / "holon-knowledge/ledger/executions.jsonl", row)
        self._commit(work, f"execute: {exec_id} recorded {decision.decision}")
        return OVER_BUDGET_EXIT_CODE if decision.decision == "over_budget" else 0


SUB_INTENT_LIST = "\n## Sub-intent list\n\n- Add the parser\n- Add the CLI flag\n"


def _budget_context(host: Path, agents: FakeRoleAgents, budget: float, **intent_extra: Any) -> FlowContext:
    intent = {
        **default_assumptions_fields(),
        "slug": "budget-test",
        "goal": "Change the application",
        "labels": ["flow"],
        "entropy_budget": budget,
    }
    intent.update(intent_extra)
    return _dispatch_context(host, agents, intent_data=intent)


def _all_intent_rows(host: Path) -> list[dict[str, Any]]:
    _git(host, "fetch", "-q", "origin")
    rows: dict[str, dict[str, Any]] = {}
    for ref in _git(host, "for-each-ref", "--format=%(refname)", "refs/remotes/origin").splitlines():
        for row in read_merged_rows_at_ref(str(host), ref, "intents.jsonl"):
            rows[row["branch"]] = row
    return list(rows.values())


def _reviewer_with_data_block() -> ReviewerResult:
    finding = ReviewFinding("important", "src/app.py", 12, "The handler drops the error.")
    parsed = ParsedTrailer(ReviewerVerdict.CHANGES_REQUESTED, ReviewCounts(important=1), (finding,))
    block = {
        "roles": [{"role": "Security", "verdict": "CHANGES", "review": "The error path leaks the token."}],
        "findings": [{"id": "SEC-7", "recommendation": "Redact the token before logging."}],
        "verified": [],
    }
    text = f"# Review\n\n{ROLES_OPEN}\n{json.dumps(block)}\n{ROLES_CLOSE}\n{render_review_trailer(parsed)}"
    return ReviewerResult.completed(1, "fake-agent", "fake-model", "r1/report.md", text, parsed)


OTHER_PLAN = "I-200-other/P-201-aaaaaaaa-claude-agent-claude-opus-5-5/_"
OTHER_HEAD = "I-200-other/P-201-aaaaaaaa-claude-agent-claude-opus-5-5/E-202-bbbbbbbb-claude-agent-claude-opus-5-5/_"


class FakeGh:
    def __init__(self, prs: list[dict[str, Any]], diffs: dict[int, list[str] | str], fail: bool = False):
        self.prs, self.diffs, self.fail = prs, diffs, fail
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], cwd: str) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        if self.fail:
            return subprocess.CompletedProcess(["gh", *args], 1, "", "HTTP 502")
        if args[:2] == ["pr", "list"]:
            return subprocess.CompletedProcess(["gh", *args], 0, json.dumps(self.prs), "")
        diff = self.diffs[int(args[2])]
        return subprocess.CompletedProcess(["gh", *args], 0, patch_of(diff), "")


def patch_of(diff: list[str] | str) -> str:
    if isinstance(diff, str):
        return diff
    return "".join(f"diff --git a/{p} b/{p}\n--- a/{p}\n+++ b/{p}\n@@ -1 +1 @@\n-old\n+new\n" for p in diff)


def logged_messages(context: FlowContext) -> list[str]:
    return [line.split("] ", 1)[-1] for line in context.logs]


def make_plan_branch(host: Path, plan_branch: str, touch_set: list[dict[str, Any]] | None) -> None:
    plan_id = plan_branch.removesuffix("/_").rsplit("/", 1)[-1]
    _git(host, "checkout", "-q", "-b", plan_branch, "main")
    row: dict[str, Any] = {"plan_id": plan_id, "intent_branch": plan_branch.split("/", 1)[0] + "/_"}
    if touch_set is not None:
        row["touch_set"] = touch_set
    with open(host / "holon-knowledge/ledger/plans.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")
    _git(host, "commit", "-qam", f"plan: {plan_id}")
    _git(host, "checkout", "-q", "main")


def no_worktrees(args: list[str], cwd: str) -> subprocess.CompletedProcess[str]:
    if args[:2] != ["worktree", "list"]:
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)
    return subprocess.CompletedProcess(["git", *args], 0, f"worktree {cwd}\n", "")


def seed_base_files(host: Path, paths: list[str]) -> None:
    # why: admission lists base files from origin/main, so seeded files must be pushed to count as existing
    _git(host, "checkout", "-q", "main")
    for rel in paths:
        (host / rel).parent.mkdir(parents=True, exist_ok=True)
        (host / rel).write_text(f"# {rel}\n", encoding="utf-8")
    _git(host, "add", "-A")
    _git(host, "commit", "-qm", f"seed {len(paths)} base file(s)")
    _git(host, "push", "-q", "origin", "main")


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


_RECORD_OPTION = "--junitxml="
_RECORD_TOTALS = {"failures": "<failure", "errors": "<error", "skipped": "<skipped"}
RECORDED_FAILURE = '<failure message="failed"/>'


def runner_record_path(env: Mapping[str, str]) -> str | None:
    options = shlex.split(env.get("PYTEST_ADDOPTS", ""))
    paths = [option.removeprefix(_RECORD_OPTION) for option in options if option.startswith(_RECORD_OPTION)]
    return paths[-1] if paths else None


def runner_case(test_id: str, child: str = "") -> str:
    address, bracket, parameters = test_id.partition("[")
    path, *names = address.split("::")
    classname = ".".join([path.removesuffix(".py").replace("/", "."), *names[:-1]])
    return f'<testcase classname="{classname}" name="{escape(names[-1] + bracket + parameters)}">{child}</testcase>'


def write_runner_record(path: str, cases: Sequence[str], **totals: int) -> None:
    counted = {name: sum(tag in case for case in cases) for name, tag in _RECORD_TOTALS.items()}
    attributes = " ".join(f'{name}="{count}"' for name, count in ({"tests": len(cases)} | counted | totals).items())
    suite = f'<testsuite name="pytest" {attributes}>{"".join(cases)}</testsuite>'
    Path(path).write_text(f"<testsuites>{suite}</testsuites>", encoding="utf-8")


def bind_id_reruns(
    monkeypatch: pytest.MonkeyPatch, rerun: Callable[..., Any], base_snapshot: Callable[..., Any]
) -> None:
    monkeypatch.setattr(local_tests, "run_failing_ids", rerun)
    monkeypatch.setattr(local_tests, "BaseSnapshot", base_snapshot)


class StubIdReruns:
    def __init__(self) -> None:
        self.passes: list[bool] = []
        self.calls: list[tuple[str, ...]] = []
        self.directories: list[str] = []
        self.base_calls: list[tuple[str, ...]] = []

    def rerun(self, failing_ids: tuple[str, ...], env: Mapping[str, str], cwd: str) -> RerunResult:
        self.calls.append(tuple(failing_ids))
        self.directories.append(cwd)
        passed = self.passes.pop(0) if self.passes else False
        # why: the stub plays the runner, so it writes the record the caller asked for through the environment.
        if (record_path := runner_record_path(env)) is not None:
            child = "" if passed else RECORDED_FAILURE
            write_runner_record(record_path, [runner_case(test_id, child) for test_id in failing_ids])
        output = "1 passed" if passed else "\n".join(f"FAILED {test_id}" for test_id in failing_ids)
        return RerunResult(passed, () if passed else tuple(failing_ids), True, output, 0 if passed else 1, 0.5)

    def base_snapshot(self, workspace: str, target_ref: str) -> Callable[[tuple[str, ...]], RerunResult]:
        def base_rerun(failing_ids: tuple[str, ...]) -> RerunResult:
            self.base_calls.append(tuple(failing_ids))
            return NOT_RUN

        return base_rerun


DEFERRED_EXECUTION_BRANCH = "I-1-x/P-2-a-b/E-3-a-b/_"
_EXECUTIONS_LEDGER = ("holon-knowledge", "ledger", "executions.jsonl")


def deferred_stage_3_row(head: str, **fields: Any) -> dict[str, Any]:
    return {
        "execution_id": "E-3-a-b",
        "status": "success",
        "summary": "stage 3",
        "created_at": "2020-01-01T00:00:00Z",
        "ledger_revision": 1,
        "head_sha": head,
        "test_pass_rate": None,
        "test_source": "stage_3",
        "test_measurement": "background_pending",
        **fields,
    }


def background_review_context(repo: Path, **fields: Any) -> FlowContext:
    head = _git(repo, "rev-parse", "HEAD")
    fields = {"background_test_measurement": True, "agent": "claude-agent", "model": "claude-opus-5-5", **fields}
    locations = {"repo_dir": str(repo), "target_worktree": str(repo), "execution_branch": DEFERRED_EXECUTION_BRANCH}
    context = FlowContext(token_reduce=False, **locations, **fields)
    payload = {"head_sha": head, "exit_code": 0, "test_pass_rate": None, "test_run_error": "deferred"}
    context.stage_results["execute"] = StageResult(FlowStage.EXECUTE, StageStatus.SUCCESS, payload=payload)
    return context


def deferred_review_context(repo: Path, **fields: Any) -> FlowContext:
    _append_jsonl(repo.joinpath(*_EXECUTIONS_LEDGER), deferred_stage_3_row(_git(repo, "rev-parse", "HEAD")))
    return background_review_context(repo, **fields)


def linked_temp_dir(tmp_path: Path) -> Path:
    real = tmp_path / "real-temp"
    real.mkdir()
    linked = tmp_path / "linked-temp"
    linked.symlink_to(real, target_is_directory=True)
    return linked


SUITE_PASSED = TestMeasurement(1.0, 10, 0, 0, 0, None, "10 passed", seconds=300.0)
_STUB_SUITE_FIRST_PID = 4242
_STUB_SUITE_TIMEOUT_SECONDS = 30.0


class StubSuiteProcess:
    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.returncode: int | None = None
        self.ended = threading.Event()

    def poll(self) -> int | None:
        return self.returncode

    def end(self, returncode: int) -> None:
        if self.returncode is None:
            self.returncode = returncode
        self.ended.set()


class StubSuiteSpawns:
    def __init__(self, outcome: TestMeasurement = SUITE_PASSED, *, finished: bool = True) -> None:
        self.outcome = outcome
        self.finished = finished
        self.exit_code = 0
        self.checkouts: list[str] = []
        self.events: list[str] = []
        self.processes: list[StubSuiteProcess] = []
        self.start_times: dict[int, str] = {}
        self.wait_seconds = 60.0
        self.clock: Callable[[], float] = time.monotonic
        self.measure: Callable[..., TestMeasurement] = self.run_suite

    def suite(self) -> BackgroundSuite:
        self.events.append("suite")
        return BackgroundSuite(
            self.measure,
            runner_type=lambda session: session,
            measurement_type=TestMeasurement,
            wait_seconds=self.wait_seconds,
            session=self.session,
            recorded_failures=recorded_failures,
            kill_group=self.kill_group,
            clock=self.clock,
            read_start_time=self.start_times.get,
        )

    def run_suite(self, checkout: str, *, runner: Any, cancelled: threading.Event) -> TestMeasurement:
        try:
            result = runner(["uv", "run", "task", "test"], checkout, _STUB_SUITE_TIMEOUT_SECONDS, None)
        except OSError as exc:
            return TestMeasurement(None, None, None, None, 1, str(exc), "")
        if result.returncode != 0:
            return TestMeasurement(None, None, None, None, result.returncode, "the suite was killed", "")
        return self.outcome

    def session(
        self, argv: list[str], cwd: str, timeout: float, env: Any = None, *, on_spawn: Any = None
    ) -> subprocess.CompletedProcess[str]:
        process = StubSuiteProcess(_STUB_SUITE_FIRST_PID + len(self.processes))
        self.start_times[process.pid] = f"start-{process.pid}"
        self.processes.append(process)
        self.checkouts.append(cwd)
        self.events.append(f"spawn {process.pid}")
        if on_spawn is not None:
            on_spawn(process)
        if self.finished:
            process.end(self.exit_code)
        if not process.ended.wait(timeout):
            raise subprocess.TimeoutExpired(argv, timeout)
        return subprocess.CompletedProcess(argv, process.returncode or 0, "10 passed", "")

    def kill_group(self, pid: int, _signal: int) -> None:
        self.events.append(f"kill {pid}")
        for process in self.processes:
            if process.pid == pid:
                process.end(-9)

    def finish(self) -> None:
        self.finished = True
        for process in self.processes:
            process.end(self.exit_code)

    def spawned(self) -> list[str]:
        return [event for event in self.events if event.startswith("spawn ")]

    def live(self) -> list[StubSuiteProcess]:
        return [process for process in self.processes if process.returncode is None]


def bind_suite_stub(monkeypatch: pytest.MonkeyPatch, spawns: StubSuiteSpawns) -> StubSuiteSpawns:
    monkeypatch.setattr(local_tests, "background_suite", spawns.suite)
    monkeypatch.setattr(local_tests, "run_git", run_git)
    return spawns


def guarded_flow_run(answer: Callable[[Any], Any] = stubbed_mergeability_read) -> Callable[..., Any]:
    real_run = subprocess.run

    def guarded_run(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "npx":
            raise AssertionError(f"real npx invoked: {cmd}")
        stubbed = answer(cmd)
        return stubbed if stubbed is not None else real_run(cmd, *args, **kwargs)

    return guarded_run


def build_flow_repos(root: Path) -> None:
    origin = root / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
    seed = root / "seed"
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True, capture_output=True)
    for name in ("intents.jsonl", "plans.jsonl", "executions.jsonl"):
        (seed / "holon-knowledge" / "ledger").mkdir(parents=True, exist_ok=True)
        (seed / "holon-knowledge" / "ledger" / name).write_text("", encoding="utf-8")
    (seed / ".gitignore").write_text(".holon/\nholon-knowledge/.index/\n", encoding="utf-8")
    (seed / "src").mkdir()
    (seed / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "seed")
    _git(seed, "remote", "add", "origin", str(origin))
    _git(seed, "push", "-q", "origin", "main")
    subprocess.run(["git", "clone", "-q", str(origin), str(root / "host")], check=True, capture_output=True)


REVIEW_RESUME_INTENT_BRANCH, REVIEW_RESUME_PLAN_BRANCH = "I-1-x/_", "I-1-x/P-2-a-b/_"


@dataclass(frozen=True)
class ReviewResume:
    host: Path
    origin: Path
    measured: str
    checkpoint: Path


def _ledger_branch(host: Path, branch: str, ledger: str, row: dict[str, Any]) -> None:
    _git(host, "checkout", "-q", "-b", branch)
    _append_jsonl(host / "holon-knowledge" / "ledger" / ledger, row)
    _git(host, "commit", "-q", "-am", f"record {ledger}")


def build_review_resume(root: Path) -> ReviewResume:
    build_flow_repos(root)
    host = root / "host"
    intent = {"slug": "x", "title": "X", "goal": "g", "target_branch": "main", "status": "created", "branch": "I-1-x"}
    plan = {"plan_id": "P-2-a-b", "intent_branch": REVIEW_RESUME_INTENT_BRANCH, "status": "proposed"}
    _ledger_branch(host, REVIEW_RESUME_INTENT_BRANCH, "intents.jsonl", intent)
    _ledger_branch(host, REVIEW_RESUME_PLAN_BRANCH, "plans.jsonl", plan)
    _git(host, "checkout", "-q", "-b", DEFERRED_EXECUTION_BRANCH)
    (host / "src" / "app.py").write_text("print('executed')\n", encoding="utf-8")
    _git(host, "commit", "-q", "-am", "execute")
    measured = _git(host, "rev-parse", "HEAD")
    _append_jsonl(host.joinpath(*_EXECUTIONS_LEDGER), deferred_stage_3_row(measured))
    _git(host, "commit", "-q", "-am", "record the deferred stage 3")
    _git(host, "push", "-q", "origin", "--all")
    context = background_review_context(host, background_test_measurement=False, intent_data=intent)
    context.intent_branch, context.plan_branch = REVIEW_RESUME_INTENT_BRANCH, REVIEW_RESUME_PLAN_BRANCH
    context.stage_results["execute"].payload["head_sha"] = measured
    checkpoint = root / "checkpoint.json"
    checkpoint.write_text(json.dumps({"context": context.to_dict(), "current_stage": "review"}), encoding="utf-8")
    return ReviewResume(host, root / "origin.git", measured, checkpoint)
