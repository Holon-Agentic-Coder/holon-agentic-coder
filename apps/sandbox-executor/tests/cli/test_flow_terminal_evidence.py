from __future__ import annotations

from dataclasses import replace

import pytest
from sandbox_executor.cli.commands._flow_terminal_evidence import (
    ATTESTED_REASON,
    NO_CHANGED_TEST_FILE_REASON,
    NO_CHECKABLE_EVIDENCE_REASON,
    NOT_IN_INTENT_REASON,
    PullRequestEvidence,
    criterion_verdict,
    is_superseded,
    needs_full_patch,
    split_slice_annotation,
)
from sandbox_executor.flow.pr_changed_files import PullRequestPatch

READ_PATCH = PullRequestPatch("+from entrypoint.review_gate import gate\n+def present_fn():\n+    return gate()\n")
UNREAD_PATCH = PullRequestPatch("", "'gh pr diff 42' failed: HTTP 404: Not Found")
EVIDENCE = PullRequestEvidence(
    changed_paths=("src/feature.py", "tests/test_feature.py"), patch=READ_PATCH, ci_green=True
)
WITHOUT_TEST_FILE = replace(EVIDENCE, changed_paths=("src/feature.py", "src/contest/latest.py"))
CI_NOT_GREEN = replace(EVIDENCE, ci_green=False)
GENERAL_CRITERION = "General readiness verified"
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


@pytest.mark.parametrize(
    ("criterion", "evidence", "verdict"),
    [
        ("Update `src/feature.py`", EVIDENCE, (True, "changed_path_matched")),
        ("Update `src/feature.py` and `src/absent.py`", EVIDENCE, (False, "missing changed path: src/absent.py")),
        ("Gate reuses `entrypoint/review_gate.py`", EVIDENCE, (True, "changed_path_matched")),
        ("Add `present_fn` to `src/feature.py`", EVIDENCE, (True, "changed_path_matched")),
        ("Add `absent_fn` to `src/feature.py`", EVIDENCE, (False, "missing symbol in diff: absent_fn")),
        ("Wire `present_fn` handler", EVIDENCE, (True, "diff_evidence_matched")),
        ("Wire `present_fn` and `absent_fn`", EVIDENCE, (False, "missing symbol in diff: absent_fn")),
        ("Wire `absent_fn` handler", replace(EVIDENCE, patch=UNREAD_PATCH), (False, "pr_diff_unavailable")),
        ("Tests via uv run pytest pass", EVIDENCE, (True, "diff_evidence_matched")),
        ("Tests via uv run pytest pass", WITHOUT_TEST_FILE, (False, NO_CHANGED_TEST_FILE_REASON)),
        ("Tests via uv run pytest pass", CI_NOT_GREEN, (False, "ci_not_green")),
        ("Run `pytest` until it is green", EVIDENCE, (True, "diff_evidence_matched")),
        ("Run `pytest` until it is green", WITHOUT_TEST_FILE, (False, NO_CHANGED_TEST_FILE_REASON)),
        ("CI covers `present_fn`", EVIDENCE, (True, "diff_evidence_matched")),
        ("CI covers `absent_fn`", EVIDENCE, (False, "missing symbol in diff: absent_fn")),
        (
            "The lint task passes",
            replace(EVIDENCE, changed_paths=("pkg/feature_test.py",)),
            (True, "diff_evidence_matched"),
        ),
        (
            "The lint task passes",
            replace(EVIDENCE, changed_paths=("pkg/test_feature.py",)),
            (True, "diff_evidence_matched"),
        ),
        (GENERAL_CRITERION, EVIDENCE, (False, NO_CHECKABLE_EVIDENCE_REASON)),
    ],
)
def test_an_unticked_criterion_is_met_only_on_diff_evidence(
    criterion: str, evidence: PullRequestEvidence, verdict: tuple[bool, str]
) -> None:
    assert criterion_verdict(criterion, False, evidence) == verdict


@pytest.mark.parametrize(
    ("comment", "verdict"),
    [
        (None, (False, NO_CHECKABLE_EVIDENCE_REASON)),
        (f"{GENERAL_CRITERION} - PR #41 at head `abc1234`", (True, ATTESTED_REASON)),
        ("> General   readiness `verified`.\n\npull request #41, head 0f9e8d7c6b5a", (True, ATTESTED_REASON)),
        (f"{GENERAL_CRITERION}: https://github.com/org/repo/pull/41 at 1a2b3c4d", (True, ATTESTED_REASON)),
        (f"{GENERAL_CRITERION} in PR #41", (False, NO_CHECKABLE_EVIDENCE_REASON)),
        (f"{GENERAL_CRITERION} at head abc1234", (False, NO_CHECKABLE_EVIDENCE_REASON)),
        (f"{GENERAL_CRITERION} in PR #41, build 12345678", (False, NO_CHECKABLE_EVIDENCE_REASON)),
        ("Another criterion was met by PR #41 at head abc1234", (False, NO_CHECKABLE_EVIDENCE_REASON)),
    ],
)
def test_a_ticked_criterion_without_diff_evidence_needs_an_attesting_comment(
    comment: str | None, verdict: tuple[bool, str]
) -> None:
    evidence = replace(EVIDENCE, attesting_comments=(comment,) if comment else ())

    assert criterion_verdict(GENERAL_CRITERION, True, evidence) == verdict


def test_attestation_never_meets_an_unticked_criterion_and_a_ticked_one_is_still_met_by_the_diff() -> None:
    attested = replace(EVIDENCE, attesting_comments=(f"{GENERAL_CRITERION} - PR #41 at head abc1234",))

    assert criterion_verdict(GENERAL_CRITERION, False, attested) == (False, NO_CHECKABLE_EVIDENCE_REASON)
    assert criterion_verdict("Update `src/feature.py`", True, EVIDENCE) == (True, "changed_path_matched")
    assert criterion_verdict("Add `src/absent.py`", True, EVIDENCE) == (False, "missing changed path: src/absent.py")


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

    assert criterion_verdict(part_of_an_intent_criterion, False, WITH_INTENT)[1] == NO_CHECKABLE_EVIDENCE_REASON
    assert criterion_verdict(absent_from_the_intent, False, WITH_INTENT) == (False, NOT_IN_INTENT_REASON)
    assert criterion_verdict(absent_from_the_intent, False, EVIDENCE) == (True, "changed_path_matched")


def test_an_attested_tick_is_met_even_when_the_intent_does_not_list_the_criterion() -> None:
    attested = replace(WITH_INTENT, attesting_comments=(f"{GENERAL_CRITERION} - PR #41 at head abc1234",))

    assert criterion_verdict(GENERAL_CRITERION, True, attested) == (True, ATTESTED_REASON)
    assert criterion_verdict(GENERAL_CRITERION, True, WITH_INTENT) == (False, NOT_IN_INTENT_REASON)


def test_only_a_criterion_that_starts_struck_through_is_superseded() -> None:
    assert is_superseded("~~Add `src/old.py`~~ superseded by #12")
    assert not is_superseded("Keep the ~~old~~ new wording in `src/feature.py`")


def test_slice_annotation_is_split_from_the_criterion() -> None:
    assert split_slice_annotation("Add `src/later.py` (slice: #11)") == ("Add `src/later.py`", "#11")
    assert split_slice_annotation("Add `src/later.py`") == ("Add `src/later.py`", None)
    assert split_slice_annotation("Add `src/later.py` (slice: )") == ("Add `src/later.py`", None)


@pytest.mark.parametrize(
    ("criterion", "ticked", "evidence", "full_patch_needed"),
    [
        ("Wire `present_fn` handler", False, EVIDENCE, True),
        ("Gate reuses `entrypoint/review_gate.py`", False, EVIDENCE, True),
        ("Add `present_fn` to `src/feature.py`", True, EVIDENCE, True),
        ("Update `src/feature.py`", False, EVIDENCE, False),
        ("Tests via uv run `pytest` pass", False, EVIDENCE, False),
        ("Wire `present_fn` handler", False, WITH_INTENT, False),
        (
            "Wire `present_fn` handler",
            True,
            replace(EVIDENCE, attesting_comments=("Wire present_fn handler - PR #41 at head abc1234",)),
            False,
        ),
    ],
)
def test_the_full_patch_is_read_only_for_a_symbol_or_a_reused_path_that_the_diff_must_decide(
    criterion: str, ticked: bool, evidence: PullRequestEvidence, full_patch_needed: bool
) -> None:
    assert needs_full_patch([(criterion, ticked)], evidence) is full_patch_needed
