from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from sandbox_executor.orchestration.issue_coverage import (
    FULL_SUITE_DECLARED_DEFERRED,
    ISSUE_DOCUMENT_SEPARATOR,
    NO_ACCEPTANCE_SECTION,
    NO_FULL_SUITE,
    RATCHET_AND_BUDGET_FILES,
    CoverageRecordError,
    coverage_errors,
    fetch_issue_markdown,
    full_suite_errors,
    issue_coverage_errors,
    item_key,
    load_coverage_record,
    parse_acceptance_items,
    ratchet_errors,
)

REPOSITORY_ROOT = Path(__file__).resolve().parents[4]
RATCHET_CONFIG_FILE = "holon-config/hygiene/whole_tree_ratchets.json"
FAKE_GH_TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0"
GH_JSON_TAIL = ["--json", "body,comments", "--jq", '[.body] + [.comments[].body] | join("\\u0000")']
TICKED_MARKDOWN = "## Acceptance\n- [x] a\n- [X] b\n- [x] ~~c~~ superseded by d\n- [ ] e\n"
MIXED_MARKDOWN = "## Acceptance\n- plain\n1. numbered\n- [ ] empty\n- [x] ticked\n"


def _passing_full_suite() -> dict[str, object]:
    return {"base_sha": "abc1234", "exit_code": 0, "failed": 0, "passed": 12}


def _failing_full_suite() -> dict[str, object]:
    return {"base_sha": "abc1234", "exit_code": 1, "failed": 2, "passed": 12}


_FAILING_FULL_SUITE_ERRORS = ["full_suite.exit_code must be 0, got 1", "full_suite.failed must be 0, got 2"]


class _FakeRun:
    def __init__(self, *, returncode: int = 0, stdout: str = "", stderr: str = "", missing: bool = False) -> None:
        self.calls: list[tuple[list[str], dict[str, object]]] = []
        self._returncode = returncode
        self._stdout = stdout
        self._stderr = stderr
        self._missing = missing

    def __call__(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append((argv, kwargs))
        if self._missing:
            raise FileNotFoundError(2, "No such file or directory", "gh")
        return subprocess.CompletedProcess(argv, self._returncode, stdout=self._stdout, stderr=self._stderr)


def test_parse_collects_items_under_every_acceptance_section_heading() -> None:
    markdown = "\n".join(
        [
            "## Acceptance criteria",
            "- first",
            "### CHECK",
            "- second",
            "## Gaps to close",
            "- third",
            "#### Next steps",
            "- fourth",
            "## Done When",
            "- fifth",
            "- first",
        ]
    )
    assert parse_acceptance_items(markdown) == ["first", "second", "third", "fourth", "fifth", "first"]


def test_parse_stops_at_the_next_heading_of_the_same_level() -> None:
    markdown = "\n".join(
        [
            "## Acceptance",
            "- kept one",
            "### Detail",
            "- kept two",
            "## Notes",
            "- dropped",
            "# Top",
            "- dropped too",
        ]
    )
    assert parse_acceptance_items(markdown) == ["kept one", "kept two"]


def test_parse_keeps_checked_and_unchecked_items_and_joins_wrapped_lines() -> None:
    markdown = "\n".join(
        [
            "## Acceptance",
            "- [ ] a",
            "- [x] b wraps",
            "  onto the next line",
            "- c",
            "1. d",
            "",
            "a closing paragraph",
        ]
    )
    assert parse_acceptance_items(markdown) == ["a", "b wraps onto the next line", "c", "d"]


@pytest.mark.parametrize("fence", ["```", "~~~", "````"])
def test_parse_skips_fenced_code_blocks_inside_an_acceptance_section(fence: str) -> None:
    markdown = "\n".join(
        [
            "## Acceptance",
            "- before the fence",
            f"{fence}sh",
            "# a shell comment, not a heading",
            "- a fenced line, not an item",
            "```" if fence == "````" else "",
            fence,
            "- after the fence",
        ]
    )

    assert parse_acceptance_items(markdown) == ["before the fence", "after the fence"]


def test_parse_ignores_lists_under_other_headings() -> None:
    markdown = "\n".join(["- before any heading", "## Context", "- [ ] context item", "## Acceptance", "- real"])
    assert parse_acceptance_items(markdown) == ["real"]


def test_item_key_ignores_checkbox_strikethrough_and_case() -> None:
    assert item_key("[x] ~~Run  The Suite~~") == item_key("run the suite") == "run the suite"


def test_every_item_mapped_or_excluded_passes() -> None:
    record: dict[str, object] = {
        "Run the suite": "test_suite_runs",
        "[x] Docs updated": ["test_docs_one", "test_docs_two"],
        "excluded": {"Deploy to prod": {"reason": "a later slice"}},
    }
    assert coverage_errors(["run the suite", "Docs updated", "Deploy to prod"], record) == []


def test_unmapped_item_is_reported_by_text() -> None:
    errors = coverage_errors(["Covered", "Forgotten item"], {"Covered": "test_covered"})
    assert len(errors) == 1
    assert "Forgotten item" in errors[0]


def test_excluded_item_needs_a_reason() -> None:
    excluded = {"No reason": {}, "Empty reason": {"reason": "  "}, "Not a dict": "because"}
    errors = coverage_errors(list(excluded), {"excluded": excluded, "Empty value": ""})
    assert len(errors) == 3
    for item, error in zip(excluded, errors, strict=True):
        assert item in error


def test_reserved_keys_never_cover_an_item() -> None:
    record: dict[str, object] = {
        "full_suite": _passing_full_suite(),
        "excluded": {"other": {"reason": "x"}},
        "maintainer_instruction": "keep it",
    }
    errors = coverage_errors(["full_suite", "excluded", "maintainer_instruction"], record)
    assert len(errors) == 3


def test_full_suite_missing_is_refused() -> None:
    assert full_suite_errors({}) == [NO_FULL_SUITE]


def test_full_suite_failures_and_bad_sha_are_reported_per_field() -> None:
    errors = full_suite_errors({"full_suite": {"base_sha": "XYZ", "exit_code": 1, "failed": 2, "passed": 0}})
    assert len(errors) == 4
    for field, error in zip(("base_sha", "exit_code", "failed", "passed"), errors, strict=True):
        assert f"full_suite.{field}" in error
    assert full_suite_errors({"full_suite": _passing_full_suite()}) == []


def test_bool_counts_are_not_accepted_as_passed() -> None:
    full_suite = {**_passing_full_suite(), "passed": True, "exit_code": False}
    errors = full_suite_errors({"full_suite": full_suite})
    assert len(errors) == 2
    assert any("full_suite.passed" in error for error in errors)
    assert any("full_suite.exit_code" in error for error in errors)


def test_ratchet_or_budget_item_needs_a_maintainer_instruction() -> None:
    ratchet_item = "Lower the baseline in test_broad_except_ratchet.py"
    budget_item = "Raise the entry in holon-config/hygiene/module_budgets.json"
    items = [ratchet_item, budget_item, "Docs updated"]
    for record in ({}, {"maintainer_instruction": ""}, {"maintainer_instruction": "   "}):
        errors = ratchet_errors(items, record)
        assert len(errors) == 2
        assert ratchet_item in errors[0]
        assert "apps/sandbox-executor/tests/test_broad_except_ratchet.py" in errors[0]
        assert budget_item in errors[1]
        assert "for holon-config/hygiene/module_budgets.json:" in errors[1]
        assert all("maintainer instruction" in error for error in errors)
    assert ratchet_errors(items, {"maintainer_instruction": "lower the ratchet to 3"}) == []


def test_the_file_set_equals_the_committed_ratchet_configuration() -> None:
    config = json.loads((REPOSITORY_ROOT / RATCHET_CONFIG_FILE).read_text(encoding="utf-8"))
    assert sorted(RATCHET_AND_BUDGET_FILES) == sorted([*config["ratchet_paths"], RATCHET_CONFIG_FILE])


@pytest.mark.parametrize("path", RATCHET_AND_BUDGET_FILES)
def test_an_item_naming_a_listed_file_is_refused_with_its_path(path: str) -> None:
    name = Path(path).name
    for mention in (name, path, name.upper(), f"`{path}`."):
        item = f"Update {mention}"
        errors = ratchet_errors([item], {})
        assert len(errors) == 1
        assert f"for {path}: {item}" in errors[0]


@pytest.mark.parametrize("wording", ["Read", "Never edit", "Change"])
def test_the_wording_around_a_listed_file_is_not_interpreted(wording: str) -> None:
    item = f"{wording} module_budgets.json"
    errors = ratchet_errors([item], {})
    assert len(errors) == 1
    assert "holon-config/hygiene/module_budgets.json" in errors[0]
    assert ratchet_errors([item], {"maintainer_instruction": "follow the item"}) == []


def test_an_item_naming_several_listed_files_gives_one_error_with_every_path() -> None:
    errors = ratchet_errors(["Run check_module_budgets.py against module_budgets.json"], {})
    assert len(errors) == 1
    assert "scripts/check_module_budgets.py, holon-config/hygiene/module_budgets.json" in errors[0]


@pytest.mark.parametrize(
    "longer_name",
    [
        "old_module_budgets.json",
        "my-module_budgets.json",
        "module_budgets.json.bak",
        "module_budgets.jsonl",
        "module_budgets.json-old",
        "x.module_budgets.json",
        "test_check_module_budgets.py",
    ],
)
def test_a_longer_file_name_containing_a_listed_name_is_not_refused(longer_name: str) -> None:
    assert ratchet_errors([f"Update {longer_name}"], {}) == []


@pytest.mark.parametrize(
    "item",
    [
        "Ratchet lowered",
        "Module budget unchanged",
        "skips the sync when the remaining GraphQL budget is below the low-budget reserve threshold",
    ],
)
def test_an_item_with_only_the_words_ratchet_or_budget_is_not_refused(item: str) -> None:
    assert ratchet_errors([item], {}) == []


def test_fetch_builds_the_gh_command_for_qualified_and_bare_refs() -> None:
    run = _FakeRun(stdout="## Acceptance\n- a\n")
    assert fetch_issue_markdown("owner/repo#12", run=run) == "## Acceptance\n- a\n"
    assert fetch_issue_markdown("#12", run=run) == "## Acceptance\n- a\n"
    (qualified_argv, kwargs), (bare_argv, _) = run.calls
    assert qualified_argv == ["gh", "issue", "view", "12", "--repo", "owner/repo", *GH_JSON_TAIL]
    assert bare_argv == ["gh", "issue", "view", "12", *GH_JSON_TAIL]
    assert kwargs["timeout"] == 30
    assert kwargs["text"] is True
    assert kwargs["capture_output"] is True


@pytest.mark.parametrize("ref", ["12", "owner#12", "owner/repo#x", "#0", "owner/repo#12; rm"])
def test_fetch_rejects_a_malformed_ref(ref: str) -> None:
    run = _FakeRun()
    with pytest.raises(CoverageRecordError):
        fetch_issue_markdown(ref, run=run)
    assert run.calls == []


def test_fetch_reports_gh_failure_and_missing_gh() -> None:
    failing = _FakeRun(returncode=1, stderr=f"HTTP 404 with token {FAKE_GH_TOKEN}\n")
    with pytest.raises(CoverageRecordError) as failure:
        fetch_issue_markdown("#7", run=failing)
    assert "HTTP 404" in str(failure.value)
    assert FAKE_GH_TOKEN not in str(failure.value)
    with pytest.raises(CoverageRecordError, match="gh is not installed"):
        fetch_issue_markdown("#7", run=_FakeRun(missing=True))


def test_no_acceptance_section_is_an_error() -> None:
    errors = issue_coverage_errors("## Context\n- not acceptance\n", {"full_suite": _passing_full_suite()})
    assert errors == [NO_ACCEPTANCE_SECTION]


def test_load_record_rejects_missing_invalid_and_non_object_files(tmp_path: Path) -> None:
    invalid = tmp_path / "invalid.json"
    invalid.write_text("{not json", encoding="utf-8")
    non_object = tmp_path / "list.json"
    non_object.write_text("[1, 2]", encoding="utf-8")
    for path in (tmp_path / "missing.json", invalid, non_object):
        with pytest.raises(CoverageRecordError) as failure:
            load_coverage_record(path)
        assert str(path) in str(failure.value)
    valid = tmp_path / "record.json"
    record = {"Run the suite": "test_suite", "full_suite": _passing_full_suite()}
    valid.write_text(json.dumps(record), encoding="utf-8")
    assert load_coverage_record(valid) == record


def test_parse_without_ticked_items_skips_ticked_and_struck_through_items() -> None:
    assert parse_acceptance_items(TICKED_MARKDOWN, include_ticked=False) == ["e"]


def test_parse_without_ticked_items_keeps_items_with_no_checkbox_or_an_empty_one() -> None:
    assert parse_acceptance_items(MIXED_MARKDOWN, include_ticked=False) == ["plain", "numbered", "empty"]


def test_parse_default_still_returns_ticked_items() -> None:
    assert parse_acceptance_items(MIXED_MARKDOWN) == ["plain", "numbered", "empty", "ticked"]
    assert parse_acceptance_items(TICKED_MARKDOWN) == ["a", "b", "~~c~~ superseded by d", "e"]


def test_ticked_item_missing_from_the_record_is_not_reported() -> None:
    record = {"empty": "test_empty", "plain": "test_plain", "numbered": "test_numbered"}
    assert issue_coverage_errors(MIXED_MARKDOWN, {**record, "full_suite": _passing_full_suite()}) == []


def test_unticked_item_missing_from_the_record_is_still_reported_by_name() -> None:
    record = {"ticked": "test_ticked", "plain": "test_plain", "numbered": "test_numbered"}
    errors = issue_coverage_errors(MIXED_MARKDOWN, {**record, "full_suite": _passing_full_suite()})
    assert len(errors) == 1
    assert "empty" in errors[0]


def test_an_issue_with_only_ticked_items_has_no_coverage_errors_and_no_missing_section_error() -> None:
    markdown = "## Acceptance\n- [x] a\n- [X] ~~b~~ superseded by c\n"
    assert issue_coverage_errors(markdown, {"full_suite": _passing_full_suite()}) == []


def test_ratchet_check_ignores_a_ticked_ratchet_item() -> None:
    markdown = "## Acceptance\n- [x] keep the baseline in test_broad_except_ratchet.py\n- [ ] covered\n"
    assert issue_coverage_errors(markdown, {"covered": "test_covered", "full_suite": _passing_full_suite()}) == []


def test_deferred_full_suite_excuses_the_missing_run_and_still_refuses_the_failing_run() -> None:
    failing: dict[str, object] = {"e": "test_e", "full_suite": _failing_full_suite()}
    assert issue_coverage_errors(TICKED_MARKDOWN, {"e": "test_e"}, defer_full_suite=True) == []
    assert issue_coverage_errors(TICKED_MARKDOWN, failing, defer_full_suite=True) == full_suite_errors(failing)
    assert full_suite_errors(failing) == _FAILING_FULL_SUITE_ERRORS


@pytest.mark.parametrize(
    ("record", "errors_when_required", "errors_when_excused"),
    [
        pytest.param({}, [NO_FULL_SUITE], [], id="absent"),
        pytest.param({"full_suite": FULL_SUITE_DECLARED_DEFERRED}, [], [], id="declared"),
        pytest.param({"full_suite": _passing_full_suite()}, [], [], id="passing"),
        pytest.param(
            {"full_suite": _failing_full_suite()}, _FAILING_FULL_SUITE_ERRORS, _FAILING_FULL_SUITE_ERRORS, id="failing"
        ),
    ],
)
def test_the_full_suite_rule_excuses_only_an_absent_field(
    record: dict[str, object], errors_when_required: list[str], errors_when_excused: list[str]
) -> None:
    assert full_suite_errors(record) == errors_when_required
    assert full_suite_errors(record, missing_run_excused=False) == errors_when_required
    assert full_suite_errors(record, missing_run_excused=True) == errors_when_excused


@pytest.mark.parametrize(
    "near_miss",
    ["Deferred", "DEFERRED", " deferred ", "deferred\n", "", None, [FULL_SUITE_DECLARED_DEFERRED], True],
)
@pytest.mark.parametrize("missing_run_excused", [False, True])
def test_a_value_that_only_looks_like_the_declared_deferral_is_refused(
    near_miss: object, missing_run_excused: bool
) -> None:
    record = {"e": "test_e", "full_suite": near_miss}
    assert full_suite_errors(record, missing_run_excused=missing_run_excused) == ["full_suite is not an object"]
    errors = issue_coverage_errors(TICKED_MARKDOWN, record, defer_full_suite=missing_run_excused)
    assert errors == ["full_suite is not an object"]


def test_a_record_declaring_the_deferral_passes_without_the_option() -> None:
    record = {"e": "test_e", "full_suite": FULL_SUITE_DECLARED_DEFERRED}
    assert issue_coverage_errors(TICKED_MARKDOWN, record) == []
    assert issue_coverage_errors(TICKED_MARKDOWN, record, defer_full_suite=True) == []


def test_the_declared_deferral_hides_no_uncovered_item_and_no_ratchet_item() -> None:
    ratchet_item = "keep the baseline in test_broad_except_ratchet.py"
    markdown = f"## Acceptance\n- [ ] uncovered item\n- [ ] {ratchet_item}\n"
    record = {ratchet_item: "test_ratchet", "full_suite": FULL_SUITE_DECLARED_DEFERRED}
    errors = issue_coverage_errors(markdown, record)
    assert len(errors) == 2
    assert "uncovered item" in errors[0]
    assert "maintainer instruction" in errors[1]
    assert ratchet_item in errors[1]
    assert issue_coverage_errors("## Context\n- not acceptance\n", record) == [NO_ACCEPTANCE_SECTION]


def test_full_suite_is_still_required_by_default_through_issue_coverage_errors() -> None:
    failing: dict[str, object] = {"e": "test_e", "full_suite": {"base_sha": "abc1234", "exit_code": 1, "failed": 2}}
    assert issue_coverage_errors(TICKED_MARKDOWN, {"e": "test_e"}) == [NO_FULL_SUITE]
    assert issue_coverage_errors(TICKED_MARKDOWN, failing) == full_suite_errors(failing)
    assert len(full_suite_errors(failing)) == 3


def test_fetch_returns_the_body_followed_by_the_comment_bodies() -> None:
    joined = ISSUE_DOCUMENT_SEPARATOR.join(["body text", "first comment", "second comment\n"])
    run = _FakeRun(stdout=joined)
    assert fetch_issue_markdown("owner/repo#12", run=run) == joined
    assert [argv for argv, _ in run.calls] == [["gh", "issue", "view", "12", "--repo", "owner/repo", *GH_JSON_TAIL]]


def test_ticked_items_in_a_comment_are_ignored_and_an_unticked_item_in_a_comment_is_checked() -> None:
    body = "## Acceptance\n- [ ] body item\n"
    comment = "## Acceptance\n- [x] ~~old~~ superseded by new\n- [ ] comment item\n"
    record = {"body item": "test_body", "full_suite": _passing_full_suite()}
    errors = issue_coverage_errors(f"{body}{ISSUE_DOCUMENT_SEPARATOR}{comment}", record)
    assert len(errors) == 1
    assert "comment item" in errors[0]


def test_a_heading_less_comment_after_a_trailing_acceptance_section_adds_no_items() -> None:
    body = "## Acceptance\n- [ ] body item\n"
    comment = "Thanks, some notes:\n- unrelated bullet\n- another bullet\n"
    record = {"body item": "test_body", "full_suite": _passing_full_suite()}
    assert issue_coverage_errors(f"{body}{ISSUE_DOCUMENT_SEPARATOR}{comment}", record) == []


def test_an_unclosed_fence_in_the_body_does_not_swallow_a_comment_acceptance_section() -> None:
    body = "## Context\n```\nunclosed fence\n"
    comment = "## Acceptance\n- comment item\n"
    assert parse_acceptance_items(f"{body}{ISSUE_DOCUMENT_SEPARATOR}{comment}") == ["comment item"]
