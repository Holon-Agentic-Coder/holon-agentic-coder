from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.acceptance_contract import (
    ACCEPTANCE_RECORD_KEY,
    MET,
    NOT_SHOWN_BY_DIFF,
    UNMET,
    CriterionVerdict,
    acceptance_record,
    unmet_in_record,
)
from sandbox_executor.cli.commands import _flow_terminal_acceptance as acceptance_mod
from sandbox_executor.flow.criterion_evidence import (
    UNTICKED_WITHOUT_NEW_EVIDENCE_REASON,
    AskedIssueState,
    HeadEvalContext,
    resolution_marker,
)
from sandbox_executor.flow.review.acceptance_check import evaluate_record_at_head
from sandbox_executor.turns import TurnResult

from tests.cli.acceptance_record_support import with_review_record
from tests.cli.test_flow_terminal_card_move import CALIBRATION_PATH, HELD_PR_BODY, _make_context
from tests.cli.test_flow_terminal_record import (
    SECTION_OF_AN_EARLIER_RUN,
    HeadFakeGh,
    _commit,
    _gate,
    _git,
    _halted_in_review,
    _recorded_context,
)
from tests.flow.review.test_acceptance_check import LoopSetup, RecordingResolver, run_loop
from tests.test_acceptance_check_entrypoint import RunnerBackedCheck

pytestmark = pytest.mark.usefixtures("sandboxed_clean_reviewers")

APP = "apps/sandbox-executor/"
SRC = f"{APP}src/sandbox_executor/"
TESTS = f"{APP}tests/"
COMMENTS_ENDPOINT = "repos/{owner}/{repo}/issues/comments"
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
            "A scheduling pass and a concurrent `--release-card` do not overwrite each other's record; "
            "a test proves it",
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


@dataclass(frozen=True)
class LoopReplay:
    consensus: dict[str, Any]
    resolver: RecordingResolver
    check: RunnerBackedCheck


def replay_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replay: Replay, turn: TurnResult) -> LoopReplay:
    workspace = tmp_path / "loop"
    workspace.mkdir()
    check = RunnerBackedCheck(monkeypatch, tmp_path, replay.unmet, replay.changed_paths, turn)
    resolver = RecordingResolver()
    result, _ctx = run_loop(
        workspace,
        check,
        LoopSetup(
            body=replay.issue_body(),
            resolver=resolver,
            max_iterations=2,
            synthetic_changed_paths=replay.changed_paths,
        ),
    )
    return LoopReplay(result["consensus"], resolver, check)


def replay_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replay: Replay, record: dict[str, Any] | None
) -> tuple[int, dict[str, Any], HeadFakeGh]:
    workspace = tmp_path / "terminal"
    workspace.mkdir()
    gh = HeadFakeGh("abc1234" if record is None else record["head_sha"], issue_body=replay.issue_body())
    gh.changed_paths = [CALIBRATION_PATH, *replay.changed_paths]
    exit_code, state = _gate(monkeypatch, workspace, gh, with_review_record(_make_context(workspace), record))
    return exit_code, state, gh


@pytest.mark.parametrize("replay", REPLAYS.values(), ids=REPLAYS.keys())
def test_every_unmet_criterion_is_reported_unmet_by_the_loop_and_the_terminal_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replay: Replay
) -> None:
    loop = replay_loop(tmp_path, monkeypatch, replay, RUNNER_ANSWERS)

    assert [call["criteria"] for call in loop.check.calls] == [list(replay.criteria)]
    acceptance_rows = [row for row in loop.resolver.findings[0] if row.id.startswith("ACC-")]
    assert [row.summary for row in acceptance_rows] == [UNMET_SUMMARY + text for text in replay.unmet_texts()]
    assert {row.severity for row in acceptance_rows} == {"important"}
    assert loop.consensus["approved"] is False
    record = loop.consensus[ACCEPTANCE_RECORD_KEY]
    assert record["head_sha"] == loop.check.calls[0]["head_sha"]
    unmet_reasons = {
        number: verdict["reason"]
        for number, verdict in enumerate(record["verdicts"], start=1)
        if verdict["verdict"] == UNMET
    }
    assert unmet_reasons == dict(replay.unmet)

    exit_code, state, gh = replay_gate(tmp_path, monkeypatch, replay, record)

    assert exit_code == 0 and "card_move" not in state
    boxes = state["acceptance_verification"]["boxes"]
    for number, reason in replay.unmet.items():
        assert (boxes[number - 1]["met"], boxes[number - 1]["reason"]) == (False, reason)
    section = gh.issue_body.split("## Pull request", 1)[1]
    for text in replay.unmet_texts():
        assert f"- [ ] {text}" in gh.issue_body and f"- [x] {text}" not in gh.issue_body
        assert text in section


@pytest.mark.parametrize("replay", REPLAYS.values(), ids=REPLAYS.keys())
def test_a_failed_runner_leaves_nothing_met(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replay: Replay) -> None:
    loop = replay_loop(tmp_path, monkeypatch, replay, RUNNER_CRASH)

    assert loop.consensus["approved"] is False
    assert ACCEPTANCE_RECORD_KEY not in loop.consensus
    assert "exited with code 3" in loop.consensus["acceptance_failure"]
    assert loop.resolver.findings == []

    exit_code, state, gh = replay_gate(tmp_path, monkeypatch, replay, loop.consensus.get(ACCEPTANCE_RECORD_KEY))

    assert exit_code == 1 and state["status"] == "not_ready" and "card_move" not in state
    assert gh.issue_body == replay.issue_body() and "- [x]" not in gh.issue_body
    assert gh.mutations == [] and gh.issue_comments == []
    assert state["cause"].startswith("acceptance_check_record_missing")
    assert state["acceptance_verification"]["unverified_boxes"] == list(replay.criteria)


DOTTED_PATHS = (".github/workflows/ci.yml", ".pre-commit-config.yaml")


@pytest.mark.parametrize(
    ("criterion", "met"),
    [
        ("Pin the runner in `.github/workflows/ci.yml`", True),
        ("Pin the runner in .github/workflows/ci.yml", True),
        ("Pin every action in `.github/workflows/*.yml`", True),
        ("Pin every action in `.github/**/*.yml`", True),
        ("Add the hook to `.pre-commit-config.yaml`", True),
        ("Pin the runner in `.github/workflows/release.yml`", False),
    ],
)
def test_a_named_path_below_a_dot_directory_is_decided_alike_by_the_loop_and_the_terminal_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, criterion: str, met: bool
) -> None:
    replay = Replay(criteria=(criterion,), unmet={}, changed_paths=DOTTED_PATHS)

    loop = replay_loop(tmp_path, monkeypatch, replay, RUNNER_ANSWERS)
    exit_code, state, gh = replay_gate(tmp_path, monkeypatch, replay, loop.consensus[ACCEPTANCE_RECORD_KEY])

    assert (unmet_in_record(loop.consensus[ACCEPTANCE_RECORD_KEY]) == []) is met
    assert exit_code == 0 and loop.consensus["approved"] is True and loop.resolver.findings == []
    assert (state["acceptance_verification"]["all_met"], f"- [x] {criterion}" in gh.issue_body) == (met, met)


BEHAVIOUR = "The parser reads the header"
CI_ONLY = "All tests pass"


class CheckedHeadGh(HeadFakeGh):
    def __init__(self, head_sha: str, **kwargs: Any) -> None:
        super().__init__(head_sha, **kwargs)
        self.check_bucket = "pass"
        self.pull_request_state = "OPEN"

    def __call__(self, cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        if cmd[1:3] == ["pr", "checks"]:
            self.calls.append(list(cmd))
            checks = [{"name": "tests", "bucket": self.check_bucket, "state": self.check_bucket.upper()}]
            return SimpleNamespace(returncode=0, stdout=json.dumps(checks), stderr="")
        answer = super().__call__(cmd, **kwargs)
        if cmd[1:3] == ["pr", "view"]:
            answer.stdout = answer.stdout.replace('"state": "OPEN"', f'"state": "{self.pull_request_state}"')
        return answer


CI_ONLY_MET = [CriterionVerdict(CI_ONLY, MET, "ok", ())]


@pytest.mark.parametrize(
    ("unticked_by", "evidence", "box"),
    [
        ("a_person", ("src/feature.py",), "[ ]"),
        ("a_person", ("src/feature.py", CALIBRATION_PATH), "[x]"),
        ("the_engine", ("src/feature.py",), "[x]"),
    ],
    ids=["person_and_same_evidence", "person_and_new_evidence", "engine_and_same_evidence"],
)
def test_a_box_met_for_another_pull_request_and_then_unticked_needs_new_evidence_only_after_a_person(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unticked_by: str, evidence: tuple[str, ...], box: str
) -> None:
    monkeypatch.setattr(acceptance_mod, "file_exists_at_head", lambda _repo, _head, path: path == CALIBRATION_PATH)
    gh = HeadFakeGh("abc1234", issue_body=f"- [ ] {BEHAVIOUR}\n")
    met = _recorded_context(tmp_path, "abc1234", [CriterionVerdict(BEHAVIOUR, MET, "ok", ("src/feature.py",))])
    assert _gate(monkeypatch, tmp_path, gh, met)[0] == 0
    assert f"- [x] {BEHAVIOUR}" in gh.issue_body
    if unticked_by == "the_engine":
        regressed = _recorded_context(tmp_path, "abc1234", [CriterionVerdict(BEHAVIOUR, UNMET, "regressed", ())])
        assert _gate(monkeypatch, tmp_path, gh, regressed)[0] == 0
    gh.issue_body = gh.issue_body.replace(f"- [x] {BEHAVIOUR}", f"- [ ] {BEHAVIOUR}")
    report = gh.issue_comments[0]["body"]
    gh.issue_comments = [{"id": 77, "body": report.replace(resolution_marker("42"), resolution_marker("7"))}]

    met_again = _recorded_context(tmp_path, "abc1234", [CriterionVerdict(BEHAVIOUR, MET, "ok", evidence)])
    exit_code, state = _gate(monkeypatch, tmp_path, gh, met_again)

    assert exit_code == 0
    assert f"- {box} {BEHAVIOUR}" in gh.issue_body
    held = state["acceptance_verification"]["boxes"][0]["reason"] == UNTICKED_WITHOUT_NEW_EVIDENCE_REASON
    assert held is (box == "[ ]")


def _repository_with_a_rename_and_deletions(repo: Path) -> str:
    _git(repo, "init", "-q", "-b", "main")
    _commit(
        repo,
        {
            "src/old_name.py": "RENAMED = 1\n",
            "src/deleted.py": "DELETED = 1\n",
            "tests/test_deleted.py": "def test_deleted_case():\n    assert True\n",
        },
        "base",
    )
    _git(repo, "checkout", "-q", "-b", "feature")
    _git(repo, "mv", "src/old_name.py", "src/new_name.py")
    _git(repo, "rm", "-q", "src/deleted.py", "tests/test_deleted.py")
    added = {"src/feature.py": "x = 1\n", "tests/test_added.py": "def test_added_case():\n    assert True\n"}
    return _commit(repo, added, "feature")


@pytest.mark.parametrize(
    ("newly_cited", "met"),
    [
        ("src/old_name.py", False),
        ("src/deleted.py", False),
        ("tests/test_deleted.py", False),
        ("tests/test_deleted.py::test_deleted_case", False),
        ("test_deleted_case", False),
        ("src/new_name.py", True),
        ("tests/test_added.py::test_added_case", True),
        ("test_added_case", True),
    ],
)
def test_only_new_evidence_present_at_the_head_ticks_a_box_a_person_unticked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, newly_cited: str, met: bool
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    head = _repository_with_a_rename_and_deletions(repo)
    gh = HeadFakeGh(head, issue_body=f"- [ ] {BEHAVIOUR}\n")
    gh.changed_paths = [CALIBRATION_PATH, *_git(repo, "diff", "--name-only", "main...feature").splitlines()]
    first = _recorded_context(tmp_path, head, [CriterionVerdict(BEHAVIOUR, MET, "ok", ("src/feature.py",))])
    assert _gate(monkeypatch, repo, gh, first)[0] == 0
    assert f"- [x] {BEHAVIOUR}" in gh.issue_body
    gh.issue_body = gh.issue_body.replace(f"- [x] {BEHAVIOUR}", f"- [ ] {BEHAVIOUR}")

    again = [CriterionVerdict(BEHAVIOUR, MET, "ok", ("src/feature.py", newly_cited))]
    box = {"source": "body", "comment_id": None, "line_index": 0, "checked": False, "text": BEHAVIOUR}
    loop_outcome = evaluate_record_at_head(
        acceptance_record(head, [BEHAVIOUR], again),
        AskedIssueState((box,), {BEHAVIOUR: ["src/feature.py"]}, ()),
        HeadEvalContext(str(repo), "main", head, ci_green=True),
    )
    _exit_code, state = _gate(monkeypatch, repo, gh, _recorded_context(tmp_path, head, again))

    assert loop_outcome.unmet == (() if met else ((BEHAVIOUR, UNTICKED_WITHOUT_NEW_EVIDENCE_REASON),))
    assert state["acceptance_verification"]["all_met"] is met
    assert (f"- [x] {BEHAVIOUR}" in gh.issue_body) is met


def test_the_terminal_gate_holds_a_box_whose_earlier_bare_test_name_is_in_the_cited_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    node = "src/feature.py::test_reads_header"
    monkeypatch.setattr(acceptance_mod, "cited_test_exists", lambda *_args: True)
    monkeypatch.setattr(
        acceptance_mod, "bare_test_nodes", lambda _repo, _base, _head, item: (node,) if "::" not in item else ()
    )
    gh = HeadFakeGh("abc1234", issue_body=f"- [ ] {BEHAVIOUR}\n")
    first = _recorded_context(tmp_path, "abc1234", [CriterionVerdict(BEHAVIOUR, MET, "ok", ("test_reads_header",))])
    assert _gate(monkeypatch, tmp_path, gh, first)[0] == 0
    assert f"- [x] {BEHAVIOUR}" in gh.issue_body
    gh.issue_body = gh.issue_body.replace("- [x]", "- [ ]")

    again = _recorded_context(tmp_path, "abc1234", [CriterionVerdict(BEHAVIOUR, MET, "ok", ("src/feature.py",))])
    _exit_code, state = _gate(monkeypatch, tmp_path, gh, again)

    assert f"- [ ] {BEHAVIOUR}" in gh.issue_body
    assert state["acceptance_verification"]["boxes"][0]["reason"] == UNTICKED_WITHOUT_NEW_EVIDENCE_REASON


@pytest.mark.parametrize("record_head", ["abc1234", "def5678"], ids=["not_checked", "judged_at_the_new_head"])
def test_red_ci_at_a_new_head_after_a_finished_pipeline_removes_the_engine_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record_head: str
) -> None:
    gh = CheckedHeadGh("abc1234", issue_body=f"- [ ] {CI_ONLY}\n")
    assert _gate(monkeypatch, tmp_path, gh, _recorded_context(tmp_path, "abc1234", CI_ONLY_MET))[0] == 0
    assert f"- [x] {CI_ONLY}" in gh.issue_body
    gh.head_sha, gh.check_bucket = "def5678", "fail"

    exit_code, state = _gate(monkeypatch, tmp_path, gh, _recorded_context(tmp_path, record_head, CI_ONLY_MET))

    assert (exit_code, state["status"]) == (1, "not_ready")
    assert "stale_tick_error" not in state
    assert f"- [ ] {CI_ONLY}" in gh.issue_body
    assert "PR #42 at head `def5678`" in gh.issue_comments[0]["body"]
    assert f"- met: {CI_ONLY}" not in gh.issue_comments[0]["body"]


@pytest.mark.parametrize("halted", [False, True], ids=["not_ready", "halted"])
@pytest.mark.parametrize(("pull_request_state", "kept"), [("MERGED", True), ("CLOSED", False)])
def test_a_run_without_a_record_keeps_the_ticks_of_a_merged_pull_request_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pull_request_state: str, kept: bool, halted: bool
) -> None:
    gh = CheckedHeadGh("abc1234", issue_body=f"- [ ] {CI_ONLY}\n")
    assert _gate(monkeypatch, tmp_path, gh, _recorded_context(tmp_path, "abc1234", CI_ONLY_MET))[0] == 0
    delivered_body, delivered_report = gh.issue_body, gh.issue_comments[0]["body"]
    assert f"- [x] {CI_ONLY}" in delivered_body
    gh.pull_request_state = pull_request_state
    context = with_review_record(_make_context(tmp_path), None)

    exit_code, state = _gate(
        monkeypatch, tmp_path, gh, _halted_in_review(context) if halted else context, pipeline_exit=int(halted)
    )

    assert (exit_code, state["status"]) == (1, "halted" if halted else "not_ready")
    assert "stale_tick_error" not in state
    assert (gh.issue_body == delivered_body) is kept
    assert (gh.issue_comments[0]["body"] == delivered_report) is kept
    assert (f"- [x] {CI_ONLY}" in gh.issue_body) is kept


@pytest.mark.parametrize("source", ["body", "comment"])
@pytest.mark.parametrize("rollback_fails", [False, True])
def test_a_failed_checkbox_rollback_is_named_in_the_recorded_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, rollback_fails: bool
) -> None:
    unticked = f"- [ ] {BEHAVIOUR}\n"
    in_comment = [{"id": 77, "body": f"## Acceptance\n\n{unticked}"}]
    gh = HeadFakeGh("abc1234", issue_body=unticked if source == "body" else "No list here\n")
    gh.issue_comments = in_comment if source == "comment" else []
    rollback = (
        ("issue", "edit", "1843", "--body", unticked)
        if source == "body"
        else ("api", "-X", "PATCH", f"{COMMENTS_ENDPOINT}/77", "-f", f"body={in_comment[0]['body']}")
    )
    gh.failing_commands = (("issue", "comment", "1843"), *((rollback,) if rollback_fails else ()))
    met = _recorded_context(tmp_path, "abc1234", [CriterionVerdict(BEHAVIOUR, MET, "ok", ("src/feature.py",))])

    exit_code, state = _gate(monkeypatch, tmp_path, gh, met)

    expected = "the resolution comment failed" + (" and the checkbox rollback failed" if rollback_fails else "")
    assert exit_code == 1
    assert state["acceptance_verification"]["cause"].endswith(f": {expected}")
    edited = gh.issue_body if source == "body" else gh.issue_comments[0]["body"]
    assert f"- [{'x' if rollback_fails else ' '}] {BEHAVIOUR}" in edited


@pytest.mark.parametrize("bucket", ["fail", "pass"], ids=["red_ci", "green_ci_without_a_record_of_the_head"])
def test_a_failed_removal_of_a_stale_tick_is_recorded_beside_the_not_ready_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], bucket: str
) -> None:
    gh = CheckedHeadGh("abc1234", issue_body=f"- [ ] {CI_ONLY}\n")
    met_at_first_head = _recorded_context(tmp_path, "abc1234", CI_ONLY_MET)
    assert _gate(monkeypatch, tmp_path, gh, met_at_first_head)[0] == 0
    gh.head_sha, gh.check_bucket = "def5678", bucket
    gh.failing_commands = (("issue", "edit"),)

    exit_code, state = _gate(monkeypatch, tmp_path, gh, met_at_first_head)

    assert (exit_code, state["status"]) == (1, "not_ready")
    assert state["stale_tick_error"] == "the issue body edit failed"
    assert capsys.readouterr().err.count("stale acceptance ticks were not removed") == 1
    assert ("acceptance_check_record_missing" in state["cause"]) is (bucket == "pass")


@pytest.mark.parametrize("halted", [False, True], ids=["ready", "halted"])
def test_a_failed_clearing_of_an_earlier_section_without_criteria_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, halted: bool
) -> None:
    gh = HeadFakeGh("abc1234", issue_body=f"{SECTION_OF_AN_EARLIER_RUN}Notes only\n")
    gh.failing_commands = (("issue", "edit"),)
    context = with_review_record(_make_context(tmp_path), None)

    exit_code, state = _gate(
        monkeypatch, tmp_path, gh, _halted_in_review(context) if halted else context, pipeline_exit=int(halted)
    )

    assert (exit_code, state["status"]) == (1, "halted" if halted else "not_ready")
    assert state["stale_tick_error"] == "the issue body edit failed"
    assert "stale_tick_error" not in state.get("acceptance_verification", {})


def test_each_unmet_row_of_the_resolution_comment_names_its_reason_and_where_it_is_delivered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    regressed, live_run, sliced = "The report lists totals", "The live deployment responds", "Add `src/later.py`"
    body = "".join(f"- [ ] {text}\n" for text in (CI_ONLY, regressed, live_run, f"{sliced} (slice: #11)"))
    gh = HeadFakeGh("abc1234", issue_body=body)
    verdicts = [
        *CI_ONLY_MET,
        CriterionVerdict(regressed, UNMET, "no totals row"),
        CriterionVerdict(live_run, NOT_SHOWN_BY_DIFF, "requires a live run"),
    ]

    exit_code, state = _gate(monkeypatch, tmp_path, gh, _recorded_context(tmp_path, "abc1234", verdicts))

    assert exit_code == 0 and "card_move" not in state
    unmet_rows = [row for row in gh.issue_comments[0]["body"].splitlines() if row.startswith("- unmet: ")]
    assert unmet_rows == [
        f"- unmet: {regressed} (no totals row); to be delivered in a follow-up slice of #1843",
        f"- unmet: {live_run} (open for a person: requires a live run); to be confirmed by a person on #1843",
        f"- unmet: {sliced} (slice: #11) (delivered by its slice card: #11); to be delivered in #11"
        " (as named by the criterion; that card is not checked to exist)",
    ]
    assert f"- {live_run}: open for a person: requires a live run; to be confirmed by a person on #1843\n" in (
        gh.issue_body
    )


def test_a_criterion_left_open_for_a_person_stays_unticked_and_does_not_fail_the_finished_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live_run = "The live deployment responds"
    gh = HeadFakeGh("abc1234", issue_body=f"- [ ] {BEHAVIOUR}\n- [ ] {live_run}\n")
    verdicts = [
        CriterionVerdict(BEHAVIOUR, MET, "ok", ("src/feature.py",)),
        CriterionVerdict(live_run, NOT_SHOWN_BY_DIFF, "requires a live run"),
    ]

    exit_code, state = _gate(monkeypatch, tmp_path, gh, _recorded_context(tmp_path, "abc1234", verdicts))

    assert (exit_code, state["status"]) == (0, "ready")
    assert "card_move" not in state and state["acceptance_verification"]["all_met"] is False
    assert f"- [x] {BEHAVIOUR}\n- [ ] {live_run}\n" in gh.issue_body
    assert "Partial: 1 of 2 acceptance criteria met" in gh.issue_body
    assert f"- {live_run}: open for a person: requires a live run; to be confirmed by a person on #1843\n" in (
        gh.issue_body
    )
    assert gh.pr_body == HELD_PR_BODY
