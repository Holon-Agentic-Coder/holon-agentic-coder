from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.stages.child_parent_sync import _ParentSyncGate
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.plan_paths import is_child_plan_branch, is_row_of_plan, plan_file_for_branch, split_plan_branch

from tests.flow.fake_gh import FakeGitHub
from tests.flow.helpers import PLAN_MARKDOWN, BudgetRoleAgents, _append_jsonl, _git

APPROVED = {"approved": True, "score": 1.0, "iterations": 1, "status": "approved"}
AGENT, MODEL = "claude-agent", "claude-opus-5-5"


def child_branch(plan_branch: str, epoch: int, variant: str = "") -> str:
    return f"{plan_branch.removesuffix('/_')}/P-{epoch}-CLA-CO5.5{variant}/_"


# why: the stubbed child loops have no origin of their own, and the suite blocks a fetch from the real one
def name_children_without_origin(monkeypatch: pytest.MonkeyPatch, epoch: int = 100) -> None:
    monkeypatch.setattr("sandbox_executor.flow.child_progress._fetch_child_branches", lambda *_a: None)
    monkeypatch.setattr("sandbox_executor.flow.stages.decomposition.time.time", lambda: float(epoch))


def _no_forge(args: list[str], _cwd: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["gh", *args], 1, "", "this test has no forge")


UNSYNCED_GATE = _ParentSyncGate(None, _no_forge)


# why: a stubbed merge has no repository and no pull request behind the child for the parent sync to work on
def merge_children_without_parent_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sandbox_executor.flow.stages.children._sync_and_retest_child", lambda *_a: UNSYNCED_GATE)


def push_commit(origin: Path, branch: str, files: dict[str, str], base: str | None = None) -> str:
    work = origin.parent / "pushed-commits"
    if not work.exists():
        subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True)
    _git(work, "fetch", "-q", "origin")
    _git(work, "checkout", "-q", "-B", branch, f"origin/{base or branch}")
    for path, text in files.items():
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_text(text, encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", f"change {', '.join(sorted(files))}")
    _git(work, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
    return _git(work, "rev-parse", "HEAD")


class SyncedHeadTests:
    PASSED = TestMeasurement(1.0, 3, 0, 0, 0, None, "3 passed")

    def __init__(self, gh: FakeGitHub):
        self.gh = gh
        self.calls: list[dict[str, Any]] = []
        self.outcomes: list[TestMeasurement | Exception] = []
        self.while_running: Callable[[], object] | None = None

    def __call__(self, workspace: str, **request: Any) -> TestMeasurement:
        work = Path(workspace)
        on_a_branch = subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], cwd=work, check=False, capture_output=True)
        self.calls.append(
            {
                "directory": work,
                "request": request,
                "head": _git(work, "rev-parse", "HEAD"),
                "detached": on_a_branch.returncode != 0,
                "merge_calls_before": len(self.gh.merge_calls()),
            }
        )
        if self.while_running is not None:
            self.while_running()
        outcome = self.outcomes.pop(0) if self.outcomes else self.PASSED
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def heads(self) -> list[str]:
        return [call["head"] for call in self.calls]


class NestedRoleAgents(BudgetRoleAgents):
    def _plan(self, work: Path, args: list[str], kwargs: dict[str, Any]) -> int:
        served = {f"{payload['branch']}/_": payload["slug"] for payload in self.intent_payloads}
        # why: a new-form child branch holds no slug, so the failing child is named through its recorded intent
        if self.fail_planning_for and served.get(args[0]) == self.fail_planning_for:
            self.planner_calls += 1
            return 0
        if is_child_plan_branch(args[0]):
            return self._plan_on_child_branch(work, args)
        return super()._plan(work, args, kwargs)

    def _commit(self, work: Path, message: str) -> None:
        _, executed, plan_branch = message.partition(" completed for plan ")
        if executed:
            # why: cousins planned in one second share a plan id, and each still needs a change of its own
            changed = work / "src" / f"P_{re.sub(r'[^a-zA-Z0-9]', '_', plan_branch)}.py"
            changed.write_text(f"PLAN = {plan_branch!r}\n", encoding="utf-8")
        super()._commit(work, message)

    def _plan_on_child_branch(self, work: Path, args: list[str]) -> int:
        branch, agent, model = args
        self.replan_feedback_seen.append(os.environ.get("HOLON_REPLAN_FEEDBACK"))
        entropy, extra = self.plans[min(self.planner_calls, len(self.plans) - 1)]
        self.planner_calls += 1
        self.clock_offset += 1
        _git(work, "checkout", "-q", "-B", branch, f"refs/remotes/origin/{branch}")
        commit_child_plan(work, branch, text=extra, seal=self._recorded, entropy=entropy, agent=agent, model=model)
        return 0


def commit_child_plan(
    work: Path,
    branch: str,
    text: str = "",
    seal: Callable[[Path, dict[str, Any], str], dict[str, Any]] = lambda _work, row, _content: row,
    **fields: Any,
) -> str:
    parent, plan_id = split_plan_branch(branch)
    plan_rel = plan_file_for_branch(branch)
    ledger = work / "holon-knowledge/ledger/plans.jsonl"
    earlier = [row for row in read_merged_rows(str(ledger)) if is_row_of_plan(row, branch)]
    touch_set = ["src/app.py", "src/P_*.py"]
    listed = "".join(f"- `{path}`\n" for path in touch_set)
    content = PLAN_MARKDOWN.format(intent=branch, plan_id=plan_id).replace("- `src/app.py`\n", listed, 1) + text
    (work / plan_rel).parent.mkdir(parents=True, exist_ok=True)
    (work / plan_rel).write_text(f"{content}\n<!-- revision {len(earlier) + 1} -->\n", encoding="utf-8")
    row = {
        "plan_id": plan_id,
        "intent_branch": f"{parent}/_",
        "plan_file": plan_rel,
        "touch_set": [{"path": path} for path in touch_set],
        "status": "proposed",
        **({"ledger_revision": len(earlier) + 1} if earlier else {}),
        **fields,
    }
    _append_jsonl(ledger, seal(work, row, content))
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", f"plan: {plan_id} created")
    return _git(work, "rev-parse", "HEAD")


def nested_agents(agents: BudgetRoleAgents) -> NestedRoleAgents:
    nested = NestedRoleAgents(agents.root, agents.origin, agents.plans)
    nested.planner_calls, nested.clock_offset = agents.planner_calls, agents.clock_offset
    return nested


def publish_intent_row(host: Path, branch: str, base: str, **fields: Any) -> str:
    _git(host, "fetch", "-q", "origin")
    _git(host, "checkout", "-q", "-B", branch, f"origin/{base}")
    ledger = host / "holon-knowledge/ledger/intents.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"branch": branch.removesuffix("/_"), "created_at": "2026-12-23T00:00:00Z", **fields}))
        stream.write("\n")
    _git(host, "add", "-A")
    _git(host, "commit", "-q", "-m", f"intent: created {branch}")
    _git(host, "push", "-q", "origin", branch)
    commit = _git(host, "rev-parse", "HEAD")
    _git(host, "checkout", "-q", "main")
    return commit


def publish_child(host: Path, branch: str, base: str, slug: str, acceptance: str) -> str:
    sub_intent = {"slug": slug, "acceptance": acceptance}
    return publish_intent_row(
        host, branch, base, slug=slug, goal=acceptance, description=acceptance, sub_intent=sub_intent
    )


# why: the worktree is tmp_path so the stage never writes the real .holon/.
def parent_ctx(tmp_path: Path, intent_branch: str | None = None) -> FlowContext:
    ctx = FlowContext(
        repo_dir=str(tmp_path),
        agent=AGENT,
        model=MODEL,
        token_reduce=False,
        intent_data={"slug": "parent", "goal": "Change the application"},
    )
    ctx.intent_branch = intent_branch
    return ctx


def halted_review(
    number: int | None, url: str | None, *, status: StageStatus = StageStatus.HALTED_FOR_HUMAN
) -> StageResult:
    pr = {"attempted": True, "success": True, "action": "create", "pr_number": number, "output": url or ""}
    return StageResult(
        stage=FlowStage.REVIEW,
        status=status,
        payload={
            "consensus": dict(APPROVED),
            "halted_for_human": status == StageStatus.HALTED_FOR_HUMAN,
            "pr": pr,
        },
    )


class ChildReviews:
    def __init__(
        self,
        gh: FakeGitHub,
        fail_once_for: str | None = None,
        bases: dict[str, str] | None = None,
        review_status: StageStatus = StageStatus.HALTED_FOR_HUMAN,
    ):
        self.gh = gh
        self.synced_tests = SyncedHeadTests(gh)
        self.fail_once_for = fail_once_for
        # why: a PR base per slug overrides the intent's target_branch to model a mis-recorded or edited base.
        self.bases = bases or {}
        self.review_status = review_status
        self.reviewed: list[dict[str, Any]] = []
        self.created: list[int] = []
        # why: called once the PR under review exists, so a test can change the origin or the forge before the merge.
        self.while_reviewing: Callable[[FlowContext, int], object] = lambda _ctx, _number: None

    def __call__(self, ctx: FlowContext) -> StageResult:
        head = str(ctx.execution_branch)
        slug = str(ctx.intent_data.get("slug"))
        base = self.bases.get(slug) or str(ctx.intent_data.get("target_branch") or "main")
        existing = next((pr for pr in self.gh.prs.values() if pr["head"] == head), None)
        if existing is None:
            number = self.gh.open_pr(head, base)
            self.created.append(number)
        else:
            number = existing["number"]
        self.reviewed.append({"slug": slug, "head": head, "base": base, "number": number})
        self.while_reviewing(ctx, number)
        if self.fail_once_for and slug == self.fail_once_for:
            self.fail_once_for = None
            # why: like the real stage, a failed review still records the PR it opened.
            failed = halted_review(number, self.gh.prs[number]["url"])
            failed.status, failed.error = StageStatus.FAILED, "Autonomous review requested changes."
            failed.payload.update(halted_for_human=False, consensus={**APPROVED, "approved": False})
            return failed
        return halted_review(number, self.gh.prs[number]["url"], status=self.review_status)


def _adapter_over(gh: FakeGitHub) -> Any:
    return lambda cwd: SimpleNamespace(gh=lambda args: gh(args, cwd))


@contextlib.contextmanager
def decomposed_flow(origin: Path, tmp_path: Path, **review_options: Any) -> Iterator[ChildReviews]:
    scratch = tmp_path / "fake-gh"
    scratch.mkdir(exist_ok=True)
    reviews = ChildReviews(FakeGitHub(origin, scratch), **review_options)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("sandbox_executor.flow.pipeline.run_review_stage", reviews)
        mp.setattr("sandbox_executor.flow.github.merge.GitHubAdapter", _adapter_over(reviews.gh))
        mp.setattr("sandbox_executor.flow.stages.child_parent_sync.run_synced_head_tests", reviews.synced_tests)
        yield reviews
