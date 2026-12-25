from __future__ import annotations

import argparse
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.acceptance_contract import ACCEPTANCE_RECORD_KEY, MET, UNMET, acceptance_request
from sandbox_executor.entrypoint import acceptance_check
from sandbox_executor.turns import TurnResult

from tests.cli.acceptance_record_support import JUDGED_MET, with_review_record
from tests.cli.test_flow_terminal_card_move import _make_context
from tests.cli.test_flow_terminal_record import HeadFakeGh, _gate
from tests.flow.review.test_acceptance_check_loop import LoopSetup, RecordingResolver, run_loop
from tests.test_acceptance_check_entrypoint import _install_turn

pytestmark = pytest.mark.usefixtures("sandboxed_clean_reviewers")

APP = "apps/sandbox-executor/"
SRC = f"{APP}src/sandbox_executor/"
TESTS = f"{APP}tests/"
UNMET_SUMMARY = "Acceptance criterion unmet: "
RUNNER_CRASH = TurnResult(returncode=3, stderr="the runner crashed")
RUNNER_ANSWERS = TurnResult(returncode=0)


@dataclass(frozen=True)
class Replay:
    criteria: tuple[str, ...]
    unmet: Mapping[int, str]
    changed_paths: tuple[str, ...]

    def unmet_texts(self) -> list[str]:
        return [self.criteria[number - 1] for number in sorted(self.unmet)]

    def issue_body(self) -> str:
        return "## Acceptance\n\n" + "\n".join(f"- [ ] {criterion}" for criterion in self.criteria) + "\n"


# why: bookkeeping paths of each merge commit are left out; the gate ignores them and they carry flow ids
REPLAYS: dict[str, Replay] = {
    "parked_card_flow_lookup": Replay(
        criteria=(
            "A parked card with a checkpoint or a state file but no `I-` branch is never launched fresh; the drafted "
            "intent's slug is normalised as the engine normalises it before branches, state files and flow worktrees "
            "are matched; a test proves it",
            "`--release-card` on a card held by the existing-flow lookup queues its resume; a test proves it",
            "An intent amendment survives a resume that dies before the checkpoint records it: the next resume still "
            "passes `--amend-intent`; a test proves it",
            "A card reopened for unmet acceptance that has old `I-` branches can be released without deleting "
            "branches; a test proves it",
            "A scheduling pass and a concurrent `--release-card` do not overwrite each other's record; a test proves it",
            "An edit to the card body that changes no launch input does not reset the resume count; a test proves it",
        ),
        unmet={1: "slug normalisation before matching branches, state files and worktrees is not in the diff"},
        changed_paths=(
            f"{SRC}cli/commands/watch_slots_release.py",
            f"{SRC}orchestration/slot_card_flows.py",
            f"{SRC}orchestration/slot_card_launcher.py",
            f"{SRC}orchestration/slot_resume.py",
            f"{SRC}orchestration/slot_resume_parking.py",
            f"{SRC}orchestration/slot_resume_records.py",
            f"{TESTS}orchestration/test_slot_card_flows.py",
            f"{TESTS}orchestration/test_slot_card_launcher.py",
            f"{TESTS}orchestration/test_slot_exit_actions.py",
            f"{TESTS}orchestration/test_slot_parked_lookup_default_layout.py",
            f"{TESTS}orchestration/test_slot_resume.py",
            f"{TESTS}orchestration/test_slot_resume_process.py",
            f"{TESTS}orchestration/test_watch_slots_flow_state.py",
            f"{TESTS}orchestration/test_watch_slots_gate.py",
        ),
    ),
    "stage3_self_check_gaps": Replay(
        criteria=(
            "Stage 3 runs the self-check before it pushes for review and hands each hit back to the executor once",
            "A forbidden construct stated in the intent constraints and present in the added lines is reported",
            "A test case named by the intent with no matching added or existing test is reported",
            "For a change that narrows or widens an accept/refuse rule, the base test cases are run against the head "
            "and each changed verdict is listed",
            "The self-check records its hits and time per flow",
            "Tests cover each check with a positive and a negative case; `uv run pytest` passes",
        ),
        unmet={
            2: "no check reads the forbidden constructs from the intent constraints",
            4: "no base test cases are run against the head for a narrowed or widened accept/refuse rule",
        },
        changed_paths=(
            f"{SRC}entrypoint/executor/self_check.py",
            f"{SRC}entrypoint/executor/self_check_base_tests.py",
            f"{SRC}entrypoint/executor/self_check_constructs.py",
            f"{SRC}entrypoint/executor/self_check_plan_tip.py",
            f"{TESTS}executor_fixtures.py",
            f"{TESTS}test_executor_characterisation.py",
            f"{TESTS}test_executor_self_check.py",
            f"{TESTS}test_executor_self_check_gaps.py",
            "docs/ledger_schema.md",
        ),
    ),
    "test_mode_records": Replay(
        criteria=(
            "Each run records which mode it used (`targeted` vs `full`) and the test time spent",
            "The host stores `test_mode` and `test_seconds` for every execute-stage and review-stage test run in both "
            "modes, in the iteration ledger rows and the flow log",
            "A test proves that a full run and a targeted run each leave a row with both fields",
            "No docstrings and no comments except `# why:` comments",
            "`uv run pytest` passes",
        ),
        unmet={
            1: "the review-stage targeted runs record no mode or test time",
            2: "the iteration ledger rows carry neither `test_mode` nor `test_seconds`",
        },
        changed_paths=(
            *(
                f"{SRC}entrypoint/{name}.py"
                for name in (
                    "conflict_resolver_verify",
                    "executor/seams",
                    "executor_targeted_run",
                    "executor_test_run",
                    "resolver_test_failure",
                    "review_loop_resolver",
                    "review_loop_verify",
                    "test_failure_classify",
                    "test_failure_loop",
                    "test_run_entries",
                )
            ),
            *(
                f"{SRC}flow/{name}.py"
                for name in (
                    "conflict_resolver_role",
                    "review/consolidated_verification",
                    "review/local_tests",
                    "review/loop_iteration",
                    "review/resolver",
                    "review/streaming_dispatch",
                    "review/targeted_local_tests",
                    "review/test_run_record",
                    "stages/child_parent_sync",
                    "stages/codemod_executor",
                    "stages/codemod_test_log",
                    "stages/stage_test_record",
                    "target_sync_merge",
                    "target_sync_record",
                    "target_sync_result",
                )
            ),
            f"{SRC}resolver_result.py",
            *(
                f"{TESTS}{name}.py"
                for name in (
                    "flow/review/test_consolidated_tree_verification",
                    "flow/review/test_streaming_resolvers",
                    "flow/review/test_targeted_review_tests",
                    "flow/review/test_test_run_record",
                    "flow/stages/test_child_parent_sync",
                    "flow/stages/test_codemod_executor",
                    "flow/test_conflict_resolver_role",
                    "flow/test_review_local_tests",
                    "flow/test_target_sync",
                    "test_conflict_resolver_entrypoint",
                    "test_executor_test_measurement_seconds",
                    "test_executor_test_run",
                    "test_executor_test_run_entries",
                    "test_resolver_impacted_tests",
                    "test_resolver_test_failure",
                    "test_review_loop_resolver",
                    "test_test_failure_classify",
                    "test_test_failure_loop",
                )
            ),
        ),
    ),
    "rate_limit_wait_timers": Replay(
        criteria=(
            "Time spent waiting for a rate-limit reset is credited back to the running stage and review-iteration "
            "timers, and a test covers it",
            "In the review stage the wait is bounded by the time left in the current iteration",
            "The PR watcher thread inherits the wait bound and returns promptly when its stop event is set during a "
            "wait",
            "A refused and retried `gh pr close --comment` posts its comment at most once",
        ),
        unmet={1: "the wait is not credited back to the review-iteration timer"},
        changed_paths=(
            *(
                f"{SRC}{name}.py"
                for name in (
                    "budgets_timer",
                    "cli/commands/_flow_resume_guard",
                    "e2e_guards",
                    "flow/github/ci_wait",
                    "flow/pipeline_stage_scope",
                    "flow/review/ci_budget_label_rerun",
                    "flow/review/ci_noise_rerun",
                    "flow/review/ci_noise_run_wait",
                    "flow/review/ci_wait_exclusion",
                    "flow/review/iteration_attribution",
                    "flow/stage5_ci_budget",
                    "github_rate_limit_scope",
                    "github_rate_limit_wait",
                )
            ),
            *(
                f"{TESTS}{name}.py"
                for name in (
                    "cli/test_flow_resume_guard",
                    "flow/github/test_token_scopes",
                    "flow/review/test_ci_budget_label_rerun",
                    "flow/review/test_ci_noise_rerun",
                    "flow/review/test_ci_noise_run_wait",
                    "flow/review/test_ci_pending_wait",
                    "flow/review/test_iteration_attribution",
                    "flow/test_pipeline_base_ci_gate",
                    "flow/test_pipeline_budgets_and_worktree",
                    "flow/test_stage5_ci_wait_budget",
                    "test_budgets",
                    "test_github_rate_limit_waiting_clocks",
                    "test_overlapping_wait_credit",
                )
            ),
        ),
    ),
    "resolver_stays_detached": Replay(
        criteria=(
            "A resolver worktree stays detached for the whole container run and never re-attaches to a branch another "
            "worktree has checked out; a test covers it",
            "A commit made inside a resolver worktree does not move the execution branch; a test with real temporary "
            "worktrees shows `git status` clean afterwards",
            "Re-attach still works for the flow worktree itself; a test covers it",
            "A flow worktree already left stale by this is recognised and brought to the branch head on resume, "
            "without discarding any other change; a test covers it",
            "Two resolvers running concurrently cannot remove each other's commits; a test covers it",
        ),
        unmet={4: "a stale flow worktree is recognised but never brought to the branch head on resume"},
        changed_paths=(
            f"{SRC}entrypoint/review_loop_prepare.py",
            f"{SRC}flow/resume_guard.py",
            f"{SRC}flow/review/streaming_consolidation.py",
            f"{SRC}flow/stale_worktree.py",
            f"{SRC}worktree_head.py",
            f"{TESTS}cli/test_flow_status_cli.py",
            f"{TESTS}flow/test_resume_guard.py",
            f"{TESTS}flow/test_stale_worktree_recovery.py",
            f"{TESTS}test_resolver_worktree_detached.py",
            f"{TESTS}test_worktree_head.py",
        ),
    ),
}


@pytest.mark.parametrize("replay", REPLAYS.values(), ids=REPLAYS.keys())
def test_every_replay_names_existing_unmet_criteria_beside_met_ones(replay: Replay) -> None:
    assert set(replay.unmet) <= set(range(1, len(replay.criteria) + 1))
    assert 0 < len(replay.unmet) < len(replay.criteria)
    assert all(reason.strip() for reason in replay.unmet.values())
    assert all(path.startswith((APP, "docs/")) for path in replay.changed_paths)
