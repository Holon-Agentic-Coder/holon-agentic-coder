from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import stage5
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.host_flow_records import _split_record
from sandbox_executor.flow.stages.flow_start_record import _new_start_key, _write_flow_start_record
from sandbox_executor.flow.stages.part_merge_record import (
    _mark_part_merges_recorded,
    _part_merge_record,
    _record_part_merge,
)
from sandbox_executor.flow.target_probe import TargetProbe
from sandbox_executor.flow.target_sync import sync_with_target
from sandbox_executor.flow.target_sync_result import CodeResolution, SyncBoundary, SyncRequest
from sandbox_executor.plan_paths import plan_file_for_branch

from tests.flow.test_stage5_target_content import (
    EXECUTION_BRANCH,
    OWN,
    PART,
    PLAN_BRANCH,
    _commit,
    _context,
    _git,
)
from tests.flow.test_stage5_target_content import repo as repo

PART2 = "I-1-demo/P-2-ANA-G4N/P-6-ANA-G4N/_"
PART_EXEC = "I-1-demo/P-2-ANA-G4N/P-4-ANA-G4N/E-5-ANA-G4N/_"
PART2_EXEC = "I-1-demo/P-2-ANA-G4N/P-6-ANA-G4N/E-7-ANA-G4N/_"
SUBPART = "I-1-demo/P-2-ANA-G4N/P-4-ANA-G4N/P-8-ANA-G4N/_"
SUBPART_EXEC = "I-1-demo/P-2-ANA-G4N/P-4-ANA-G4N/P-8-ANA-G4N/E-9-ANA-G4N/_"
HIDDEN = "src/hidden.py"
PART1_FILE = "src/part_one.py"
PART2_FILE = "src/part_two.py"
RESOLVED_FILE = "tests/test_resolved.py"


def _expand_prefixed(items: tuple[str, ...]) -> list[str]:
    prefix_map = {
        "src:": "apps/sandbox-executor/src/sandbox_executor/",
        "tests:": "apps/sandbox-executor/tests/",
    }
    expanded: list[str] = []
    for item in items:
        for prefix, root in prefix_map.items():
            if item.startswith(prefix):
                expanded.append(root + item[len(prefix) :])
                break
    return expanded


HEALTHY_SPLITS: dict[str, dict[str, Any]] = {
    "healthy_split_one": {
        "touch_set": (
            "src:entrypoint/executor/self_check.py",
            "src:entrypoint/executor/self_check_constructs.py",
            "src:entrypoint/executor/self_check_constraint_wording.py",
            "src:entrypoint/executor/self_check_python_constructs.py",
            "src:entrypoint/executor/self_check_base_tests.py",
            "src:entrypoint/executor/self_check_test_reach.py",
            "src:entrypoint/executor/self_check_skipped_cases.py",
            "tests:test_executor_self_check.py",
            "tests:test_executor_self_check_constructs_misses.py",
            "tests:test_executor_self_check_verdict_misses.py",
        ),
        "parts": 2,
        "part_files": (
            "src:entrypoint/executor/self_check_plan_tip.py",
            "tests:test_executor_self_check_gaps.py",
            "tests:test_executor_self_check_test_runs.py",
        ),
    },
    "healthy_split_two": {
        "touch_set": (
            "src:flow/review/acceptance_check.py",
            "src:entrypoint/acceptance_check.py",
            "src:cli/commands/_flow_terminal_evidence.py",
            "src:flow/review/loop_iteration.py",
            "tests:flow/review/test_acceptance_check_loop.py",
            "tests:cli/test_flow_terminal_acceptance_replays.py",
            "src:flow/review/acceptance_resume.py",
            "tests:flow/review/test_acceptance_resume.py",
        ),
        "parts": 4,
        "part_files": (
            "src:acceptance_contract.py",
            "src:cli/commands/_flow_resume_guard.py",
            "src:cli/commands/_flow_terminal_acceptance.py",
            "src:cli/commands/_flow_terminal_acceptance_failure.py",
            "src:cli/commands/_flow_terminal_attestation.py",
            "src:cli/commands/_flow_terminal_closing.py",
            "src:cli/commands/_flow_terminal_pr_section.py",
            "src:cli/commands/_flow_terminal_record.py",
            "src:entrypoint/review_loop.py",
            "src:entrypoint/review_loop_args.py",
            "src:entrypoint/review_loop_resolver.py",
            "src:flow/github/pr_halt.py",
            "src:flow/github/pr_halt_classify.py",
            "src:flow/issue_criteria.py",
            "src:flow/lazy_exports.json",
            "src:flow/review/acceptance_verdict.py",
            "src:flow/review/loop.py",
            "src:flow/review/loop_finalize.py",
            "src:flow/review/loop_resolver_step.py",
            "src:flow/review/loop_runtime.py",
            "src:flow/review/loop_state.py",
            "tests:cli/acceptance_record_support.py",
            "tests:cli/conftest.py",
            "tests:cli/test_flow_resume_guard.py",
            "tests:cli/test_flow_terminal_acceptance.py",
            "tests:cli/test_flow_terminal_card_move.py",
            "tests:cli/test_flow_terminal_evidence.py",
            "tests:cli/test_flow_terminal_lower_bound.py",
            "tests:cli/test_flow_terminal_record.py",
            "tests:cli/test_flow_terminal_release.py",
            "tests:flow/github/test_pr_halt_classify.py",
            "tests:flow/github/test_pr_hold_unverified_final_head.py",
            "tests:flow/review/test_acceptance_check.py",
            "tests:test_acceptance_check_entrypoint.py",
        ),
    },
    "healthy_split_three": {
        "touch_set": (
            "src:cli/commands/_flow_amend_record.py",
            "src:entrypoint/planner.py",
            "src:ledger/merged.py",
            "src:calibration_predicted.py",
            "src:ledger/plan_revisions.py",
            "src:flow/ledger_duplicate_repair.py",
            "tests:test_amendment_row_written_once.py",
            "tests:test_plan_revision_across_branches.py",
            "tests:flow/test_amended_widening_calibration.py",
            "tests:flow/test_ledger_duplicate_repair.py",
        ),
        "parts": 4,
        "part_files": (
            "src:flow/review/loop_resolver_step.py",
            "src:flow/review/plan_correction_facts.py",
            "src:flow/stages/branch_checkout.py",
            "src:flow/stages/plan_decision.py",
            "src:flow/stages/touch_set_widening.py",
            "src:flow/stages/widened_plan_row_write.py",
            "src:ledger/query.py",
            "src:out_of_touch_set_evidence.py",
            "src:plan_metric_fields.py",
            "tests:cli/test_flow_amend_record.py",
            "tests:flow/review/test_loop_out_of_touch_set.py",
            "tests:flow/test_preserve_passing_execution_replan.py",
            "tests:test_ledger_merged_reader.py",
            "tests:test_ledger_promote.py",
            "tests:test_out_of_touch_set_evidence.py",
            "tests:test_self_doc_modules.py",
        ),
    },
}


def _init_marked_split(repo: Path, parts: list[str] | None = None) -> None:
    parent_intent = {"branch": "I-1-demo", "slug": "demo", "target_branch": "main"}
    _write_flow_start_record(str(repo), _new_start_key(str(repo), parent_intent), "main")
    _split_record(str(repo), PLAN_BRANCH).write(parts or [PART, PART2])
    _mark_part_merges_recorded(str(repo), PLAN_BRANCH)


def _merge_part_into_plan(
    repo: Path,
    exec_branch: str,
    files: dict[str, str],
    *,
    mode: str = "merge",
    record: bool = True,
) -> str:
    plan_branch = PLAN_BRANCH
    _git(repo, "checkout", "-q", "-B", exec_branch, plan_branch)
    for path, content in files.items():
        _commit(repo, path, content)
    _git(repo, "checkout", "-q", plan_branch)
    if mode == "merge":
        _git(repo, "merge", "-q", "--no-ff", "-m", f"merge {exec_branch}", exec_branch)
    else:
        _git(repo, "merge", "-q", "--squash", exec_branch)
        _git(repo, "commit", "-q", "-m", f"squash {exec_branch}")
    sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "-q", "origin", plan_branch)
    if record:
        _record_part_merge(str(repo), plan_branch, sha)
    return sha


def _move_plan_branch_on_origin(repo: Path, target_plan: str, head_branch: str, placement: str) -> None:
    head_sha = _git(repo, "rev-parse", head_branch)
    if placement == "at_change":
        _git(repo, "branch", "-f", target_plan, head_sha)
    elif placement == "past_reverted":
        _git(repo, "checkout", "-q", "-B", target_plan, head_sha)
        _git(repo, "rm", "-q", "--", HIDDEN)
        _git(repo, "commit", "-q", "-m", "revert hidden")
    elif placement == "joined_merge":
        _git(repo, "checkout", "-q", target_plan)
        _git(repo, "merge", "-q", "--no-ff", "-m", "join hidden", head_sha)
    _git(repo, "push", "-q", "origin", target_plan)
    _git(repo, "checkout", "-q", head_branch)


@pytest.mark.parametrize("placement", ["at_change", "past_reverted", "joined_merge"])
def test_part_stage5_names_out_of_scope_file_when_parent_plan_moved(repo: Path, placement: str) -> None:
    _init_marked_split(repo)
    _git(repo, "checkout", "-q", "-B", PART, PLAN_BRANCH)
    _git(repo, "push", "-q", "origin", PART)
    _git(repo, "checkout", "-q", "-B", PART_EXEC, PART)
    _commit(repo, PART1_FILE, "part one\n")
    _commit(repo, HIDDEN, "hidden\n")
    _move_plan_branch_on_origin(repo, PLAN_BRANCH, PART_EXEC, placement)
    _git(repo, "branch", "-f", PART, PLAN_BRANCH)
    _git(repo, "push", "-q", "origin", PART)

    part_intent = {"branch": PART, "parent_intent_id": "I-1-demo", "target_branch": PLAN_BRANCH, "scope": [PART1_FILE]}
    _write_flow_start_record(str(repo), _new_start_key(str(repo), part_intent), PLAN_BRANCH)
    context = FlowContext(
        target_worktree=str(repo), plan_branch=PART, execution_branch=PART_EXEC, intent_data=part_intent
    )

    readiness = stage5._check_stage5_readiness(context)

    assert (readiness.ready, readiness.out_of_scope_files) == (False, (HIDDEN,))


@pytest.mark.parametrize("placement", ["at_change", "past_reverted", "joined_merge"])
def test_nested_split_part_stage5_names_out_of_scope_file_without_intent_data(repo: Path, placement: str) -> None:
    _init_marked_split(repo)
    _git(repo, "checkout", "-q", "-B", PART, PLAN_BRANCH)
    _git(repo, "push", "-q", "origin", PART)
    part_intent = {"branch": PART, "parent_intent_id": "I-1-demo", "target_branch": PLAN_BRANCH}
    _write_flow_start_record(str(repo), _new_start_key(str(repo), part_intent), PLAN_BRANCH)
    _split_record(str(repo), PART).write([SUBPART])
    _mark_part_merges_recorded(str(repo), PART)

    _git(repo, "checkout", "-q", "-B", SUBPART, PART)
    _git(repo, "push", "-q", "origin", SUBPART)
    _git(repo, "checkout", "-q", "-B", SUBPART_EXEC, SUBPART)
    _commit(repo, PART1_FILE, "subpart\n")
    _commit(repo, HIDDEN, "nested hidden\n")
    _move_plan_branch_on_origin(repo, PART, SUBPART_EXEC, placement)
    _git(repo, "branch", "-f", SUBPART, PART)
    _git(repo, "push", "-q", "origin", SUBPART)

    subpart_intent = {"branch": SUBPART, "parent_intent_id": "I-1-demo", "target_branch": PART}
    _write_flow_start_record(str(repo), _new_start_key(str(repo), subpart_intent), PART)
    branch_only = FlowContext(target_worktree=str(repo), execution_branch=SUBPART_EXEC)
    files, _head, error = stage5._stage5_diff_files(branch_only)
    assert error is None
    assert HIDDEN in files

    scoped = FlowContext(
        target_worktree=str(repo),
        plan_branch=SUBPART,
        execution_branch=SUBPART_EXEC,
        intent_data={**subpart_intent, "scope": [PART1_FILE]},
    )
    readiness = stage5._check_stage5_readiness(scoped)
    assert (readiness.ready, readiness.out_of_scope_files) == (False, (HIDDEN,))


def test_part_editing_file_from_earlier_merged_part_outside_its_touch_set_is_named(repo: Path) -> None:
    _init_marked_split(repo)
    _merge_part_into_plan(repo, PART_EXEC, {PART1_FILE: "from part one\n"})

    _git(repo, "checkout", "-q", "-B", PART2, PLAN_BRANCH)
    _git(repo, "push", "-q", "origin", PART2)
    _git(repo, "checkout", "-q", "-B", PART2_EXEC, PART2)
    _commit(repo, PART2_FILE, "from part two\n")
    _commit(repo, PART1_FILE, "edited by part two\n")

    part2_intent = {
        "branch": PART2,
        "parent_intent_id": "I-1-demo",
        "target_branch": PLAN_BRANCH,
        "scope": [PART2_FILE],
    }
    _write_flow_start_record(str(repo), _new_start_key(str(repo), part2_intent), PLAN_BRANCH)
    context = FlowContext(
        target_worktree=str(repo), plan_branch=PART2, execution_branch=PART2_EXEC, intent_data=part2_intent
    )

    readiness = stage5._check_stage5_readiness(context)

    assert (readiness.ready, readiness.out_of_scope_files) == (False, (PART1_FILE,))


@pytest.mark.parametrize("mode", ["merge", "squash"])
def test_parent_stage5_admits_files_from_recorded_merged_parts(repo: Path, mode: str) -> None:
    _init_marked_split(repo)
    _merge_part_into_plan(repo, PART_EXEC, {PART1_FILE: "part one\n"}, mode=mode)
    _merge_part_into_plan(repo, PART2_EXEC, {PART2_FILE: "part two\n"}, mode=mode)
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)
    _git(repo, "merge", "-q", "--no-ff", "-m", "integrate parts", PLAN_BRANCH)

    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN]))

    assert (readiness.ready, readiness.out_of_scope_files) == (True, ())


@pytest.mark.parametrize("artifact_kind", ["plan", "ledger", "checkpoint"])
def test_parent_stage5_refuses_unrecorded_part_file_named_only_in_agent_writable_state(
    repo: Path, artifact_kind: str
) -> None:
    _init_marked_split(repo)
    _merge_part_into_plan(repo, PART_EXEC, {PART1_FILE: "unrecorded\n"}, record=False)
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)
    _git(repo, "merge", "-q", "--no-ff", "-m", "integrate unrecorded part", PLAN_BRANCH)

    context = _context(repo, scope=[OWN])
    if artifact_kind == "plan":
        _commit(repo, plan_file_for_branch(PART), f"## Touch Set\n\n- `{PART1_FILE}`\n")
    elif artifact_kind == "ledger":
        _commit(repo, "holon-knowledge/ledger/executions.jsonl", json.dumps({"files": [PART1_FILE]}) + "\n")
    else:
        payload = {"decomposed": True, "plan_branch": PLAN_BRANCH, "children_progress": [{"files": [PART1_FILE]}]}
        context.stage_results[FlowStage.EXECUTE.value] = StageResult(
            stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, payload=payload
        )

    readiness = stage5._check_stage5_readiness(context)

    assert (readiness.ready, readiness.out_of_scope_files) == (False, (PART1_FILE,))


def test_parent_stage5_refuses_commit_pushed_between_two_recorded_parts(repo: Path) -> None:
    _init_marked_split(repo)
    _merge_part_into_plan(repo, PART_EXEC, {PART1_FILE: "part one\n"})
    _git(repo, "checkout", "-q", PLAN_BRANCH)
    _commit(repo, HIDDEN, "sneaked between parts\n")
    _git(repo, "push", "-q", "origin", PLAN_BRANCH)
    _merge_part_into_plan(repo, PART2_EXEC, {PART2_FILE: "part two\n"})
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)
    _git(repo, "merge", "-q", "--no-ff", "-m", "integrate parts", PLAN_BRANCH)

    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN]))

    assert (readiness.ready, readiness.out_of_scope_files) == (False, (HIDDEN,))


def test_parent_stage5_refuses_file_changed_again_after_recorded_part_merge(repo: Path) -> None:
    _init_marked_split(repo)
    _merge_part_into_plan(repo, PART_EXEC, {PART1_FILE: "part one\n"})
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)
    _git(repo, "merge", "-q", "--no-ff", "-m", "integrate parts", PLAN_BRANCH)
    _commit(repo, PART1_FILE, "changed after recorded merge\n")

    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN]))

    assert (readiness.ready, readiness.out_of_scope_files) == (False, (PART1_FILE,))


@pytest.mark.parametrize("damage", ["corrupt_json", "open_mode", "non_regular"])
def test_unreadable_part_merge_record_makes_stage5_not_ready_without_leaking_path(repo: Path, damage: str) -> None:
    _init_marked_split(repo)
    record_file = (
        Path(os.environ["HOME"])
        / ".holon"
        / "flow-trust"
        / "flow-part-merges"
        / _part_merge_record(str(repo), PLAN_BRANCH).file_name
    )
    if damage == "corrupt_json":
        record_file.write_text("{")
    elif damage == "open_mode":
        record_file.chmod(0o644)
    else:
        record_file.unlink()
        record_file.mkdir()

    try:
        readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN]))
    finally:
        if damage == "open_mode":
            record_file.chmod(0o600)

    detail = str(readiness.detail)
    assert (readiness.ready, readiness.out_of_scope_files) == (False, ())
    assert PLAN_BRANCH.removesuffix("/_") in detail
    assert "cannot be read" in detail
    assert str(repo.parent) not in detail and "flow-trust" not in detail


@pytest.mark.parametrize("case_name", HEALTHY_SPLITS.keys())
def test_healthy_historical_split_parents_are_ready_with_recorded_part_merges(repo: Path, case_name: str) -> None:
    spec = HEALTHY_SPLITS[case_name]
    touch_set = _expand_prefixed(spec["touch_set"])
    part_files = _expand_prefixed(spec["part_files"])
    num_parts = int(spec["parts"])
    part_branches = [f"I-1-demo/P-2-ANA-G4N/P-{10 + idx}-ANA-G4N/_" for idx in range(num_parts)]
    _init_marked_split(repo, parts=part_branches)

    for idx, part_branch in enumerate(part_branches):
        slice_files = part_files[idx::num_parts]
        exec_branch = part_branch.removesuffix("_") + f"E-{20 + idx}-ANA-G4N/_"
        _merge_part_into_plan(repo, exec_branch, dict.fromkeys(slice_files, f"part {idx}\n"))

    _git(repo, "checkout", "-q", EXECUTION_BRANCH)
    _git(repo, "merge", "-q", "--no-ff", "-m", "integrate healthy split", PLAN_BRANCH)
    for path in touch_set:
        _commit(repo, path, f"parent {case_name}\n")

    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN, *touch_set]))

    assert (readiness.ready, readiness.out_of_scope_files) == (True, ())


def test_parent_and_part_are_ready_after_automatic_target_merge(repo: Path) -> None:
    _init_marked_split(repo)
    _merge_part_into_plan(repo, PART_EXEC, {PART1_FILE: "part one\n"})
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "src/upstream.py", "from main\n")
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "checkout", "-q", PLAN_BRANCH)
    _git(repo, "merge", "-q", "--no-ff", "-m", "sync: merge main", "main")
    _git(repo, "push", "-q", "origin", PLAN_BRANCH)

    _git(repo, "checkout", "-q", "-B", PART2, PLAN_BRANCH)
    _git(repo, "push", "-q", "origin", PART2)
    _git(repo, "checkout", "-q", "-B", PART2_EXEC, PART2)
    _commit(repo, PART2_FILE, "part two\n")
    part2_intent = {
        "branch": PART2,
        "parent_intent_id": "I-1-demo",
        "target_branch": PLAN_BRANCH,
        "scope": [PART2_FILE],
    }
    _write_flow_start_record(str(repo), _new_start_key(str(repo), part2_intent), PLAN_BRANCH)
    part_ctx = FlowContext(
        target_worktree=str(repo), plan_branch=PART2, execution_branch=PART2_EXEC, intent_data=part2_intent
    )
    assert stage5._check_stage5_readiness(part_ctx).ready

    _git(repo, "checkout", "-q", EXECUTION_BRANCH)
    _git(repo, "merge", "-q", "--no-ff", "-m", "integrate synced plan", PLAN_BRANCH)
    assert stage5._check_stage5_readiness(_context(repo, scope=[OWN])).ready


def test_parent_and_part_are_ready_after_host_recorded_conflict_resolution(repo: Path) -> None:
    _init_marked_split(repo)
    _git(repo, "checkout", "-q", "main")
    _commit(repo, RESOLVED_FILE, "base\n")
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "checkout", "-q", PLAN_BRANCH)
    _git(repo, "merge", "-q", "--no-ff", "-m", "sync base", "main")
    _git(repo, "push", "-q", "origin", PLAN_BRANCH)
    _merge_part_into_plan(repo, PART_EXEC, {PART1_FILE: "part one\n", RESOLVED_FILE: "part one\n"})

    _git(repo, "checkout", "-q", "main")
    _commit(repo, RESOLVED_FILE, "main change\n")
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "checkout", "-q", PLAN_BRANCH)

    def resolve_conflict(worktree: str, code_paths: list[str], _probe: TargetProbe) -> CodeResolution:
        for path in code_paths:
            (Path(worktree) / path).write_text("resolved by host\n")
            _git(Path(worktree), "add", "--", path)
        return CodeResolution(resolved=True, tier="fake", attempts=1, test_result="passed")

    request = SyncRequest(
        str(repo),
        PLAN_BRANCH,
        "main",
        "execute",
        SyncBoundary.STAGE_START,
        str(repo / "holon-knowledge/ledger/executions.jsonl"),
        "E-3-ANA-G4N",
        code_resolver=resolve_conflict,
    )
    synced = sync_with_target(request)
    assert synced.status == "merged"

    _git(repo, "checkout", "-q", "-B", PART2, PLAN_BRANCH)
    _git(repo, "push", "-q", "origin", PART2)
    _git(repo, "checkout", "-q", "-B", PART2_EXEC, PART2)
    _commit(repo, PART2_FILE, "part two\n")
    part2_intent = {
        "branch": PART2,
        "parent_intent_id": "I-1-demo",
        "target_branch": PLAN_BRANCH,
        "scope": [PART2_FILE],
    }
    _write_flow_start_record(str(repo), _new_start_key(str(repo), part2_intent), PLAN_BRANCH)
    part_ctx = FlowContext(
        target_worktree=str(repo), plan_branch=PART2, execution_branch=PART2_EXEC, intent_data=part2_intent
    )
    assert stage5._check_stage5_readiness(part_ctx).ready

    _git(repo, "checkout", "-q", EXECUTION_BRANCH)
    _git(repo, "merge", "-q", "--no-ff", "-m", "integrate resolved plan", PLAN_BRANCH)
    assert stage5._check_stage5_readiness(_context(repo, scope=[OWN])).ready


def test_pre_change_split_without_part_merge_mark_keeps_present_rule(repo: Path) -> None:
    parent_intent = {"branch": "I-1-demo", "slug": "demo", "target_branch": "main"}
    _write_flow_start_record(str(repo), _new_start_key(str(repo), parent_intent), "main")
    _split_record(str(repo), PLAN_BRANCH).write([PART])
    _merge_part_into_plan(repo, PART_EXEC, {PART1_FILE: "pre-change part\n"}, record=False)
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)
    _git(repo, "merge", "-q", "--no-ff", "-m", "integrate pre-change plan", PLAN_BRANCH)

    files, _head, error = stage5._stage5_diff_files(_context(repo, scope=[OWN]))

    assert error is None
    assert files == [OWN]


def test_calibrate_branch_only_context_omits_earlier_part_files_and_reports_own_out_of_scope(repo: Path) -> None:
    _init_marked_split(repo)
    _merge_part_into_plan(repo, PART_EXEC, {PART1_FILE: "part one\n"})

    _git(repo, "checkout", "-q", "-B", PART2, PLAN_BRANCH)
    plan_path = plan_file_for_branch(PART2)
    _commit(repo, plan_path, f"# Plan\n\n## Touch Set\n\n- `{PART2_FILE}`\n")
    plan_row = {
        "plan_id": "P-6-ANA-G4N",
        "intent_branch": "I-1-demo/P-2-ANA-G4N",
        "plan_file": plan_path,
        "touch_set": [PART2_FILE],
    }
    _commit(repo, "holon-knowledge/ledger/plans.jsonl", json.dumps(plan_row) + "\n")
    _git(repo, "push", "-q", "origin", PART2)
    part2_intent = {"branch": PART2, "parent_intent_id": "I-1-demo", "target_branch": PLAN_BRANCH}
    _write_flow_start_record(str(repo), _new_start_key(str(repo), part2_intent), PLAN_BRANCH)

    _git(repo, "checkout", "-q", "-B", PART2_EXEC, PART2)
    _commit(repo, PART2_FILE, "part two\n")

    calibrate_ctx = FlowContext(target_worktree=str(repo), execution_branch=PART2_EXEC)
    clean = stage5._check_stage5_readiness(calibrate_ctx)
    assert (clean.ready, clean.out_of_scope_files) == (True, ())

    _commit(repo, HIDDEN, "outside part two touch set\n")
    dirty = stage5._check_stage5_readiness(replace(calibrate_ctx))
    assert (dirty.ready, dirty.out_of_scope_files) == (False, (HIDDEN,))
    assert PART1_FILE not in dirty.out_of_scope_files
