from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from sandbox_executor.calibration import read_git_file
from sandbox_executor.cli.commands import _flow_terminal_gate_calibration as gate_calibration
from sandbox_executor.cli.commands._flow_terminal_gate import (
    GateSeams,
    TerminalVerdict,
    evaluate_terminal_gate,
    terminal_gate_report_line,
)
from sandbox_executor.cli.commands._flow_terminal_gate_calibration import (
    GatedPullRequest,
    carried_report_refusal_cause,
    carried_reports_to_judge,
    stale_carried_report_cause,
)
from sandbox_executor.flow.calibrate_staleness import ONLY_BOOKKEEPING, HeadMoveCheck

from tests.cli.test_flow_terminal_gate import CALIBRATION_PATH, EXECUTION_BRANCH, FakeGh, _gate, _view_payload

HEAD_SHA = "abc123def4567890abc123def4567890abc123de"
EVALUATED_SHA = "0123456789abcdef0123456789abcdef01234567"
FLAT_CALIBRATION_PATH = "plans/P-1-flow-pr-terminal-gate_calibration.md"
CHILD_CALIBRATION_PATH = "plans/I-1797491164-demo/P-1-flow-pr-terminal-gate/I-9-child/P-9-child_calibration.md"
UNCHANGED_OWN_CHANGE = "the pull request's own change is unchanged (2 commit(s) after the evaluated commit discounted)"
OWN_CHANGE_MOVED = "1 commit(s) after the evaluated commit changed the pull request's own change"


def report_recording(evaluated_sha: str) -> str:
    return f"# Calibration Report\n\n- **Evaluated Commit SHA:** {evaluated_sha}\n"


class RecordingHeadMove:
    def __init__(self, moved: bool, reason: str = "") -> None:
        self.moved = moved
        self.reason = reason
        self.asked: list[tuple[str, ...]] = []

    def since_evaluation(self, evaluated_sha: str, head_sha: str) -> HeadMoveCheck:
        self.asked.append((evaluated_sha, head_sha))
        return HeadMoveCheck(self.moved, evaluated_sha, head_sha, self.reason)

    def rule(self, repo_dir: str, evaluated_sha: str, head_sha: str, base_branch: str | None) -> HeadMoveCheck:
        self.asked.append((repo_dir, evaluated_sha, head_sha, str(base_branch)))
        return HeadMoveCheck(self.moved, evaluated_sha, head_sha, self.reason)


class RecordingReader:
    def __init__(self, evaluated_sha: str | None = None) -> None:
        self.evaluated_sha = evaluated_sha
        self.asked: list[tuple[str, str, str]] = []

    def __call__(self, repo_dir: str, head_sha: str, report_path: str) -> str | None:
        self.asked.append((repo_dir, head_sha, report_path))
        return report_recording(self.evaluated_sha or head_sha)


def gated_pull_request(*diff_paths: str, base_branch: str = "main") -> GatedPullRequest:
    return GatedPullRequest(
        repo_dir="/repo",
        head_sha=HEAD_SHA,
        base_branch=base_branch,
        execution_branch=EXECUTION_BRANCH,
        diff_paths=diff_paths or (CALIBRATION_PATH,),
    )


def test_a_report_recording_the_head_passes_and_the_rule_is_asked_with_both_shas() -> None:
    head_move = RecordingHeadMove(moved=False, reason="the head is the evaluated commit")
    assert carried_report_refusal_cause(report_recording(HEAD_SHA), HEAD_SHA, head_move.since_evaluation) is None
    assert head_move.asked == [(HEAD_SHA, HEAD_SHA)]


def test_a_moved_head_refuses_on_one_line_naming_both_short_shas_and_the_rule_reason() -> None:
    head_move = RecordingHeadMove(moved=True, reason=OWN_CHANGE_MOVED)
    cause = carried_report_refusal_cause(report_recording(EVALUATED_SHA), HEAD_SHA, head_move.since_evaluation)
    assert cause is not None
    assert "\n" not in cause
    assert EVALUATED_SHA[:7] in cause and HEAD_SHA[:7] in cause
    assert EVALUATED_SHA[:8] not in cause and HEAD_SHA[:8] not in cause
    assert OWN_CHANGE_MOVED in cause
    assert "re-run calibration" in cause
    assert head_move.asked == [(EVALUATED_SHA, HEAD_SHA)]


def test_a_multi_line_rule_reason_still_gives_a_single_line_cause() -> None:
    head_move = RecordingHeadMove(moved=True, reason="first line\nsecond line")
    cause = carried_report_refusal_cause(report_recording(EVALUATED_SHA), HEAD_SHA, head_move.since_evaluation)
    assert cause is not None
    assert "\n" not in cause
    assert "first line second line" in cause


@pytest.mark.parametrize("fresh_reason", [ONLY_BOOKKEEPING, UNCHANGED_OWN_CHANGE])
def test_an_unmoved_head_past_the_evaluated_commit_passes(fresh_reason: str) -> None:
    head_move = RecordingHeadMove(moved=False, reason=fresh_reason)
    assert carried_report_refusal_cause(report_recording(EVALUATED_SHA), HEAD_SHA, head_move.since_evaluation) is None
    assert head_move.asked == [(EVALUATED_SHA, HEAD_SHA)]


@pytest.mark.parametrize(
    "report_text",
    [
        pytest.param("# Calibration Report\n\nno SHA line here\n", id="no-sha-line"),
        pytest.param("- **Evaluated Commit SHA:** not-a-sha\n", id="malformed-sha"),
        pytest.param(f"**Evaluated Commit SHA:** {EVALUATED_SHA}", id="single-line-without-the-bullet"),
    ],
)
def test_a_report_without_a_parsable_sha_refuses_and_the_rule_is_never_asked(report_text: str) -> None:
    head_move = RecordingHeadMove(moved=False)
    cause = carried_report_refusal_cause(report_text, HEAD_SHA, head_move.since_evaluation)
    assert cause is not None
    assert "records no evaluated commit SHA" in cause
    assert HEAD_SHA[:7] in cause
    assert head_move.asked == []


def test_a_single_line_text_naming_an_existing_file_is_never_opened_as_a_report(tmp_path: Path) -> None:
    report_on_disk = tmp_path / "report.md"
    report_on_disk.write_text(report_recording(HEAD_SHA), encoding="utf-8")
    head_move = RecordingHeadMove(moved=False)
    cause = carried_report_refusal_cause(str(report_on_disk), HEAD_SHA, head_move.since_evaluation)
    assert cause is not None
    assert "records no evaluated commit SHA" in cause
    assert head_move.asked == []


@pytest.mark.parametrize("report_text", [None, "", "  \n\t\n"], ids=["missing", "empty", "blank"])
def test_a_missing_or_blank_report_refuses_and_the_rule_is_never_asked(report_text: str | None) -> None:
    head_move = RecordingHeadMove(moved=False)
    cause = carried_report_refusal_cause(report_text, HEAD_SHA, head_move.since_evaluation)
    assert cause is not None
    assert "could not be read at head" in cause
    assert HEAD_SHA[:7] in cause
    assert head_move.asked == []


def test_an_unknown_head_refuses_and_the_rule_is_never_asked() -> None:
    head_move = RecordingHeadMove(moved=False)
    cause = carried_report_refusal_cause(report_recording(EVALUATED_SHA), "", head_move.since_evaluation)
    assert cause is not None
    assert "pull request head is unknown" in cause
    assert head_move.asked == []


def test_the_nested_report_of_the_branch_plan_is_judged() -> None:
    assert carried_reports_to_judge([CALIBRATION_PATH, "plans/x.md"], EXECUTION_BRANCH) == (CALIBRATION_PATH,)


def test_the_flat_report_of_the_branch_plan_is_judged() -> None:
    assert carried_reports_to_judge(["src/y.py", FLAT_CALIBRATION_PATH], EXECUTION_BRANCH) == (FLAT_CALIBRATION_PATH,)


def test_a_child_report_beside_the_own_report_is_not_judged() -> None:
    carried = [CHILD_CALIBRATION_PATH, CALIBRATION_PATH]
    assert carried_reports_to_judge(carried, EXECUTION_BRANCH) == (CALIBRATION_PATH,)


def test_every_carried_report_is_judged_when_none_belongs_to_the_branch_plan() -> None:
    carried = [CHILD_CALIBRATION_PATH, "plans/P-7-other_calibration.md"]
    assert carried_reports_to_judge(carried, EXECUTION_BRANCH) == tuple(carried)


def test_every_carried_report_is_judged_when_the_branch_names_no_plan() -> None:
    carried = [CHILD_CALIBRATION_PATH, CALIBRATION_PATH]
    assert carried_reports_to_judge(carried, "feature/no-plan-here") == tuple(carried)


def test_paths_that_are_not_calibration_reports_are_never_judged() -> None:
    not_reports = ["plans/x.md", "src/P-1-flow-pr-terminal-gate_calibration.md", "docs/_calibration.md.txt"]
    assert carried_reports_to_judge(not_reports, EXECUTION_BRANCH) == ()


def test_the_reader_is_asked_for_the_selected_report_at_the_head_of_the_repository() -> None:
    reader = RecordingReader()
    head_move = RecordingHeadMove(moved=False)
    pull_request = gated_pull_request(CHILD_CALIBRATION_PATH, CALIBRATION_PATH)
    assert stale_carried_report_cause(pull_request, reader, head_move.rule) is None
    assert reader.asked == [("/repo", HEAD_SHA, CALIBRATION_PATH)]
    assert head_move.asked == [("/repo", HEAD_SHA, HEAD_SHA, "main")]


def test_an_empty_base_branch_reaches_the_rule_as_no_branch() -> None:
    head_move = RecordingHeadMove(moved=False)
    stale_carried_report_cause(gated_pull_request(base_branch=""), RecordingReader(), head_move.rule)
    assert head_move.asked == [("/repo", HEAD_SHA, HEAD_SHA, "None")]


def test_the_cause_of_a_stale_report_starts_with_the_report_path() -> None:
    head_move = RecordingHeadMove(moved=True, reason=OWN_CHANGE_MOVED)
    cause = stale_carried_report_cause(gated_pull_request(), RecordingReader(EVALUATED_SHA), head_move.rule)
    assert cause is not None
    assert cause.startswith(f"{CALIBRATION_PATH}: ")
    assert EVALUATED_SHA[:7] in cause and HEAD_SHA[:7] in cause


def test_the_first_stale_report_wins_when_every_carried_report_is_judged() -> None:
    head_move = RecordingHeadMove(moved=True, reason=OWN_CHANGE_MOVED)
    reader = RecordingReader(EVALUATED_SHA)
    pull_request = gated_pull_request(CHILD_CALIBRATION_PATH, "plans/P-7-other_calibration.md")
    cause = stale_carried_report_cause(pull_request, reader, head_move.rule)
    assert cause is not None
    assert cause.startswith(f"{CHILD_CALIBRATION_PATH}: ")
    assert [asked[2] for asked in reader.asked] == [CHILD_CALIBRATION_PATH]


def test_the_default_reader_finds_no_report_outside_a_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate_calibration, "read_git_file", read_git_file)
    pull_request = replace(gated_pull_request(CALIBRATION_PATH), repo_dir=str(tmp_path))
    cause = stale_carried_report_cause(pull_request)
    assert cause is not None
    assert "could not be read at head" in cause


def judge_diff(*diff_paths: str, **calibration_seams: object) -> tuple[TerminalVerdict, FakeGh]:
    diff = "".join(f"{path}\n" for path in diff_paths)
    gh = FakeGh(view=(0, _view_payload(headRefOid=HEAD_SHA)), diff=(0, diff))
    seams: GateSeams = replace(_gate(gh), **calibration_seams)
    return evaluate_terminal_gate(seams, EXECUTION_BRANCH, None), gh


def test_the_gate_refuses_a_stale_carried_report_before_it_reads_the_checks() -> None:
    head_move = RecordingHeadMove(moved=True, reason=OWN_CHANGE_MOVED)
    verdict, gh = judge_diff(
        CALIBRATION_PATH, "src/y.py", read_carried_report=RecordingReader(EVALUATED_SHA), head_move_rule=head_move.rule
    )
    assert not verdict.ready
    assert verdict.reason == "calibration_report_stale"
    assert verdict.calibration
    assert EVALUATED_SHA[:7] in verdict.cause and HEAD_SHA[:7] in verdict.cause
    assert gh.subcommands() == ["pr view", "pr diff"]
    line = terminal_gate_report_line(verdict)
    assert line.count("\n") == 0
    assert "calibration report in head" in line
    assert "not ready" in line


def test_the_gate_passes_a_fresh_carried_report_and_reads_the_checks() -> None:
    head_move = RecordingHeadMove(moved=False, reason=ONLY_BOOKKEEPING)
    verdict, gh = judge_diff(
        CALIBRATION_PATH, read_carried_report=RecordingReader(EVALUATED_SHA), head_move_rule=head_move.rule
    )
    assert verdict.ready
    assert verdict.reason == ""
    assert gh.subcommands() == ["pr view", "pr diff", "pr checks"]


@pytest.mark.parametrize(
    ("report_text", "expected_cause"),
    [
        pytest.param(None, "could not be read at head", id="unreadable"),
        pytest.param("# Calibration Report\n\nno SHA line here\n", "records no evaluated commit SHA", id="unparsable"),
    ],
)
def test_the_gate_refuses_an_unreadable_or_unparsable_carried_report(
    report_text: str | None, expected_cause: str
) -> None:
    verdict, gh = judge_diff(
        CALIBRATION_PATH, read_carried_report=lambda _repo_dir, _head_sha, _report_path: report_text
    )
    assert not verdict.ready
    assert verdict.reason == "calibration_report_stale"
    assert expected_cause in verdict.cause
    assert gh.subcommands() == ["pr view", "pr diff"]


@pytest.mark.parametrize("report_path", [CALIBRATION_PATH, FLAT_CALIBRATION_PATH], ids=["nested", "flat"])
def test_the_gate_reads_the_nested_or_flat_report_at_the_pull_request_head(report_path: str) -> None:
    reader = RecordingReader()
    verdict, _ = judge_diff("src/y.py", report_path, read_carried_report=reader)
    assert verdict.ready
    assert reader.asked == [("/repo", HEAD_SHA, report_path)]


def test_the_gate_hands_the_base_branch_of_the_pull_request_to_the_head_move_rule() -> None:
    head_move = RecordingHeadMove(moved=False, reason=UNCHANGED_OWN_CHANGE)
    reader = RecordingReader(EVALUATED_SHA)
    verdict, _ = judge_diff(CALIBRATION_PATH, read_carried_report=reader, head_move_rule=head_move.rule)
    assert verdict.ready
    assert head_move.asked == [("/repo", EVALUATED_SHA, HEAD_SHA, "main")]


def test_the_gate_judges_only_the_own_report_of_a_combined_pull_request() -> None:
    reader = RecordingReader()
    verdict, _ = judge_diff(CHILD_CALIBRATION_PATH, CALIBRATION_PATH, read_carried_report=reader)
    assert verdict.ready
    assert [report_path for _repo_dir, _head_sha, report_path in reader.asked] == [CALIBRATION_PATH]


def test_the_gate_asks_github_for_the_base_branch_in_its_one_view_call() -> None:
    _, gh = judge_diff(CALIBRATION_PATH)
    assert "baseRefName" in gh.calls[0][-1].split(",")
    assert gh.subcommands() == ["pr view", "pr diff", "pr checks"]
