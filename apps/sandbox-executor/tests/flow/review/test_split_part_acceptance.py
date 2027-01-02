from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.acceptance_contract import ACCEPTANCE_RECORD_KEY, unmet_in_record
from sandbox_executor.entrypoint.review_loop_prompt import _build_resolver_prompt
from sandbox_executor.flow.review.acceptance_resume import acceptance_record_covers_head
from sandbox_executor.flow.review.loop import _run_engine_review_loop
from sandbox_executor.flow.review.split_acceptance import JUDGED_AT_ROOT_KEY, SPLIT_PART_KEY
from sandbox_executor.review_intent_section import render_intent_section
from sandbox_executor.review_report import FindingRow

from tests.flow.review import test_acceptance_check
from tests.flow.review.test_acceptance_check import (
    LoopSetup,
    RecordingResolver,
    ScriptedCheck,
    _issue_body,
    run_loop,
    verdicts_reply,
)
from tests.flow.review.test_acceptance_resume import _approved_context, _fake_github, _init_repo
from tests.process_helpers import checked_git, write_json_lines
from tests.review_loop_stubs import _ensemble_ctx

RECORDED = json.loads((Path(__file__).parents[2] / "fixtures" / "split_flow_of_ci_shards.json").read_text("utf-8"))
PLAN_ROW, CHILD_INTENT, CRITERIA = RECORDED["plan_row"], RECORDED["child_intent"], RECORDED["criteria"]
PLAN_BRANCH, PARTS = CHILD_INTENT["target_branch"], PLAN_ROW["sub_intents"]
ROOT_INTENT = {"slug": "split-ci-test-jobs", "target_branch": "main", "work_item": CHILD_INTENT["work_item"]}
CHILD_HEAD = f"{CHILD_INTENT['branch']}/E-1798298885-ANA-G4N/_"
LEDGER = Path("holon-knowledge") / "ledger"
CARRIED_REVIEW_FINDING = "R25-F1"


@dataclass(frozen=True)
class Flow:
    repo: Path
    resolver: RecordingResolver
    check: ScriptedCheck
    result: dict[str, Any]
    context: Any

    @property
    def record(self) -> dict[str, Any]:
        return self.result["consensus"][ACCEPTANCE_RECORD_KEY]

    @property
    def log(self) -> str:
        return "\n".join(self.context.logs)

    @property
    def asked(self) -> list[list[str]]:
        return [call["criteria"] for call in self.check.calls]

    @property
    def summaries(self) -> list[list[str]]:
        return [[row.summary for row in batch] for batch in self.resolver.findings]


def _github(base: str | None, body: str) -> Callable[[list[str], str], subprocess.CompletedProcess[str]]:
    def run(args: list[str], _cwd: str) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["issue", "view"]:
            return subprocess.CompletedProcess(args, 0, json.dumps({"body": body, "comments": []}), "")
        assert args[:2] == ["pr", "view"] and args[-1] == "baseRefName"
        return subprocess.CompletedProcess(args, base is None, json.dumps({"baseRefName": base}), "")

    return run


def _finding(finding_id: str, summary: str) -> dict[str, Any]:
    row = {"id": finding_id, "severity": "important", "path": "", "line": None, "reviewers": []}
    return {**row, "summary": summary, "recommendation": "fix it"}


CARRIED = [_finding(f"ACC-025-{n}", f"Acceptance criterion unmet: {text}") for n, text in enumerate(CRITERIA, 1)]


@pytest.fixture
def review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Flow]:
    from sandbox_executor.flow.review import loop_iteration
    from sandbox_executor.review_target import ReviewTarget

    def run(
        intent: dict[str, Any],
        base: str | None,
        unmet: tuple[str, ...] = (),
        plan_rows: tuple[dict[str, Any], ...] = (PLAN_ROW,),
        **more: Any,
    ) -> Flow:
        repo = tmp_path / "repo"
        repo.mkdir()
        write_json_lines(repo / LEDGER / "plans.jsonl", list(plan_rows))
        write_json_lines(repo / LEDGER / "intents.jsonl", [intent])
        reviewed = ReviewTarget(raw=CHILD_HEAD, head_branch=CHILD_HEAD, head_sha="reviewed-head", pr_number=7)
        monkeypatch.setattr(loop_iteration, "_resolve_reviewed_target", lambda *_a, **_k: (reviewed, None))
        resolver, check = RecordingResolver(), ScriptedCheck(verdicts_reply(*unmet))
        setup = LoopSetup(
            resolver=resolver, max_iterations=2, cli=_github(base, more.pop("body", _issue_body(CRITERIA)))
        )
        setup.checkpoint = more.pop("checkpoint", None)
        execute_payload = more.pop("execute_payload", {})

        def context_with_execute(*args: Any, **fields: Any) -> Any:
            context = _ensemble_ctx(*args, **fields)
            context.stage_results["execute"].payload.update(execute_payload)
            return context

        monkeypatch.setattr(test_acceptance_check, "_ensemble_ctx", context_with_execute)
        result, context = run_loop(repo, check, setup, closing_issue=None, intent_data=dict(intent), **more)
        return Flow(repo, resolver, check, result, context)

    return run


def _saved_by_the_run_that_hit_the_cap() -> dict[str, Any]:
    verdicts = verdicts_reply(*CRITERIA)("reviewed-head", CRITERIA)["verdicts"]
    record = {"head_sha": "reviewed-head", "criteria": CRITERIA, "verdicts": verdicts}
    return {"approved": False, "status": "failed", ACCEPTANCE_RECORD_KEY: record}


def test_a_part_planned_without_owners_is_asked_no_criterion_and_names_each_as_judged_at_the_root(review: Any) -> None:
    flow = review(CHILD_INTENT, PLAN_BRANCH, unmet=tuple(CRITERIA))

    assert flow.result["consensus"]["approved"] is True
    assert (flow.asked, flow.resolver.findings) == ([], [])
    assert (flow.record["criteria"], flow.record["verdicts"], unmet_in_record(flow.record)) == ([], [], [])
    assert (flow.record[SPLIT_PART_KEY], flow.record[JUDGED_AT_ROOT_KEY]) == (PARTS[0]["slug"], CRITERIA)
    (named,) = [line for line in flow.context.logs if "judged at the root" in line]
    assert all(text in named for text in CRITERIA) and "criterion is met" not in flow.log


@pytest.mark.parametrize("amended", [False, True], ids=["resumed", "resumed-after-an-amendment"])
def test_a_resumed_part_does_not_build_the_criteria_an_earlier_run_saved_as_findings(
    review: Any, amended: bool
) -> None:
    carried = [*CARRIED, _finding(CARRIED_REVIEW_FINDING, "A defect in the change of this part")]
    before_the_amendment = {**CHILD_INTENT, "goal": PARTS[0]["goal"], "status": "created"}

    flow = review(
        CHILD_INTENT if amended else before_the_amendment,
        PLAN_BRANCH,
        unmet=tuple(CRITERIA),
        checkpoint=_saved_by_the_run_that_hit_the_cap(),
        carried_review_findings=carried,
        intent_amended=amended,
    )

    handed_over = [[row.id for row in batch] for batch in flow.resolver.findings]
    assert handed_over and all(batch == [CARRIED_REVIEW_FINDING] for batch in handed_over)
    assert flow.asked == [] and f"drops {len(CRITERIA)} carried acceptance finding(s)" in flow.log
    assert flow.record[JUDGED_AT_ROOT_KEY] == CRITERIA


OTHER_PLAN = {**PLAN_ROW, "plan_id": "P-1798298089-ANA-G4N"}
NOT_SPLIT = {key: value for key, value in PLAN_ROW.items() if key != "sub_intents"} | {
    "decomposition_decision": "execute"
}
UNREADABLE = {**PLAN_ROW, "sub_intents": [{"slug": 3}]}


@pytest.mark.parametrize(
    ("intent", "base", "plan_rows"),
    [
        (CHILD_INTENT, "main", (PLAN_ROW,)),
        (CHILD_INTENT, "", (PLAN_ROW,)),
        (CHILD_INTENT, PLAN_BRANCH, ()),
        (CHILD_INTENT, PLAN_BRANCH, (OTHER_PLAN,)),
        (CHILD_INTENT, PLAN_BRANCH, (PLAN_ROW, NOT_SPLIT)),
        (CHILD_INTENT, PLAN_BRANCH, (PLAN_ROW, UNREADABLE)),
        ({**CHILD_INTENT, "slug": "no-part-of-the-plan"}, PLAN_BRANCH, (PLAN_ROW,)),
        (ROOT_INTENT, "main", ()),
    ],
    ids=[
        "into-the-target-branch",
        "no-base-named",
        "no-plan-row",
        "row-of-another-plan",
        "plan-no-longer-split",
        "unreadable-plan-row",
        "unknown-part",
        "unsplit-flow",
    ],
)
def test_everything_is_asked_as_before_when_it_is_not_clearly_a_part(
    review: Any,
    monkeypatch: pytest.MonkeyPatch,
    intent: dict[str, Any],
    base: str,
    plan_rows: tuple[dict[str, Any], ...],
) -> None:
    from sandbox_executor.flow.review import acceptance_check

    monkeypatch.setattr(acceptance_check, "_fetched_branch_ref", lambda _repo, branch, _role: (branch, ""))

    flow = review(intent, base, unmet=(CRITERIA[0],), plan_rows=plan_rows)

    assert flow.asked == [CRITERIA]
    assert f"Acceptance criterion unmet: {CRITERIA[0]}" in flow.summaries[0]
    assert JUDGED_AT_ROOT_KEY not in flow.record and "judged at the root" not in flow.log


def test_an_unreadable_base_still_fails_the_check(review: Any) -> None:
    flow = review(CHILD_INTENT, None)

    assert flow.result["consensus"]["approved"] is False
    assert "the base branch of pull request #7 could not be read" in flow.result["consensus"]["acceptance_failure"]


@pytest.mark.parametrize("record_of_a_part", [False, True], ids=["no-record", "record-of-a-merged-part"])
def test_the_root_is_asked_everything_after_its_parts_merged_and_hands_each_unmet_criterion_to_a_resolver(
    review: Any, record_of_a_part: bool
) -> None:
    merged = [{"index": n, "slug": part["slug"], "status": "merged"} for n, part in enumerate(PARTS, 1)]
    execute = {"decomposed": True, "integrated": True, "plan_branch": PLAN_BRANCH, "sub_intents": PARTS}
    execute["children_progress"] = merged
    of_a_part = {"head_sha": "reviewed-head", "criteria": [], "verdicts": [], SPLIT_PART_KEY: PARTS[0]["slug"]}
    of_a_part[JUDGED_AT_ROOT_KEY] = CRITERIA
    saved = {"approved": False, ACCEPTANCE_RECORD_KEY: of_a_part} if record_of_a_part else None

    flow = review(ROOT_INTENT, "main", unmet=tuple(CRITERIA), execute_payload=execute, checkpoint=saved)

    assert flow.asked == [CRITERIA]
    assert flow.summaries[0] == [f"Acceptance criterion unmet: {text}" for text in CRITERIA]
    assert flow.result["consensus"]["approved"] is False
    assert [text for text, _reason in unmet_in_record(flow.record) or []] == CRITERIA
    assert JUDGED_AT_ROOT_KEY not in flow.record


def test_the_record_of_a_part_covers_its_own_head_and_no_review_into_the_target_branch(review: Any) -> None:
    flow = review(CHILD_INTENT, PLAN_BRANCH)
    checked_git(flow.repo, "init", "-q", "-b", "main")
    checked_git(flow.repo, "add", "holon-knowledge")
    checked_git(flow.repo, "commit", "-qm", "seed")
    head = checked_git(flow.repo, "rev-parse", "HEAD")
    record = {**flow.record, "head_sha": head}

    def covers(base: str) -> bool:
        from sandbox_executor.flow.github.adapter import GitHubAdapter

        def run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            if cmd[1:3] == ["pr", "checks"]:
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            answered = _github(base, _issue_body(CRITERIA))
            return subprocess.CompletedProcess(cmd, 1, "", "") if "headRefOid" in cmd else answered(cmd[1:], "")

        flow.context.stage_results["review"] = _review_stage({"base_branch": base, ACCEPTANCE_RECORD_KEY: record})
        github = GitHubAdapter(str(flow.repo), run=run, which=lambda _name: "/usr/bin/gh")
        return acceptance_record_covers_head(flow.context, str(flow.repo), head, github=github, pr_number="7")

    checked_git(flow.repo, "branch", PLAN_BRANCH)
    assert (covers(PLAN_BRANCH), covers("main")) == (True, False)


@pytest.mark.parametrize(
    ("intent", "base", "asked"),
    [(CHILD_INTENT, PLAN_BRANCH, []), (ROOT_INTENT, "main", [CRITERIA])],
    ids=["part", "root"],
)
def test_an_approved_head_that_is_resumed_without_a_record_follows_the_same_rule(
    tmp_path: Path, intent: dict[str, Any], base: str, asked: list[list[str]]
) -> None:
    repo, _head = _init_repo(tmp_path)
    checked_git(repo, "branch", PLAN_BRANCH, "main")
    write_json_lines(repo / LEDGER / "plans.jsonl", [PLAN_ROW])
    checked_git(repo, "add", "holon-knowledge")
    checked_git(repo, "commit", "-qm", "plan")
    context = _approved_context(repo, checked_git(repo, "rev-parse", "HEAD"))
    context.intent_data = dict(intent)
    context.stage_results["review"].payload["consensus"]["base_branch"] = base
    calls: list[list[str]] = []

    def judge(_context: Any, target: Any, criteria: list[str], _base: str) -> dict[str, Any]:
        calls.append(list(criteria))
        return verdicts_reply(*criteria)(target.head_sha, criteria)

    result = _run_engine_review_loop(
        context, github=_fake_github(repo, CRITERIA, pr_base=base), run_acceptance_check_fn=judge
    )

    is_part = not asked
    assert (calls, result["approved"]) == (asked, is_part)
    assert result["consensus"][ACCEPTANCE_RECORD_KEY].get(JUDGED_AT_ROOT_KEY) == (CRITERIA if is_part else None)
    assert ("judged at the root" in "\n".join(context.logs)) is is_part


def _review_stage(consensus: dict[str, Any]) -> Any:
    from sandbox_executor.flow import FlowStage, StageResult, StageStatus

    payload = {"consensus": consensus, "pr": {"pr_number": 7}}
    return StageResult(stage=FlowStage.REVIEW, status=StageStatus.APPROVED, payload=payload)


def _prompt_texts(repo: Path, intent: dict[str, Any]) -> tuple[str, str]:
    finding = FindingRow("R1-F1", "important", "scripts/a.py", 1, (1,), "Line 1 is wrong.", "Fix line 1.")
    resolver = _build_resolver_prompt(str(repo), f"{intent['branch']}/E-1/_", 1, [finding], "/tmp/dispositions.json")
    return render_intent_section(intent, str(repo)), resolver


@pytest.mark.parametrize("position", range(len(PARTS)))
def test_the_review_and_the_resolver_prompt_name_the_own_part_and_the_others(tmp_path: Path, position: int) -> None:
    own = PARTS[position]
    intent = {**CHILD_INTENT, "slug": own["slug"], "description": own["description"]}
    write_json_lines(tmp_path / LEDGER / "plans.jsonl", [PLAN_ROW])
    write_json_lines(tmp_path / LEDGER / "intents.jsonl", [intent])

    for text in _prompt_texts(tmp_path, intent):
        own_text, others = text.split("**Your part**", 1)[1].split("**Other parts**", 1)
        assert f"{own['slug']}: {own['description']}" in own_text
        for index, part in enumerate(PARTS):
            place = "earlier part" if index < position else "later part"
            listed = f"- {part['slug']} ({place}): {' '.join(part['description'].split())}"
            assert (listed in others) is (index != position)
        assert "Work that belongs to another part is not a finding" in others


def test_the_prompts_of_an_unsplit_flow_name_no_part(tmp_path: Path) -> None:
    intent = {**ROOT_INTENT, "branch": CHILD_INTENT["parent_intent_id"], "goal": "Split the jobs."}
    write_json_lines(tmp_path / LEDGER / "plans.jsonl", [PLAN_ROW])
    write_json_lines(tmp_path / LEDGER / "intents.jsonl", [intent])

    texts = _prompt_texts(tmp_path, intent)

    assert texts[0] == render_intent_section(intent)
    assert not any("**Your part**" in text or "**Other parts**" in text for text in texts)
