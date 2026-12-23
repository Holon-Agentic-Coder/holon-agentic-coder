from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus

from tests.flow.fake_gh import FakeGitHub
from tests.flow.helpers import BudgetRoleAgents, _git

APPROVED = {"approved": True, "score": 1.0, "iterations": 1, "status": "approved"}
AGENT, MODEL = "claude-agent", "claude-opus-5-5"


def child_branch(plan_branch: str, epoch: int, variant: str = "") -> str:
    return f"{plan_branch.removesuffix('/_')}/P-{epoch}-CLA-CO5.5{variant}/_"


# why: the stubbed child loops have no origin of their own, and the suite blocks a fetch from the real one
def name_children_without_origin(monkeypatch: pytest.MonkeyPatch, epoch: int = 100) -> None:
    monkeypatch.setattr("sandbox_executor.flow.child_progress.fetch_child_branches", lambda *_a: None)
    monkeypatch.setattr("sandbox_executor.flow.stages.decomposition.time.time", lambda: float(epoch))


class NestedRoleAgents(BudgetRoleAgents):
    def _plan(self, work: Path, args: list[str], kwargs: dict[str, Any]) -> int:
        served = {f"{payload['branch']}/_": payload["slug"] for payload in self.intent_payloads}
        # why: a new-form child branch holds no slug, so the failing child is named through its recorded intent
        if self.fail_planning_for and served.get(args[0]) == self.fail_planning_for:
            self.planner_calls += 1
            return 0
        return super()._plan(work, args, kwargs)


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
        self.fail_once_for = fail_once_for
        # why: a PR base per slug overrides the intent's target_branch to model a mis-recorded or edited base.
        self.bases = bases or {}
        self.review_status = review_status
        self.reviewed: list[dict[str, Any]] = []
        self.created: list[int] = []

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
        yield reviews
