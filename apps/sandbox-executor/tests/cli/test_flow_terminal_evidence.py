from __future__ import annotations

from dataclasses import replace

import pytest
from sandbox_executor.cli.commands._flow_terminal_attestation import attested_criteria
from sandbox_executor.cli.commands._flow_terminal_evidence import (
    ATTESTED_REASON,
    NO_CHANGED_TEST_FILE_REASON,
    NO_CHECKABLE_EVIDENCE_REASON,
    NOT_IN_INTENT_REASON,
    UNREADABLE_PATCH_REASON,
    UNVERIFIED_REASONS,
    PullRequestEvidence,
    criterion_verdict,
    is_superseded,
    needs_full_patch,
    split_slice_annotation,
)
from sandbox_executor.cli.commands._flow_terminal_pr_section import (
    CHECKBOX_RE,
    PULL_REQUEST_HEADING,
    holds_pull_request_section,
    place_pull_request_section,
    pull_request_section,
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
LEDGER_PATH = "holon-knowledge/ledger/pending/intents/I-1-demo.jsonl"
PLAN_PATH = "plans/I-1-demo/P-1.md"
LEDGER_ROW = '+{"acceptance_criteria": ["Wire `quoted_fn` handler", "Gate reuses `entrypoint/quoted_gate.py`"]}'
PLAN_LINE = "+- Wire `quoted_fn` so the gate reuses `entrypoint/quoted_gate.py`"
CODE_LINE = "+def present_fn():"
PR_URL = "https://github.com/org/repo/pull/42"


def _attested_by(evidence: PullRequestEvidence, comment: str, ticked_text: str) -> PullRequestEvidence:
    attested = attested_criteria([ticked_text], [comment], "42", lambda _number: False)
    return replace(evidence, attested_criteria=attested)


def _git_file_diff(path: str, added_line: str) -> str:
    return (
        f"diff --git a/{path} b/{path}\nindex 1111111..2222222 100644\n--- a/{path}\n+++ b/{path}\n"
        f"@@ -1 +1,2 @@\n context\n{added_line}\n"
    )


GIT_PATCH = PullRequestPatch(
    _git_file_diff(LEDGER_PATH, LEDGER_ROW)
    + _git_file_diff("src/feature.py", CODE_LINE)
    + _git_file_diff(PLAN_PATH, PLAN_LINE)
)
FILES_LISTING_PATCH = PullRequestPatch(
    f"{LEDGER_PATH}\n@@ -0,0 +1 @@\n{LEDGER_ROW}\nsrc/feature.py\n@@ -1 +1,2 @@\n context\n{CODE_LINE}\n"
    f"{PLAN_PATH}\nplans/I-1-demo/P-0.md\n@@ -1 +1,2 @@\n context\n{PLAN_LINE}"
)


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


@pytest.mark.parametrize("patch", [GIT_PATCH, FILES_LISTING_PATCH], ids=["git_patch", "files_listing"])
def test_a_symbol_or_a_reused_path_quoted_only_in_the_flow_bookkeeping_files_is_no_evidence(
    patch: PullRequestPatch,
) -> None:
    evidence = replace(EVIDENCE, changed_paths=(LEDGER_PATH, "src/feature.py", PLAN_PATH), patch=patch)

    assert criterion_verdict("Wire `quoted_fn` handler", False, evidence) == (
        False,
        "missing symbol in diff: quoted_fn",
    )
    assert criterion_verdict("Gate reuses `entrypoint/quoted_gate.py`", False, evidence) == (
        False,
        "missing changed path: entrypoint/quoted_gate.py",
    )
    assert criterion_verdict("Wire `demo` handler", False, evidence) == (False, "missing symbol in diff: demo")
    assert criterion_verdict("Wire `present_fn` handler", False, evidence) == (True, "diff_evidence_matched")
    assert criterion_verdict("Wire `feature` handler", False, evidence) == (True, "diff_evidence_matched")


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
    evidence = _attested_by(EVIDENCE, comment, GENERAL_CRITERION) if comment else EVIDENCE

    assert criterion_verdict(GENERAL_CRITERION, True, evidence) == verdict


def test_attestation_never_meets_an_unticked_criterion_and_a_ticked_one_is_still_met_by_the_diff() -> None:
    attested = _attested_by(EVIDENCE, f"{GENERAL_CRITERION} - PR #41 at head abc1234", GENERAL_CRITERION)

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
    attested = _attested_by(WITH_INTENT, f"{GENERAL_CRITERION} - PR #41 at head abc1234", GENERAL_CRITERION)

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
    listed = replace(EVIDENCE, intent_criteria=(listed_or_quoted,))
    comment = f"> {listed_or_quoted}\n\nPR #41 at head abc1234"
    quoted = _attested_by(listed, comment, STRUCK_IN_THE_MIDDLE)

    assert criterion_verdict(STRUCK_IN_THE_MIDDLE, False, listed) == (False, NO_CHECKABLE_EVIDENCE_REASON)
    assert criterion_verdict(GENERAL_CRITERION, False, listed) == (False, NO_CHECKABLE_EVIDENCE_REASON)
    assert criterion_verdict(STRUCK_IN_THE_MIDDLE, True, quoted) == (True, ATTESTED_REASON)
    assert criterion_verdict("General draft readiness verified", True, quoted) == (False, NOT_IN_INTENT_REASON)


def test_a_criterion_is_superseded_only_when_no_live_wording_follows_its_struck_start() -> None:
    assert is_superseded("~~Add `src/old.py`~~ superseded by #12")
    assert is_superseded("~~Add `src/old.py`~~ (Superseded by `src/new.py`)")
    assert is_superseded("~~Add `src/old.py`~~")
    assert is_superseded("~~Add `src/old.py`~~ (slice: #11)")
    assert is_superseded("~~Add `src/old.py`~~ _superseded by #9_")
    assert is_superseded("~~Add `src/old.py`~~ _superseded_")
    assert is_superseded("~~Add `src/old.py`~~ __Superseded__ (slice: #11)")
    assert not is_superseded("~~Add~~ Update `src/feature.py`")
    assert not is_superseded("~~Add~~ Create src/x.py")
    assert not is_superseded("~~old~~ new wording")
    assert not is_superseded("~~Add~~ superseded_paths stay listed")
    assert not is_superseded("~~Add~~ _supersededness_ is reported")
    assert not is_superseded("Keep the ~~old~~ new wording in `src/feature.py`")
    assert not is_superseded("Superseded criteria are ~~never~~ not counted")


def test_a_reworded_criterion_is_judged_on_the_wording_that_is_not_struck() -> None:
    reworded = "~~Add `src/absent.py` with `absent_fn`~~ Update `src/feature.py`"

    assert criterion_verdict(reworded, False, EVIDENCE) == (True, "changed_path_matched")
    assert criterion_verdict("~~Add~~ Rework `src/other.py`", False, EVIDENCE) == (
        False,
        "missing changed path: src/other.py",
    )
    assert criterion_verdict("~~old~~ new wording", False, EVIDENCE) == (False, NO_CHECKABLE_EVIDENCE_REASON)
    assert needs_full_patch([(reworded, False)], EVIDENCE) is False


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
            _attested_by(EVIDENCE, "Wire present_fn handler - PR #41 at head abc1234", "Wire `present_fn` handler"),
            False,
        ),
    ],
)
def test_the_full_patch_is_read_only_for_a_symbol_or_a_reused_path_that_the_diff_must_decide(
    criterion: str, ticked: bool, evidence: PullRequestEvidence, full_patch_needed: bool
) -> None:
    assert needs_full_patch([(criterion, ticked)], evidence) is full_patch_needed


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
        ("- Add `src/x.py`: this pull request cannot meet it (r); to be delivered in #9", False),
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


def test_a_section_heading_inside_a_code_fence_is_no_section() -> None:
    fenced = "```\n## Pull request\n```\n- [ ] a\n"

    assert not holds_pull_request_section(fenced)
    assert place_pull_request_section(fenced, SECTION_RUN_ONE) == f"{SECTION_RUN_ONE}\n\n{fenced}"


def _patch_with_symbol_on(line_kind: str, listing: bool) -> PullRequestPatch:
    lines = {
        "removed": ("@@ -1,2 +1 @@", "-def moved_fn():", " kept"),
        "context": ("@@ -1,2 +1,3 @@", " def moved_fn():", "+kept"),
        "hunk_header": ("@@ -1,2 +1,3 @@ def moved_fn():", " kept", "+more"),
        "added": ("@@ -1 +1,2 @@", " kept", "+def moved_fn():"),
    }[line_kind]
    header = "src/feature.py" if listing else _git_file_diff("src/feature.py", "+x").split("@@")[0].rstrip("\n")
    return PullRequestPatch("\n".join([header, *lines]) + "\n")


@pytest.mark.parametrize("listing", [False, True], ids=["git_patch", "files_listing"])
@pytest.mark.parametrize(
    ("line_kind", "verdict"),
    [
        ("removed", (False, "missing symbol in diff: moved_fn")),
        ("context", (False, "missing symbol in diff: moved_fn")),
        ("hunk_header", (False, "missing symbol in diff: moved_fn")),
        ("added", (True, "diff_evidence_matched")),
    ],
)
def test_a_symbol_is_evidence_only_on_an_added_line(line_kind: str, verdict: tuple[bool, str], listing: bool) -> None:
    evidence = replace(EVIDENCE, patch=_patch_with_symbol_on(line_kind, listing))

    assert criterion_verdict("Wire `moved_fn` handler", False, evidence) == verdict


def test_a_symbol_in_a_file_header_is_no_evidence_but_a_changed_path_is() -> None:
    patch = PullRequestPatch("--- a/src/moved_fn.py\n+++ b/src/moved_fn.py\n@@ -1 +1 @@\n-x\n+y\n")
    without_path = replace(EVIDENCE, changed_paths=("tests/test_feature.py",), patch=patch)

    assert criterion_verdict("Wire `moved_fn` handler", False, without_path)[0] is False
    with_path = replace(without_path, changed_paths=("src/moved_fn.py",))
    assert criterion_verdict("Wire `moved_fn` handler", False, with_path) == (True, "diff_evidence_matched")


@pytest.mark.parametrize(
    ("criterion", "evidence", "verdict"),
    [
        ("Only test modules (test_*.py or *_test.py) are scoped as tests", EVIDENCE, (True, "diff_evidence_matched")),
        (
            "Only test modules (test_*.py or *_test.py) are scoped as tests",
            WITHOUT_TEST_FILE,
            (False, NO_CHANGED_TEST_FILE_REASON),
        ),
        ("Every `*.json` file is formatted", EVIDENCE, (False, NO_CHECKABLE_EVIDENCE_REASON)),
        (
            "Files matching src/*_module.py or `config/?.yaml` stay sorted",
            EVIDENCE,
            (False, NO_CHECKABLE_EVIDENCE_REASON),
        ),
        ("Update `src/feature.py` beside `src/*.py`", EVIDENCE, (True, "changed_path_matched")),
        ("Update src/feature.py beside *_absent.py and src/[ab].py", EVIDENCE, (True, "changed_path_matched")),
        ("Update src/feature.py, not src/*/absent.py or absent.py*", EVIDENCE, (True, "changed_path_matched")),
        (
            "Update src/feature.py and src/absent.py, not *_x.py",
            EVIDENCE,
            (False, "missing changed path: src/absent.py"),
        ),
        (
            "Link [src/absent.py](https://example.org/x) is updated",
            EVIDENCE,
            (False, "missing changed path: src/absent.py"),
        ),
    ],
)
def test_a_file_name_pattern_is_no_named_path(
    criterion: str, evidence: PullRequestEvidence, verdict: tuple[bool, str]
) -> None:
    assert criterion_verdict(criterion, False, evidence) == verdict


def test_unverified_reasons_hold_the_unread_patch_and_the_missing_checkable_evidence_only() -> None:
    assert {UNREADABLE_PATCH_REASON, NO_CHECKABLE_EVIDENCE_REASON} == UNVERIFIED_REASONS
    assert NOT_IN_INTENT_REASON not in UNVERIFIED_REASONS
