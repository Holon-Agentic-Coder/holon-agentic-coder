from __future__ import annotations

import json
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.cli.commands import _flow_terminal_acceptance as acceptance_mod
from sandbox_executor.cli.commands._flow_terminal import apply_terminal_gate
from sandbox_executor.cli.commands._flow_terminal_attestation import (
    UNTICKED_WITHOUT_NEW_EVIDENCE_REASON,
    attestations,
    earlier_met_rows,
    resolution_marker,
    resolution_row,
)
from sandbox_executor.cli.commands._flow_terminal_evidence import (
    ATTESTATION_UNREAD_REASON,
    ATTESTED_REASON,
    CI_NOT_GREEN_REASON,
    NOT_IN_INTENT_REASON,
    RECORDED_MET_REASON,
    UNVERIFIED_REASONS,
    PullRequestEvidence,
    criterion_verdict,
    is_superseded,
    split_slice_annotation,
)
from sandbox_executor.cli.commands._flow_terminal_pr_section import (
    CHECKBOX_RE,
    PULL_REQUEST_HEADING,
    holds_pull_request_section,
    place_pull_request_section,
    pull_request_section,
)
from sandbox_executor.cli.commands._flow_terminal_record import NO_RECORD_REASON, recorded_verdicts

from tests.cli.acceptance_record_support import JudgedCriteria, judged, recording_judge
from tests.cli.test_flow_terminal_card_move import CardMoveFakeGh, _make_context, _wire_gate

pytestmark = pytest.mark.usefixtures("asked_criteria_recorded_met")

EVIDENCE = PullRequestEvidence(
    changed_paths=("src/feature.py", "tests/test_feature.py"), ci_green=True, recorded=JudgedCriteria()
)
UNRECORDED = replace(EVIDENCE, recorded={})
JUDGED_UNMET = replace(EVIDENCE, recorded=JudgedCriteria({"Update src/feature.py": "no handler"}))
WITHOUT_TEST_FILE = replace(EVIDENCE, changed_paths=("src/feature.py", "src/contest/latest.py"))
CI_NOT_GREEN = replace(EVIDENCE, ci_green=False)
GENERAL_CRITERION = "General readiness verified"
STRUCK_IN_THE_MIDDLE = "General ~~draft~~ readiness verified"
INTENT_CRITERIA = (
    "Ensure automated checks refuse moving a card to `In review` unless every acceptance criterion has been verified"
    " against its PR diff(s) (each met one ticked with a comment citing PR + head SHA, each unmet one named with why"
    " this PR cannot meet it and where it will be delivered, deliberate slices on child cards), do not refuse it"
    " merely because named criteria are unmet.",
    "The terminal gate moves a partly met card to `In review` once every acceptance criterion is verified: unmet"
    " criteria alone no longer stop the card move or report the flow as not ready (`_flow_terminal.py` lines 243-247"
    " and `_unmet_acceptance_state` at `04894473f`), and the issue body gets a `## Pull request` section with"
    " `Partial: N of M acceptance criteria met` naming, per unmet criterion, why this PR cannot meet it and where it"
    " will be delivered, with the PR body kept at `Refs #N`.",
    "A criterion counts as met only on evidence in the pull request diff: every file path it names is changed (the"
    " existing exemption for reused or imported paths stays) and every code symbol it names appears in the diff; a"
    " criterion worded about tests or CI needs a changed test file and green CI; a criterion naming no file path, no"
    " symbol and no test is reported unmet with the reason that the diff holds no checkable evidence.",
    "A criterion that is not among the intent acceptance_criteria, when the intent lists any, is reported unmet with"
    " that reason and is never ticked; a struck-through superseded criterion is not counted.",
    "An already ticked criterion is met without diff evidence only when a comment other than the engine resolution"
    " comment quotes it and cites a pull request and a head SHA; the engine never removes a tick.",
    "An unread pull request patch or changed path list, an unfetched issue, or a failed tick, resolution comment,"
    " issue body or pull request body write leaves the flow not ready with exit code 1 and no card move.",
    "No docstrings or comments are added except `# why:` comments.",
)
WITH_INTENT = replace(EVIDENCE, intent_criteria=INTENT_CRITERIA)
NAMED_ABSENT_BRACKETED = "named file not in the diff: src/[ab].py"
PR_URL = "https://github.com/org/repo/pull/42"


def _attested_by(evidence: PullRequestEvidence, comment: str, ticked_text: str) -> PullRequestEvidence:
    attested = attestations([ticked_text], [comment], "42", lambda _number: False)[0]
    return replace(evidence, attested_criteria=attested)


@pytest.mark.parametrize(
    ("criterion", "evidence", "verdict"),
    [
        ("Update `src/feature.py`", EVIDENCE, (True, RECORDED_MET_REASON)),
        ("Update `src/feature.py`", JUDGED_UNMET, (False, "no handler")),
        ("Update `src/feature.py`", UNRECORDED, (False, NO_RECORD_REASON)),
        ("Update `src/feature.py` and `src/absent.py`", EVIDENCE, (False, "named file not in the diff: src/absent.py")),
        (
            "Gate reuses `entrypoint/review_gate.py`",
            EVIDENCE,
            (False, "named file not in the diff: entrypoint/review_gate.py"),
        ),
        ("Wire `present_fn` handler", EVIDENCE, (True, RECORDED_MET_REASON)),
        ("Wire `absent_fn` handler", UNRECORDED, (False, NO_RECORD_REASON)),
        ("Tests via uv run pytest pass", EVIDENCE, (True, RECORDED_MET_REASON)),
        ("Tests via uv run pytest pass", WITHOUT_TEST_FILE, (True, RECORDED_MET_REASON)),
        ("Tests via uv run pytest pass", CI_NOT_GREEN, (False, CI_NOT_GREEN_REASON)),
        ("Run `pytest` until it is green", CI_NOT_GREEN, (False, CI_NOT_GREEN_REASON)),
        ("The lint task passes", CI_NOT_GREEN, (False, CI_NOT_GREEN_REASON)),
        (GENERAL_CRITERION, EVIDENCE, (True, RECORDED_MET_REASON)),
        (GENERAL_CRITERION, CI_NOT_GREEN, (True, RECORDED_MET_REASON)),
        (GENERAL_CRITERION, UNRECORDED, (False, NO_RECORD_REASON)),
    ],
)
def test_an_unticked_criterion_is_met_only_by_a_recorded_met_verdict_that_the_demoting_rules_leave_standing(
    criterion: str, evidence: PullRequestEvidence, verdict: tuple[bool, str]
) -> None:
    assert criterion_verdict(criterion, False, evidence) == verdict


@pytest.mark.parametrize(
    ("comment", "verdict"),
    [
        (None, (False, NO_RECORD_REASON)),
        (f"Met: {GENERAL_CRITERION} (PR #41 at head abc1234)", (True, ATTESTED_REASON)),
        (f"Met: {GENERAL_CRITERION} (PR 41 at head abc1234)", (True, ATTESTED_REASON)),
        (f"Met: {GENERAL_CRITERION} (PR https://github.com/o/r/pull/41 at head 1a2b3c4d)", (True, ATTESTED_REASON)),
        (
            f"Met: Another criterion (PR #40 at head 0a1b2c3d)\nMet: {GENERAL_CRITERION} (PR #41 at head abc1234)",
            (True, ATTESTED_REASON),
        ),
        (f"Thanks!\n\nMet: {GENERAL_CRITERION} (PR #41 at head abc1234)\n\nSee above.", (True, ATTESTED_REASON)),
        (f"{GENERAL_CRITERION} - PR #41 at head `abc1234`", (False, NO_RECORD_REASON)),
        (
            "> General   readiness `verified`.\n\npull request #41, head 0f9e8d7c6b5a",
            (False, NO_RECORD_REASON),
        ),
        (
            f"{GENERAL_CRITERION}: https://github.com/org/repo/pull/41 at 1a2b3c4d",
            (False, NO_RECORD_REASON),
        ),
        (
            f"Met: {GENERAL_CRITERION} (PR #41 at head abc1234)\nbut it still fails on main",
            (False, NO_RECORD_REASON),
        ),
        (f"Not met: {GENERAL_CRITERION} (PR #41 at head abc1234)", (False, NO_RECORD_REASON)),
        (f"Met: {GENERAL_CRITERION} (PR #41 at head abc1234) - not really", (False, NO_RECORD_REASON)),
        (f"Met: {GENERAL_CRITERION} (PR #41 at head defaced)", (False, NO_RECORD_REASON)),
        (f"Met: {GENERAL_CRITERION} (PR #41)", (False, NO_RECORD_REASON)),
        (f"Met: {GENERAL_CRITERION} partly (PR #41 at head abc1234)", (False, NO_RECORD_REASON)),
        (
            f"- [x] {GENERAL_CRITERION}\nMet: {GENERAL_CRITERION} (PR #41 at head abc1234)",
            (False, NO_RECORD_REASON),
        ),
    ],
)
def test_a_ticked_criterion_without_a_recorded_verdict_needs_an_attesting_comment(
    comment: str | None, verdict: tuple[bool, str]
) -> None:
    evidence = _attested_by(UNRECORDED, comment, GENERAL_CRITERION) if comment else UNRECORDED

    assert criterion_verdict(GENERAL_CRITERION, True, evidence) == verdict


def test_attestation_never_meets_an_unticked_criterion_and_a_ticked_one_is_still_met_by_the_record() -> None:
    attested = _attested_by(UNRECORDED, f"Met: {GENERAL_CRITERION} (PR #41 at head abc1234)", GENERAL_CRITERION)

    assert criterion_verdict(GENERAL_CRITERION, False, attested) == (False, NO_RECORD_REASON)
    assert criterion_verdict("Update `src/feature.py`", True, EVIDENCE) == (True, RECORDED_MET_REASON)
    assert criterion_verdict("Add `src/absent.py`", True, EVIDENCE) == (
        False,
        "named file not in the diff: src/absent.py",
    )


def _issue_wordings(intent_criterion: str) -> list[str]:
    without_full_stop = intent_criterion.removesuffix(".")
    return [
        intent_criterion,
        f"{without_full_stop} (slice: #11)",
        intent_criterion.replace("`", ""),
        f"  {without_full_stop.replace(' ', '  ', 3)}",
    ]


@pytest.mark.parametrize("intent_criterion", INTENT_CRITERIA)
def test_an_issue_criterion_worded_like_an_intent_criterion_is_among_the_intent_criteria(
    intent_criterion: str,
) -> None:
    for issue_wording in _issue_wordings(intent_criterion):
        assert criterion_verdict(issue_wording, False, WITH_INTENT)[1] != NOT_IN_INTENT_REASON


def test_intent_membership_excludes_only_when_the_intent_lists_criteria() -> None:
    part_of_an_intent_criterion = "the engine never removes a tick"
    absent_from_the_intent = "Update `src/feature.py`"

    assert criterion_verdict(part_of_an_intent_criterion, False, WITH_INTENT)[1] == RECORDED_MET_REASON
    assert criterion_verdict(absent_from_the_intent, False, WITH_INTENT) == (False, NOT_IN_INTENT_REASON)
    assert criterion_verdict(absent_from_the_intent, False, EVIDENCE) == (True, RECORDED_MET_REASON)


def test_intent_membership_needs_live_wording_that_matches_whole_words() -> None:
    assert criterion_verdict("~~Wholly struck~~", False, WITH_INTENT) == (False, NOT_IN_INTENT_REASON)
    assert criterion_verdict("ngine never removes a ti", False, WITH_INTENT) == (False, NOT_IN_INTENT_REASON)
    for too_short in ("tick", "the", "the engine"):
        assert criterion_verdict(too_short, False, WITH_INTENT) == (False, NOT_IN_INTENT_REASON)


def test_an_attested_tick_is_met_even_when_the_intent_does_not_list_the_criterion() -> None:
    attested = _attested_by(WITH_INTENT, f"Met: {GENERAL_CRITERION} (PR #41 at head abc1234)", GENERAL_CRITERION)

    assert criterion_verdict(GENERAL_CRITERION, True, attested) == (True, ATTESTED_REASON)
    assert criterion_verdict(GENERAL_CRITERION, True, WITH_INTENT) == (False, NOT_IN_INTENT_REASON)


@pytest.mark.parametrize(
    "listed_or_quoted",
    [STRUCK_IN_THE_MIDDLE, "General readiness verified."],
    ids=["with_the_struck_wording", "live_wording_only"],
)
def test_a_criterion_struck_in_the_middle_is_matched_on_its_live_wording_by_the_intent_and_by_a_comment(
    listed_or_quoted: str,
) -> None:
    listed = replace(UNRECORDED, intent_criteria=(listed_or_quoted,))
    comment = f"Met: {listed_or_quoted} (PR #41 at head abc1234)"
    quoted = _attested_by(listed, comment, STRUCK_IN_THE_MIDDLE)

    assert criterion_verdict(STRUCK_IN_THE_MIDDLE, False, listed) == (False, NO_RECORD_REASON)
    assert criterion_verdict(GENERAL_CRITERION, False, listed) == (False, NO_RECORD_REASON)
    assert criterion_verdict(STRUCK_IN_THE_MIDDLE, True, quoted) == (True, ATTESTED_REASON)
    assert criterion_verdict("General draft readiness verified", True, quoted) == (False, NOT_IN_INTENT_REASON)


def test_a_criterion_is_superseded_only_when_a_reference_follows_its_struck_start() -> None:
    assert is_superseded("~~Add `src/old.py`~~ superseded by #12")
    assert is_superseded("~~Add `src/old.py`~~ _superseded by #9_")
    assert is_superseded("~~Add `src/old.py`~~ (Superseded by PR #9).")
    assert is_superseded("~~Add `src/old.py`~~ superseded by https://github.com/o/r/pull/9")
    assert is_superseded("~~Add `src/old.py`~~ superseded by maintainer decision 2026-12-01")
    assert not is_superseded("~~Add `src/old.py`~~")
    assert not is_superseded("~~Add `src/old.py`~~ (slice: #11)")
    assert not is_superseded("~~Add `src/old.py`~~ (Superseded by `src/new.py`)")
    assert not is_superseded("~~Add `src/old.py`~~ _superseded_")
    assert not is_superseded("~~Add `src/old.py`~~ __Superseded__ (slice: #11)")
    assert not is_superseded("~~Add a.py~~ superseded by #9; still add `src/config.yaml`")
    assert not is_superseded("~~Add `src/old.py`~~ superseded by #9 and #10")
    assert not is_superseded("~~Add `src/old.py`~~ superseded by maintainer decision")
    assert not is_superseded("~~Add~~ Update `src/feature.py`")
    assert not is_superseded("~~Add~~ Create src/x.py")
    assert not is_superseded("~~old~~ new wording")
    assert not is_superseded("~~Add~~ superseded_paths stay listed")
    assert not is_superseded("~~Add~~ _supersededness_ is reported")
    assert not is_superseded("Keep the ~~old~~ new wording in `src/feature.py`")
    assert not is_superseded("Superseded criteria are ~~never~~ not counted")


def test_a_reworded_criterion_is_judged_on_the_wording_that_is_not_struck() -> None:
    reworded = "~~Add `src/absent.py` with `absent_fn`~~ Update `src/feature.py`"

    assert criterion_verdict(reworded, False, EVIDENCE) == (True, RECORDED_MET_REASON)
    assert criterion_verdict("~~Add~~ Rework `src/other.py`", False, EVIDENCE) == (
        False,
        "named file not in the diff: src/other.py",
    )
    assert criterion_verdict("~~old~~ new wording", False, UNRECORDED) == (False, NO_RECORD_REASON)


def test_slice_annotation_is_split_from_the_criterion() -> None:
    assert split_slice_annotation("Add `src/later.py` (slice: #11)") == ("Add `src/later.py`", "#11")
    assert split_slice_annotation("Add `src/later.py`") == ("Add `src/later.py`", None)
    assert split_slice_annotation("Add `src/later.py` (slice: )") == ("Add `src/later.py`", None)
    assert criterion_verdict("Update `src/feature.py` (slice: #11)", False, EVIDENCE) == (
        False,
        "delivered by its slice card: #11",
    )


SECTION_RUN_ONE = pull_request_section(PR_URL, "abc1234", 7, [{"text": "Add `src/x.py`", "met": False, "reason": "r"}])
NUMBERED_ITEMS = "1. [ ] Update `src/feature.py`\n2) [x] Add `src/other.py`\n"


@pytest.mark.parametrize(
    ("line", "counted"),
    [
        ("1. [ ] a", True),
        ("2) [x] b", True),
        ("+ [X] c", True),
        ("  3. [ ] d", True),
        ("10. [ ] e", True),
        ("1.[ ] e", False),
        ("- [y] f", False),
        ("1. Run the migration", False),
        (
            "- Add `src/x.py`: this pull request cannot meet it (r); to be delivered in #9 (as named by the criterion)",
            False,
        ),
    ],
)
def test_numbered_and_plus_sign_items_are_counted_and_prose_lists_are_not(line: str, counted: bool) -> None:
    assert (CHECKBOX_RE.match(line) is not None) is counted


@pytest.mark.parametrize(
    "issue_body",
    [
        f"{SECTION_RUN_ONE}\n{NUMBERED_ITEMS}",
        f"{SECTION_RUN_ONE}\n\n{NUMBERED_ITEMS}",
        f"## Pull request\n\n{NUMBERED_ITEMS}",
        f"## Pull request\n{PR_URL} at head `abc1234`\nPartial: 1 of 2 acceptance criteria met\n{NUMBERED_ITEMS}",
    ],
    ids=["engine_section_directly_above", "engine_section", "markerless_section", "markerless_engine_lines"],
)
def test_numbered_items_directly_under_the_section_survive_a_rewrite(issue_body: str) -> None:
    placed = place_pull_request_section(issue_body, SECTION_RUN_ONE)

    assert placed == f"{SECTION_RUN_ONE}\n\n{NUMBERED_ITEMS}"
    assert placed.count(PULL_REQUEST_HEADING) == 1


def test_a_paragraph_under_a_hand_written_section_is_kept_below_the_new_section_and_a_rerun_changes_nothing() -> None:
    hand_written = (
        "## Pull request\n\nReviewers: check the migration first.\n\n- [ ] Update `src/feature.py`\n\n## Notes\nx\n"
    )

    placed = place_pull_request_section(hand_written, SECTION_RUN_ONE)

    assert placed == (
        f"{SECTION_RUN_ONE}\n\nReviewers: check the migration first.\n\n- [ ] Update `src/feature.py`\n\n## Notes\nx\n"
    )
    assert place_pull_request_section(placed, SECTION_RUN_ONE) == placed
    assert holds_pull_request_section(placed) and not holds_pull_request_section("## Notes\nx\n")
    assert placed.count(PULL_REQUEST_HEADING) == 1


def test_an_unmet_criterion_worded_as_a_checkbox_is_not_kept_as_a_criterion_on_rerun() -> None:
    unmet = {"text": "[x] [ ] Add `src/x.py`", "met": False, "reason": "r"}
    section = pull_request_section(PR_URL, "abc1234", 7, [unmet])

    placed = place_pull_request_section("- [ ] a\n", section)

    assert "- Add `src/x.py`: this pull request cannot meet it" in section
    assert place_pull_request_section(placed, section) == placed == f"{section}\n\n- [ ] a\n"


def test_a_section_heading_inside_a_code_fence_is_no_section() -> None:
    fenced = "```\n## Pull request\n```\n- [ ] a\n"

    assert not holds_pull_request_section(fenced)
    assert place_pull_request_section(fenced, SECTION_RUN_ONE) == f"{SECTION_RUN_ONE}\n\n{fenced}"


@pytest.mark.parametrize(
    ("criterion", "evidence", "verdict"),
    [
        ("Only test modules (test_*.py) are scoped as tests", EVIDENCE, (True, RECORDED_MET_REASON)),
        (
            "Only test modules (test_*.py or *_test.py) are scoped as tests",
            WITHOUT_TEST_FILE,
            (False, "named file not in the diff: _test.py"),
        ),
        ("Every `*.json` file is formatted", EVIDENCE, (False, "named file not in the diff: *.json")),
        (
            "Files matching src/*.py or `config/?.yaml` stay sorted",
            EVIDENCE,
            (False, "named file not in the diff: config/?.yaml"),
        ),
        ("Update `src/feature.py` beside `src/*.py`", EVIDENCE, (True, RECORDED_MET_REASON)),
        ("Update src/feature.py beside *_absent.py and src/[ab].py", EVIDENCE, (False, NAMED_ABSENT_BRACKETED)),
        (
            "Update src/feature.py, not src/*/absent.py or absent.py*",
            EVIDENCE,
            (False, "named file not in the diff: absent.py"),
        ),
        (
            "Update src/feature.py and src/absent.py, not *_x.py",
            EVIDENCE,
            (False, "named file not in the diff: src/absent.py"),
        ),
        (
            "Link [src/absent.py](https://example.org/x) is updated",
            EVIDENCE,
            (False, "named file not in the diff: src/absent.py"),
        ),
    ],
)
def test_a_file_name_pattern_is_judged_as_a_glob(
    criterion: str, evidence: PullRequestEvidence, verdict: tuple[bool, str]
) -> None:
    assert criterion_verdict(criterion, False, evidence) == verdict


@pytest.mark.parametrize(
    "token",
    [
        "**src/config.yaml**",
        "__src/config.yaml__",
        "*src/config.yaml*",
        "_src/config.yaml_",
        "src/config.yaml?",
        "src/config.yaml[^1]",
        "src/config.yaml[1]",
        "src/config.yaml\u2020",
        "src/config.yaml*",
        "(**src/config.yaml**);",
        "`src/config.yaml`.",
    ],
)
def test_markup_footnotes_and_punctuation_around_a_path_never_make_it_a_pattern(token: str) -> None:
    assert criterion_verdict(f"Update {token} soon", False, EVIDENCE) == (
        False,
        "named file not in the diff: src/config.yaml",
    )


@pytest.mark.parametrize(
    ("pattern", "met"), [("src/*.py", True), ("test_?.py", False), ("**/*.py", True), ("`src/*.py`", True)]
)
def test_a_real_wildcard_inside_the_cleaned_token_is_judged_as_a_glob(pattern: str, met: bool) -> None:
    unmet = (False, f"named file not in the diff: {pattern.strip('`')}")
    verdict = (True, RECORDED_MET_REASON) if met else unmet
    assert criterion_verdict(f"Files matching {pattern} stay sorted", False, EVIDENCE) == verdict


@pytest.mark.parametrize("name", ["_flow_terminal.py", "__init__.py", "src/__init__.py"])
def test_leading_underscores_of_a_file_name_are_kept(name: str) -> None:
    assert criterion_verdict(f"Update {name}", False, EVIDENCE) == (False, f"named file not in the diff: {name}")


@pytest.mark.parametrize("separator", [",", ",/", " src/*/"], ids=["comma", "slash", "wildcard_dir"])
def test_a_long_path_only_line_is_checked_in_bounded_time(separator: str) -> None:
    criterion = "Update src/feature.py" + f"{separator}x.py" * 2000
    started = time.perf_counter()
    met, _reason = criterion_verdict(criterion, False, EVIDENCE)
    assert time.perf_counter() - started < 1.0
    assert met is False


def test_unverified_reasons_hold_the_missing_record_verdict_and_the_unread_merged_state_only() -> None:
    assert {NO_RECORD_REASON, ATTESTATION_UNREAD_REASON} == UNVERIFIED_REASONS
    assert NOT_IN_INTENT_REASON not in UNVERIFIED_REASONS


ROLLOUT = "Rollout agreed with the maintainer"
SIGN_OFF = "Sign-off recorded by the release owner"


def _engine_comment(pr_number: int, *rows: str) -> str:
    return "\n".join(
        [
            f"**Acceptance criteria partially met** — PR #{pr_number}.",
            "",
            *rows,
            "",
            resolution_marker(str(pr_number)),
        ]
    )


class MergedStateReader:
    def __init__(self, merged: set[str]) -> None:
        self.merged = merged
        self.asked: list[str] = []

    def __call__(self, number: str) -> bool:
        self.asked.append(number)
        return number in self.merged


@pytest.mark.parametrize(
    ("comments", "attested"),
    [
        ([_engine_comment(41, f"- met: {ROLLOUT}")], {ROLLOUT}),
        ([f"Not met: {ROLLOUT} (PR #1, head abc1234)"], set()),
        ([f"{ROLLOUT} is unmet in PR #1 at head abc1234"], set()),
        ([f"> {ROLLOUT}\n\nnot checked yet, PR #1 at head abc1234"], set()),
        ([f"> {ROLLOUT}: not checked\n\nPR #1 at head abc1234"], set()),
        ([_engine_comment(41, f"- unmet: {ROLLOUT} (reason)")], set()),
        ([_engine_comment(41, f"- not checked: {ROLLOUT} (reason)")], set()),
        ([_engine_comment(40, f"- met: {ROLLOUT}")], set()),
        ([_engine_comment(42, f"- met: {ROLLOUT}")], set()),
        ([_engine_comment(40, f"- met: {ROLLOUT}"), _engine_comment(41, f"- met: {SIGN_OFF}")], {SIGN_OFF}),
        ([f"- met: {ROLLOUT}"], set()),
        ([f"Met: {ROLLOUT} (PR #1 at head abc1234)"], {ROLLOUT}),
    ],
    ids=[
        "met_row_of_a_merged_earlier_pull_request",
        "not_met_comment",
        "unmet_comment",
        "quote_and_citation_in_free_wording",
        "not_checked_in_the_quoting_paragraph",
        "unmet_row",
        "not_checked_row",
        "met_row_of_an_open_pull_request",
        "met_row_of_the_current_pull_request",
        "merged_and_open_side_by_side",
        "met_row_without_the_engine_marker_or_a_citation",
        "closed_met_line",
    ],
)
def test_an_attestation_counts_only_from_a_merged_earlier_pull_request_or_the_closed_met_line(
    comments: list[str], attested: set[str]
) -> None:
    reader = MergedStateReader({"41"})

    assert attestations([ROLLOUT, SIGN_OFF], comments, "42", reader)[0] == attested
    assert "42" not in reader.asked


def test_the_merged_state_is_asked_once_per_earlier_pull_request_and_only_for_a_ticked_met_row() -> None:
    reader = MergedStateReader({"41"})
    comments = [_engine_comment(41, f"- met: {ROLLOUT}"), _engine_comment(41, f"- met: {ROLLOUT}")]

    assert attestations([ROLLOUT], comments, "42", reader)[0] == {ROLLOUT}
    assert reader.asked == ["41"]
    assert attestations([], comments, "42", reader)[0] == frozenset()
    assert attestations([SIGN_OFF], comments, "42", reader)[0] == frozenset()
    assert reader.asked == ["41"]


def test_a_criterion_that_itself_says_unmet_can_still_be_attested() -> None:
    criterion = "Do not refuse merely because named criteria are unmet"
    comment = f"Met: {criterion} (PR #41 at head abc1234)"

    assert attestations([criterion], [comment], "42", MergedStateReader(set()))[0] == {criterion}


def _gate_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gh: CardMoveFakeGh, intent_criteria: list[str] | None = None
) -> tuple[int, dict[str, Any]]:
    _wire_gate(monkeypatch, gh)
    context = _make_context(tmp_path)
    if intent_criteria is not None:
        context.intent_data["acceptance_criteria"] = intent_criteria
    result: dict[str, Any] = {}
    exit_code = apply_terminal_gate(context, 0, result)
    return exit_code, json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "issue_body",
    [
        "1. [ ] Update `src/feature.py`\n2. [ ] Add `src/missing.py`\n",
        "- [ ] Update `src/feature.py`\n+ [ ] Add `src/missing.py`\n",
        "1) [ ] Update `src/feature.py`\n  * [ ] Add `src/missing.py`\n",
    ],
    ids=["numbered_only", "plus_sign_beside_dash", "parenthesised_and_indented"],
)
def test_numbered_and_plus_sign_items_in_the_body_are_counted_by_the_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, issue_body: str
) -> None:
    gh = CardMoveFakeGh(issue_body=issue_body)

    exit_code, state = _gate_run(tmp_path, monkeypatch, gh)

    assert exit_code == 0
    assert len(state["acceptance_verification"]["boxes"]) == 2
    assert state["acceptance_verification"]["unmet_boxes"] == ["Add `src/missing.py`"]
    assert "Partial: 1 of 2 acceptance criteria met" in gh.issue_body
    assert "] Update `src/feature.py`" in gh.issue_body and "[ ] Update" not in gh.issue_body


def test_numbered_items_in_a_comment_are_ticked_when_met_and_named_when_unmet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = CardMoveFakeGh(issue_body="Criteria are in the comment below.\n")
    gh.issue_comments = [{"id": 555, "body": "1) [ ] Update `src/feature.py`\n2) [ ] Add `src/missing.py`\n"}]

    exit_code, state = _gate_run(tmp_path, monkeypatch, gh)

    assert exit_code == 0
    assert gh.issue_comments[0]["body"] == "1) [x] Update `src/feature.py`\n2) [ ] Add `src/missing.py`\n"
    assert "Partial: 1 of 2 acceptance criteria met" in gh.issue_body
    assert "- Add `src/missing.py`: this pull request cannot meet it" in gh.issue_body
    assert state["card_move"]["moved"] is True


@pytest.mark.parametrize(
    ("issue_body", "intent_criteria"),
    [
        (f"- [ ] {ROLLOUT}\n", [ROLLOUT, "Update `src/feature.py`"]),
        (f"- [ ] {ROLLOUT}\n", None),
        (f"- [ ] Update `src/feature.py`\n- [ ] {ROLLOUT}\n", None),
        (f"- [ ] Reads `src/config.yaml` and updates it\n- [ ] {ROLLOUT}\n", None),
    ],
    ids=["listed_by_the_intent", "intent_lists_none", "beside_a_met_item", "beside_a_named_file_not_in_the_diff"],
)
def test_a_prose_criterion_without_a_recorded_verdict_blocks_the_card_move_and_is_named(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    issue_body: str,
    intent_criteria: list[str] | None,
) -> None:
    monkeypatch.setattr(acceptance_mod, "recorded_verdicts", recorded_verdicts)
    gh = CardMoveFakeGh(issue_body=issue_body)

    exit_code, state = _gate_run(tmp_path, monkeypatch, gh, intent_criteria)

    assert exit_code == 1
    assert "the review loop recorded no acceptance check" in capsys.readouterr().err
    assert state["status"] == "not_ready"
    assert state["acceptance_verification"]["error"] == "acceptance_check_record_missing"
    assert ROLLOUT in state["acceptance_verification"]["unverified_boxes"]
    assert gh.mutations == [] and "pr comment" not in gh.subcommands()
    assert "card_move" not in state and "## Pull request" not in gh.issue_body


@pytest.mark.parametrize(
    ("merged", "failing_state_read", "moved"),
    [({"41"}, False, True), (set(), False, True), ({"41"}, True, False)],
    ids=["earlier_pull_request_merged", "earlier_pull_request_open", "state_unreadable"],
)
def test_a_tick_met_by_a_merged_earlier_pull_request_stays_met_on_a_later_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, merged: set[str], failing_state_read: bool, moved: bool
) -> None:
    judged_unmet = recording_judge(lambda asked: judged(asked, {ROLLOUT: "the rollout is not in this diff"}))
    monkeypatch.setattr(acceptance_mod, "recorded_verdicts", judged_unmet)
    gh = CardMoveFakeGh(issue_body=f"- [x] {ROLLOUT}\n- [ ] Update `src/feature.py`\n")
    gh.issue_comments = [{"id": 700, "body": _engine_comment(41, f"- met: {ROLLOUT}")}]
    gh.merged_pull_requests = frozenset(merged)
    gh.failing_commands = (("pr", "view", "41", "--json", "state"),) if failing_state_read else ()

    exit_code, state = _gate_run(tmp_path, monkeypatch, gh)

    assert ["gh", "pr", "view", "41", "--json", "state"] in gh.calls
    assert exit_code == (0 if moved else 1)
    assert ("card_move" in state) is moved
    reason_by_merged_state = {"41": ATTESTED_REASON, "": "the rollout is not in this diff"}
    if moved:
        assert state["acceptance_verification"]["boxes"][0]["reason"] == reason_by_merged_state["".join(merged)]


@pytest.mark.parametrize(
    ("merged_state", "reason"),
    [
        (True, ATTESTED_REASON),
        (False, "named file not in the diff: src/config.yaml"),
        (None, ATTESTATION_UNREAD_REASON),
    ],
    ids=["earlier_pull_request_merged", "earlier_pull_request_open", "state_unreadable"],
)
def test_a_failed_merged_state_read_leaves_a_ticked_path_criterion_unverified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    merged_state: bool | None,
    reason: str,
) -> None:
    criterion = "Add `src/config.yaml`"
    gh = CardMoveFakeGh(issue_body=f"- [x] {criterion}\n- [ ] Update `src/feature.py`\n")
    gh.issue_comments = [{"id": 702, "body": _engine_comment(41, f"- met: {criterion}")}]
    gh.merged_pull_requests = frozenset({"41"}) if merged_state is not False else frozenset()
    gh.failing_commands = (("pr", "view", "41", "--json", "state"),) if merged_state is None else ()
    moved = merged_state is not None

    exit_code, state = _gate_run(tmp_path, monkeypatch, gh)

    assert exit_code == (0 if moved else 1)
    assert ("card_move" in state) is moved
    assert state["acceptance_verification"]["boxes"][0]["reason"] == reason
    if not moved:
        assert state["status"] == "not_ready" and gh.mutations == []
        assert state["acceptance_verification"]["unverified_boxes"] == [criterion]
        assert state["acceptance_verification"]["unmet_boxes"] == []
        assert f"attesting it could not be read for: {criterion}" in capsys.readouterr().err


def test_a_failed_merged_state_read_leaves_a_tick_the_intent_does_not_list_unverified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = CardMoveFakeGh(issue_body=f"- [x] {ROLLOUT}\n- [ ] Update `src/feature.py`\n")
    gh.issue_comments = [{"id": 703, "body": _engine_comment(41, f"- met: {ROLLOUT}")}]
    gh.merged_pull_requests = frozenset({"41"})
    gh.failing_commands = (("pr", "view", "41", "--json", "state"),)

    exit_code, state = _gate_run(tmp_path, monkeypatch, gh, ["Update `src/feature.py`"])

    assert exit_code == 1
    assert state["status"] == "not_ready" and "card_move" not in state and gh.mutations == []
    assert state["acceptance_verification"]["boxes"][0]["reason"] == ATTESTATION_UNREAD_REASON
    assert state["acceptance_verification"]["unverified_boxes"] == [ROLLOUT]
    assert state["acceptance_verification"]["unmet_boxes"] == []
    assert f"attesting it could not be read for: {ROLLOUT}" in capsys.readouterr().err


def test_an_unreadable_merged_state_is_neither_attested_nor_dropped() -> None:
    comments = [_engine_comment(41, f"- met: {ROLLOUT}"), _engine_comment(43, f"- met: {SIGN_OFF}")]

    def reader(number: str) -> bool | None:
        return None if number == "41" else True

    assert attestations([ROLLOUT, SIGN_OFF], comments, "42", reader) == ({SIGN_OFF}, {ROLLOUT})


def test_an_attested_item_is_reported_as_attested_and_not_as_verified_at_the_current_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = CardMoveFakeGh(issue_body=f"- [x] {ROLLOUT}\n- [ ] Update `src/feature.py`\n")
    gh.issue_comments = [{"id": 701, "body": f"Met: {ROLLOUT} (PR #40 at head 0a1b2c3d)"}]
    note = "attested by an earlier record, not verified at the current head"

    exit_code, state = _gate_run(tmp_path, monkeypatch, gh)

    assert exit_code == 0 and state["card_move"]["moved"] is True
    resolution = gh.issue_comments[-1]["body"]
    assert resolution.startswith(
        f"**All acceptance criteria met** — 1 verified against PR #42 at head `abc1234`; 1 {note}.\n"
    )
    assert f"\n- attested: {ROLLOUT} ({note})\n" in resolution
    expected_met = "\n- met: Update `src/feature.py` (evidence: src/feature.py)\n"
    assert expected_met in resolution and f"- met: {ROLLOUT}" not in resolution
    assert f"All 2 acceptance criteria met\n\n- {ROLLOUT}: {note}\n" in gh.issue_body
    rerun_exit_code, _rerun_state = _gate_run(tmp_path, monkeypatch, gh)
    assert rerun_exit_code == 0 and gh.issue_body.count(f"- {ROLLOUT}: {note}") == 1


OTHER_CHANGES = replace(EVIDENCE, changed_paths=("src/other.py", "tests/test_other.py"))
STRUCK_THEN_LIVE = "~~Add a.py~~ superseded by #9; still add `src/config.yaml`"


@pytest.mark.parametrize(
    ("criterion", "ticked", "comment", "named_file"),
    [
        ("Reads `src/config.yaml` and updates it; tests pass", False, None, "src/config.yaml"),
        ("Download `data/model.json` into `src/other.py`", False, None, "data/model.json"),
        ("Editing src/other.py triggers `docs/guide.md` regeneration", False, None, "docs/guide.md"),
        ("Stop reading `src/config.yaml` and delete the file; tests pass", False, None, "src/config.yaml"),
        ("Update src/config.yaml so that src/other.py reads src/config.yaml", False, None, "src/config.yaml"),
        ("Update **src/config.yaml**; tests pass", False, None, "src/config.yaml"),
        ("Update src/other.py and **src/config.yaml**", False, None, "src/config.yaml"),
        ("Is the key in src/config.yaml? Covered by a test", False, None, "src/config.yaml"),
        (STRUCK_THEN_LIVE, False, None, "src/config.yaml"),
        (
            "Add `src/config.yaml`",
            True,
            "Add `src/config.yaml` is not done yet; tried PR #40 at head 0a1b2c3d",
            "src/config.yaml",
        ),
        (
            "Add `src/config.yaml`",
            True,
            "Add `src/config.yaml` still failing; PR #40 at head 0a1b2c3d",
            "src/config.yaml",
        ),
        (
            "Add `src/config.yaml`",
            True,
            "Add `src/config.yaml` never delivered; PR #40 at head 0a1b2c3d",
            "src/config.yaml",
        ),
    ],
    ids=[
        "read_and_updated",
        "downloaded",
        "triggered",
        "no_longer_read",
        "updated_then_read",
        "bold",
        "bold_beside_a_changed_path",
        "question_mark",
        "struck_start_then_live_text",
        "not_done_yet",
        "still_failing",
        "never_delivered",
    ],
)
def test_every_named_path_missing_from_the_diff_is_unmet_whatever_the_wording(
    criterion: str, ticked: bool, comment: str | None, named_file: str
) -> None:
    attested = attestations([criterion] if ticked else [], [comment] if comment else [], "42", lambda _n: False)[0]
    evidence = replace(OTHER_CHANGES, attested_criteria=attested)

    assert not is_superseded(criterion)
    assert criterion_verdict(criterion, ticked, evidence) == (False, f"named file not in the diff: {named_file}")


def test_a_named_file_missing_from_the_diff_still_moves_a_partly_met_card_and_keeps_refs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = CardMoveFakeGh(issue_body="- [ ] Update `src/feature.py`\n- [ ] Reads `src/config.yaml` and updates it\n")

    exit_code, state = _gate_run(tmp_path, monkeypatch, gh)

    assert exit_code == 0
    assert len(gh.mutations) == 1 and "option=opt_in_review" in gh.mutations[0]
    assert state["card_move"] == {"moved": True, "issue_number": 1843, "column": "In review"}
    assert "Partial: 1 of 2 acceptance criteria met" in gh.issue_body
    assert (
        "- Reads `src/config.yaml` and updates it: this pull request cannot meet it"
        " (named file not in the diff: src/config.yaml); to be delivered in a follow-up slice of #1843\n"
    ) in gh.issue_body
    pr_body_edits = [call[call.index("--body") + 1] for call in gh.calls if call[1:3] == ["pr", "edit"]]
    assert pr_body_edits and all("Refs #1843" in body and "Closes" not in body for body in pr_body_edits)


def test_a_held_row_keeps_the_earlier_met_evidence_for_the_next_run_but_attests_nothing() -> None:
    held = {
        "text": "Update `src/feature.py`",
        "met": False,
        "reason": UNTICKED_WITHOUT_NEW_EVIDENCE_REASON,
        "evidence": (),
        "held_evidence": ("src/feature.py", "tests/test_feature.py"),
    }
    body = resolution_row(held)

    assert list(earlier_met_rows(body, with_held=True).values()) == [["src/feature.py", "tests/test_feature.py"]]
    assert earlier_met_rows(body) == {}


@pytest.mark.parametrize("token", ["docs/notes.txt", "`docs/notes.txt`", "./config/app.ini"])
def test_a_slashed_path_with_an_unlisted_extension_missing_from_the_diff_is_unmet(token: str) -> None:
    named = token.strip("`")
    assert criterion_verdict(f"Update {token} too", False, EVIDENCE) == (False, f"named file not in the diff: {named}")


@pytest.mark.parametrize("token", ["`Dockerfile.dev`", "Dockerfile.dev", "'Dockerfile.dev'"])
def test_a_file_at_head_with_an_unlisted_extension_missing_from_the_diff_is_unmet(token: str) -> None:
    at_head = replace(EVIDENCE, path_exists_at_head=lambda path: path == "Dockerfile.dev")

    assert criterion_verdict(f"Pin {token} to the base", False, at_head) == (
        False,
        "named file not in the diff: Dockerfile.dev",
    )
    in_diff = replace(at_head, changed_paths=(*EVIDENCE.changed_paths, "Dockerfile.dev"))
    assert criterion_verdict(f"Pin {token} to the base", False, in_diff) == (True, RECORDED_MET_REASON)


def test_a_dotted_name_that_resolves_to_a_code_name_or_abbreviation_is_not_a_file() -> None:
    with_code = replace(EVIDENCE, is_code_name=lambda token: token == "state.consensus")
    assert criterion_verdict("The loop sets `state.consensus`", False, with_code) == (True, RECORDED_MET_REASON)
    assert criterion_verdict("Never read os.environ directly", False, EVIDENCE) == (True, RECORDED_MET_REASON)
    assert criterion_verdict("Wrap it, e.g. in a guard", False, EVIDENCE) == (True, RECORDED_MET_REASON)


@pytest.mark.parametrize(
    ("criterion", "expected_file"),
    [
        ("Update main.rs", "main.rs"),
        ("Update schema.proto", "schema.proto"),
        ("Add tests for main.rs", "main.rs"),
    ],
)
def test_missing_bare_file_with_known_extension_is_unmet(criterion: str, expected_file: str) -> None:
    assert criterion_verdict(criterion, False, EVIDENCE) == (False, f"named file not in the diff: {expected_file}")


def test_undecided_bare_name_gets_open_for_a_person_and_deleted_file_is_not_missing() -> None:
    assert criterion_verdict("Check notes.xyz", False, EVIDENCE) == (False, "open for a person: notes.xyz")
    deleted = replace(EVIDENCE, deleted_or_renamed_paths=("src/legacy.rs",))
    assert criterion_verdict("Delete legacy.rs", False, deleted) == (True, RECORDED_MET_REASON)


@pytest.mark.parametrize(
    ("criterion", "expected_met"),
    [
        ("`uv run pytest` passes", True),
        ("The lint task passes", True),
        ("CI checks pass", True),
        ("Run a live smoke test against staging", False),
        ("Live smoke test passes", False),
        ("A parked card is never launched fresh; a test proves it", False),
        ("Live health check returns 200", False),
        ("Check that the rollout completes cleanly", False),
    ],
)
def test_not_shown_by_diff_only_promotes_ci_passing_criteria_on_green_ci(criterion: str, expected_met: bool) -> None:
    from sandbox_executor.acceptance_contract import NOT_SHOWN_BY_DIFF, CriterionVerdict
    from sandbox_executor.flow.issue_criteria import normalised_criterion
    from sandbox_executor.flow.review.acceptance_verdict import open_for_person_criteria

    verdict = CriterionVerdict(criterion, NOT_SHOWN_BY_DIFF, "requires execution")
    evidence = replace(EVIDENCE, ci_green=True, recorded={normalised_criterion(criterion): verdict})

    met, reason = criterion_verdict(criterion, False, evidence)

    assert met is expected_met
    if expected_met:
        assert reason == RECORDED_MET_REASON
        assert open_for_person_criteria([verdict]) == ()
    else:
        assert reason == "open for a person: requires execution"
        assert open_for_person_criteria([verdict]) == ((criterion, "requires execution"),)


@pytest.mark.parametrize("slice_delivered", [True, False], ids=["completed_slice_card", "open_slice_card"])
def test_sliced_criterion_omitted_from_intent_criteria_is_judged_against_its_slice_card(
    slice_delivered: bool,
) -> None:
    queried: list[tuple[str, str]] = []

    def _delivers(target: str, criterion: str) -> bool:
        queried.append((target, criterion))
        return slice_delivered

    evidence = replace(
        EVIDENCE,
        intent_criteria=("Update src/feature.py",),
        slice_card_delivers=_delivers,
    )

    met, reason = criterion_verdict("Deliver billing (slice: #11)", False, evidence)

    assert queried == [("#11", "Deliver billing")]
    assert (met, reason) == (slice_delivered, "delivered by its slice card: #11")
