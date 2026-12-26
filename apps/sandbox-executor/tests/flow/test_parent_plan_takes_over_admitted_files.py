import copy
import json
from pathlib import Path

import pytest
from sandbox_executor.cli.commands._flow_amend_record import amendment_row, record_amendment_row
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow import FlowContext, PipelineEngine, StageStatus
from sandbox_executor.flow.git_refs import _append_ledger_row
from sandbox_executor.flow.in_flight import AdmissionUnavailable
from sandbox_executor.flow.stage5 import _check_stage5_readiness
from sandbox_executor.flow.stages import integration, parent_takeover, recorded_touch_sets
from sandbox_executor.flow.trusted_widenings import _record_accepted
from sandbox_executor.flow.whole_tree_ratchets import WHOLE_TREE_RATCHETS_CONFIG
from sandbox_executor.git_ref_helpers import _execution_parent_plan_branch
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.module_budget_guard import MODULE_BUDGET_CONFIG

from tests.flow.decomposition_fakes import NestedRoleAgents, decomposed_flow
from tests.flow.helpers import SUB_INTENT_LIST, _budget_context, _git

ADMITTED = "docs/admitted_for_a_child.md"
ONLY_PLANNED = "docs/listed_by_a_child_plan.md"
NOBODY = "docs/nobody_admitted.md"
NAMED = "docs/named_by_the_amendment.md"
UNDER_A_DIRECTORY = "notes/only_under_a_named_directory.md"
A_DIRECTORY, A_GLOB = "guides/", "handbook/*.md"
BRACKETED = "handbook/[a].md"
EXCLUDED = "docs/named_and_excluded.md"
RESERVED = "docs/named_and_reserved.md"
ONLY_IN_THE_CHECKPOINT = "docs/only_in_the_checkpoint.md"
CHILD_PLAN = (
    NAMED,
    A_DIRECTORY,
    A_GLOB,
    BRACKETED,
    UNDER_A_DIRECTORY,
    EXCLUDED,
    RESERVED,
    MODULE_BUDGET_CONFIG,
    WHOLE_TREE_RATCHETS_CONFIG,
)
AMENDED_SCOPE = [
    "src/app.py",
    f"{NAMED} (new)",
    A_DIRECTORY,
    A_GLOB,
    BRACKETED,
    "notes/",
    EXCLUDED,
    RESERVED,
    MODULE_BUDGET_CONFIG,
    WHOLE_TREE_RATCHETS_CONFIG,
]


def _run_split(flow_repos, tmp_path: Path, while_reviewing=None) -> FlowContext:
    host, origin = flow_repos
    agents = NestedRoleAgents(tmp_path, origin, plans=[(9.0, SUB_INTENT_LIST), (2.0, "")])
    context = _budget_context(host, agents, 5.0)
    context.skip_review = False
    with decomposed_flow(origin, tmp_path, review_status=StageStatus.APPROVED) as reviews:
        if while_reviewing is not None:
            reviews.while_reviewing = while_reviewing
        PipelineEngine(context).run()
    return context


def _sub_intent_plan_under_review(context: FlowContext) -> str | None:
    # why: the combined review of the parent calls the same hook, and writing its own plan would prove nothing.
    if str(context.execution_branch).count("/P-") < 2:
        return None
    return str(_execution_parent_plan_branch(str(context.execution_branch)))


def _widen_the_child(context: FlowContext, _number: int) -> None:
    child_plan = _sub_intent_plan_under_review(context)
    if child_plan is None:
        return
    assert recorded_touch_sets._record_host_widening(context, child_plan, [ADMITTED], "review widening") is None


def _list_in_the_child_plan(context: FlowContext, _number: int) -> None:
    child_plan = _sub_intent_plan_under_review(context)
    if child_plan is None:
        return
    plan_id = recorded_touch_sets._plan_key(child_plan)
    _record_accepted(context.target_worktree, plan_id, [{"path": "src/app.py"}, {"path": ONLY_PLANNED}], "run")


def _execution_rows(context: FlowContext) -> str:
    _git(Path(context.target_worktree), "fetch", "-q", "origin")
    ref = f"refs/remotes/origin/{context.execution_branch}"
    return json.dumps(list(read_merged_rows_at_ref(context.target_worktree, ref, "executions.jsonl")))


def test_the_parent_plan_of_a_split_takes_over_a_file_admitted_for_a_child(flow_repos, tmp_path):
    context = _run_split(flow_repos, tmp_path, _widen_the_child)

    assert context.stage_results["execute"].status == StageStatus.SUCCESS
    assert _check_stage5_readiness(context, pr_diff_files=["src/app.py", ADMITTED, NOBODY]).out_of_scope_files == (
        NOBODY,
    )
    taken = context.stage_results["execute"].payload["inherited_touch_set"]
    assert {item["path"] for item in taken} == {ADMITTED}
    assert all(item["sub_intent"] and item["plan_id"] and item["rule"] == "admitted_widening" for item in taken)
    assert '"inherited_touch_set"' in _execution_rows(context)


def test_a_file_only_listed_by_a_child_plan_stays_refused(flow_repos, tmp_path):
    context = _run_split(flow_repos, tmp_path, _list_in_the_child_plan)

    assert context.stage_results["execute"].status == StageStatus.SUCCESS
    assert _check_stage5_readiness(context, pr_diff_files=["src/app.py", ONLY_PLANNED]).out_of_scope_files == (
        ONLY_PLANNED,
    )
    assert "inherited_touch_set" not in context.stage_results["execute"].payload
    assert "inherited_touch_set" not in _execution_rows(context)


def test_only_a_sub_intent_of_this_plan_is_taken_over_and_never_on_a_dry_run(flow_repos, tmp_path, monkeypatch):
    context = _run_split(flow_repos, tmp_path)
    plan_branch = str(context.plan_branch)
    nested = f"{plan_branch.removesuffix('_')}P-5-A-B/E-6-A-B/_"
    foreign = "I-9-other/P-2-A-B/P-77-A-B/E-6-A-B/_"
    for execution_branch, path in ((nested, ADMITTED), (foreign, NOBODY)):
        child_plan = str(_execution_parent_plan_branch(execution_branch))
        assert recorded_touch_sets._record_host_widening(context, child_plan, [path], "review widening") is None
    children = [{"slug": "other", "execution_branch": foreign}, {"slug": "own", "execution_branch": nested}]

    context.dry_run = True
    assert parent_takeover._take_over_child_files(context, plan_branch, children) == (None, [])
    context.dry_run = False
    assert _check_stage5_readiness(context, pr_diff_files=[ADMITTED, NOBODY]).out_of_scope_files == (ADMITTED, NOBODY)
    with monkeypatch.context() as broken:
        broken.setattr(parent_takeover, "_record_host_widening", lambda *_args: "disk full")
        assert parent_takeover._take_over_child_files(context, plan_branch, children) == ("disk full", [])
    error, taken = parent_takeover._take_over_child_files(context, plan_branch, children)

    assert (error, [item["path"] for item in taken]) == (None, [ADMITTED])
    # why: a run killed before the ledger row takes over again on resume and must still report the evidence.
    assert parent_takeover._take_over_child_files(context, plan_branch, children) == (None, taken)
    assert _check_stage5_readiness(context, pr_diff_files=[ADMITTED, NOBODY]).out_of_scope_files == (NOBODY,)


def test_stage_3_fails_when_the_take_over_cannot_be_recorded(flow_repos, tmp_path, monkeypatch):
    monkeypatch.setattr(integration, "_take_over_child_files", lambda *_args: ("disk full", []))

    context = _run_split(flow_repos, tmp_path)

    assert context.stage_results["execute"].status == StageStatus.FAILED
    assert "disk full" in str(context.stage_results["execute"].error)


def _forge_amendment_row(context: FlowContext, row: dict) -> None:
    forged = {**row, "ledger_revision": 99}
    assert _append_ledger_row(context, str(context.intent_branch), "intents.jsonl", forged, "forged row") is None


def _split_with_amendment(flow_repos, tmp_path: Path, *amendments: dict, record=record_amendment_row) -> FlowContext:
    host, origin = flow_repos
    agents = NestedRoleAgents(tmp_path, origin, plans=[(9.0, SUB_INTENT_LIST), (2.0, "")])
    context = _budget_context(host, agents, 5.0)
    context.skip_review = False
    recorded = []

    def amend_while_the_child_is_reviewed(child: FlowContext, _number: int) -> None:
        child_plan = _sub_intent_plan_under_review(child)
        if child_plan is None:
            return
        plan_id = recorded_touch_sets._plan_key(child_plan)
        entries = [{"path": path} for path in ("src/app.py", *CHILD_PLAN, ONLY_IN_THE_CHECKPOINT)]
        _record_accepted(child.target_worktree, plan_id, entries, "run")
        if recorded:
            return
        for number, fields in enumerate(amendments):
            stamp = f"2026-12-26T00:0{number}:00Z"
            row = amendment_row(str(context.intent_branch), context.intent_data, fields, stamp)
            amending = copy.copy(context)
            amending.execution_branch = None
            record(amending, row)
        context.intent_data["scope"] = [*AMENDED_SCOPE, ONLY_IN_THE_CHECKPOINT]
        recorded.append(True)

    with decomposed_flow(origin, tmp_path, review_status=StageStatus.APPROVED) as reviews:
        reviews.while_reviewing = amend_while_the_child_is_reviewed
        PipelineEngine(context).run()
    assert recorded and context.stage_results["execute"].status == StageStatus.SUCCESS
    return context


def _amended(**fields) -> dict:
    return {"scope": AMENDED_SCOPE, "out_of_scope": [EXCLUDED], "reserved": [RESERVED], **fields}


def _inherited(context: FlowContext) -> dict[str, str]:
    taken = context.stage_results["execute"].payload.get("inherited_touch_set", [])
    return {item["path"]: item["rule"] for item in taken}


@pytest.mark.parametrize(
    ("extra_fields", "files"),
    [({}, {NAMED}), ({"module_budget_change": "maintainer: raise it"}, {NAMED, MODULE_BUDGET_CONFIG})],
)
def test_a_child_plan_file_named_in_the_amended_scope_is_taken_over(flow_repos, tmp_path, extra_fields, files):
    context = _split_with_amendment(flow_repos, tmp_path, _amended(**extra_fields))

    assert _inherited(context) == dict.fromkeys(files, "sub_intent_plan_file_named_in_amended_scope")
    assert _check_stage5_readiness(context, pr_diff_files=[NAMED, NOBODY]).out_of_scope_files == (NOBODY,)
    assert '"rule": "sub_intent_plan_file_named_in_amended_scope"' in _execution_rows(context)


@pytest.mark.parametrize(
    ("amendments", "record"),
    [
        ((), record_amendment_row),
        ((_amended(),), _forge_amendment_row),
        ((_amended(), {"scope": ["src/app.py"]}), record_amendment_row),
    ],
    ids=["no_amendment", "forged_ledger_row", "withdrawn_by_a_later_amendment"],
)
def test_nothing_is_taken_over_without_a_standing_host_record(flow_repos, tmp_path, amendments, record):
    context = _split_with_amendment(flow_repos, tmp_path, *amendments, record=record)

    assert _inherited(context) == {}
    assert _check_stage5_readiness(context, pr_diff_files=[NAMED]).out_of_scope_files == (NAMED,)


def test_an_amendment_whose_scope_cannot_be_recorded_on_the_host_is_refused(flow_repos, tmp_path, monkeypatch):
    context = _run_split(flow_repos, tmp_path)

    def unwritable(*_args):
        raise OSError("disk full")

    monkeypatch.setattr(recorded_touch_sets, "_record_amended_intent", unwritable)
    row = amendment_row(str(context.intent_branch), context.intent_data, _amended(), "2026-12-26T00:00:00Z")

    with pytest.raises(CliRefusal, match="disk full"):
        record_amendment_row(context, row)


def test_a_host_record_of_another_flow_an_excluded_file_or_no_ratchet_list_names_nothing(
    flow_repos, tmp_path, monkeypatch
):
    context = _run_split(flow_repos, tmp_path)
    row = amendment_row(str(context.intent_branch), context.intent_data, _amended(), "2026-12-26T00:00:00Z")
    record_amendment_row(context, row)
    assert NAMED in parent_takeover._files_named_by_amendment(context)

    of_another_flow = copy.copy(context)
    of_another_flow.intent_branch = "I-9-other/_"
    assert parent_takeover._files_named_by_amendment(of_another_flow) == frozenset()
    excluded_in_the_checkpoint = copy.copy(context)
    excluded_in_the_checkpoint.intent_data = {**context.intent_data, "out_of_scope": [NAMED]}
    assert NAMED not in parent_takeover._files_named_by_amendment(excluded_in_the_checkpoint)
    unavailable = AdmissionUnavailable("broken list")
    monkeypatch.setattr(parent_takeover, "load_whole_tree_ratchets", lambda *_args: unavailable)
    assert parent_takeover._files_named_by_amendment(context) == frozenset()
    assert any("broken list" in str(line) for line in context.logs)
