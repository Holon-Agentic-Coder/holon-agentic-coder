from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from sandbox_executor.orchestration.issue_coverage import (
    ISSUE_DOCUMENT_SEPARATOR,
    NO_ACCEPTANCE_SECTION,
    NO_FULL_SUITE,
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

FAKE_GH_TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0"
GH_JSON_TAIL = ["--json", "body,comments", "--jq", '[.body] + [.comments[].body] | join("\\u0000")']
TICKED_MARKDOWN = "## Acceptance\n- [x] a\n- [X] b\n- [x] ~~c~~ superseded by d\n- [ ] e\n"
MIXED_MARKDOWN = "## Acceptance\n- plain\n1. numbered\n- [ ] empty\n- [x] ticked\n"


def _passing_full_suite() -> dict[str, object]:
    return {"base_sha": "abc1234", "exit_code": 0, "failed": 0, "passed": 12}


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
    items = ["Ratchet lowered", "Module budget unchanged", "Docs updated"]
    for record in ({}, {"maintainer_instruction": ""}, {"maintainer_instruction": "   "}):
        errors = ratchet_errors(items, record)
        assert len(errors) == 2
        assert "Ratchet lowered" in errors[0]
        assert "Module budget unchanged" in errors[1]
        assert all("maintainer instruction" in error for error in errors)
    assert ratchet_errors(items, {"maintainer_instruction": "lower the ratchet to 3"}) == []


@pytest.mark.parametrize(
    "item",
    [
        "Never edit module_budgets.json",
        "Never edit `module_budgets.json`",
        "Do not touch the module budget file.",
        "don't modify any ratchet baseline",
        "don\u2019t modify any ratchet baseline",
        "Passes without editing holon-config/hygiene/module_budgets.json",
        "The flow must not prune the ratchet baseline",
        "Lands with tests, not editing the module budget file",
        "Never edit or prune the ratchet baseline",
        "Never edit holon-config/hygiene/module_budgets.json, any ratchet baseline or any ratchet configuration file.",
        "Do not edit tests/conftest.py or holon-config/hygiene/module_budgets.json.",
        "Raise the timeout without touching the module budget file",
        "Without editing module_budgets.json, tests are added",
        "Never change module_budgets.json",
        "Lint passes without changing the module budget",
        "Do not change the module budget ceiling",
        "Do not modify the complexity ratchet baseline",
        "Do not modify complexity ratchet baselines",
        "Never edit an existing ratchet baseline",
        "Never edit any of the ratchet baselines",
        "Do not edit the ratchet baseline in this PR",
        "Do not edit module_budgets.json in this PR",
        "Do not touch module_budgets.json at all",
        "Never edit, touch or prune the ratchet baseline",
        "Passes without editing, touching, or pruning the ratchet baseline",
        "Do not edit the ratchet baseline; do not lower it either",
        "Rename the helper and update its callers without editing module_budgets.json",
        "Split the module and update its imports without editing module_budgets.json",
        "Move the helper and update its tests without editing module_budgets.json",
        "Update both callers without touching module_budgets.json",
        "Add both tests without editing the module budget",
        "Never edit module_budgets.json; move the helper and update its tests",
        "Without editing module_budgets.json, update both callers",
        "Never edit module_budgets.json or raise the ceiling",
        "Do not edit the ratchet baseline; do not raise or lower it",
        "Never edit module_budgets.json; split the module instead of raising the limit",
        "Never edit module_budgets.json; add an entry to the changelog",
        "Never edit module_budgets.json; add a limit check",
        "Do not edit the ratchet baseline; the limit must not be raised",
        "Never edit module_budgets.json; do not add an entry or raise the limit",
        "Do not edit the ratchet baseline; do not lower the baseline or raise the ceiling",
        "Never edit module_budgets.json; add a threshold for retries",
        "Never edit module_budgets.json; set a cap on retries",
        "Never edit module_budgets.json; set a limit on retries",
        "Never edit module_budgets.json; never add an override or raise the limit",
        "Never edit module_budgets.json; do not raise the ceiling or lower the baseline",
        "Do not edit the ratchet baseline; do not add an entry or raise the limit",
        "Never edit module_budgets.json; raise the retry limit to 5",
        "Never edit module_budgets.json; the retry limit is raised to 5",
        "Never edit module_budgets.json; no override added",
        "Never edit module_budgets.json; no new override is added",
        "Never edit module_budgets.json; no override has been added",
        "Never edit module_budgets.json; add no override",
        "Never edit module_budgets.json; do not raise the limit to 900 or lower the baseline",
        "Never edit module_budgets.json; the limit must not be raised or the baseline lowered",
        "Never edit module_budgets.json; do not bypass the check or raise the limit",
        "Never edit module_budgets.json; add a changelog entry",
        "Never edit module_budgets.json; changelog entry added",
        "Never edit module_budgets.json; never let the ceiling be raised",
        "Never edit module_budgets.json; the ceiling is never raised",
        "Never edit module_budgets.json; ceiling not raised",
        "Add a changelog entry without editing module_budgets.json",
        "Raise the retry limit to 5 without editing module_budgets.json",
        "Raise the timeout by 5 without editing module_budgets.json",
        "Raise the timeout instead of raising the limit, without editing module_budgets.json",
        "Add a helper and add tests to it without editing module_budgets.json",
        "Move the helper and update it without editing module_budgets.json",
        "Add tests covering the limit without editing module_budgets.json",
        "Add tests that cover the limit without editing module_budgets.json",
        "Update the tests and check the limit without editing module_budgets.json",
        "Add a limit check without editing module_budgets.json",
        "Update the limit tests without editing module_budgets.json",
        "Update its callers without editing module_budgets.json",
        "Never edit module_budgets.json, any ratchet baseline or raise the ceiling",
        "Never edit module_budgets.json; the ceiling stays at 350",
        "Never edit module_budgets.json; tests cover the limit",
        "Never edit module_budgets.json; add tests and keep the limit",
        "Never edit module_budgets.json; the limit check is updated",
        "Add the module and its tests; never touch module_budgets.json or whole_tree_ratchets.json",
        "Never edit module_budgets.json; do not add, remove or raise the limit",
        "Never edit module_budgets.json; tests must not change",
        "Never edit module_budgets.json; no override added or limit raised",
        "Never edit module_budgets.json; without the ceiling being raised",
        "Never edit module_budgets.json; never let anyone raise the ceiling",
        "Never edit module_budgets.json; add a CHANGELOG.md entry",
        "Never edit module_budgets.json; set a cap on retries and add tests",
        "Never edit module_budgets.json; raise the memory limit to 5",
        "Never edit module_budgets.json; raise the timeout to its limit then add a test",
        "Set the page limit to 100 without editing module_budgets.json",
        "Set a cap on retries without editing module_budgets.json",
    ],
)
def test_negated_edit_of_a_ratchet_or_budget_file_is_not_refused(item: str) -> None:
    assert ratchet_errors([item], {}) == []


@pytest.mark.parametrize(
    "item",
    [
        "skips the sync when the remaining GraphQL budget is below the low-budget reserve threshold",
        "skip on full slots / low GraphQL budget",
        "skips the sync when the remaining GraphQL budget drops below 100",
        "waits until the GraphQL budget resets",
        "Skips when the GraphQL budget has dropped to zero",
        "Skips when the GraphQL budget drops to 0",
        "Waits until the GraphQL budget has reset",
        "Waits until the GraphQL budget is reset",
        "Drops calls when the GraphQL budget is low",
        "Stops the run when the token budget is dropped below 10",
        "Stops when the token budget dropped under 10",
        "Drops stale calls and logs the remaining GraphQL budget",
        "Waits until the GraphQL budget resets and the token budget recovers",
        "Skips when the GraphQL budget drops to 0 and the token budget is low",
        "Drops calls while the retry and token budget is low",
        "Drops calls over the token budget",
        "Drops connections and the retry budget is preserved",
        "Resets the counter and the token budget is unchanged",
        "Drops the oldest calls and the token budget is logged",
        "Resets the counter for the token budget",
        "Skips when the token budget dropped by the last call is low",
        "Drops requests and waits for the token budget",
        "Drops calls for the low GraphQL budget",
        "Stops when the token budget is dropped below the reserve threshold",
    ],
)
def test_runtime_budget_item_is_not_refused(item: str) -> None:
    assert ratchet_errors([item], {}) == []


@pytest.mark.parametrize(
    "item",
    [
        "Ratchet lowered",
        "Module budget unchanged",
        "Raise the budget for the module",
        "keep the ratchet baseline honest",
        "Line budget holds",
        "Budget is fine",
        "The ratchet must not be edited",
        "Raise the module budget without changing tests",
        "Do not edit tests when raising the module budget",
        "Do not edit tests, bump the budget",
        "Without editing tests, prune the ratchet baseline",
        "Without editing tests, the module budget and docs are raised",
        "Never edit module_budgets.json and lower the ratchet baseline",
        "Never edit the ratchet baseline but raise the module budget",
        "Never edit tests, ratchet baseline lowered to 3",
        "Never edit tests and keep the ratchet baseline at 3",
        "Never edit tests. Ratchet baseline",
        "Do not change anything except the ratchet baseline",
        "Do not edit the ratchet baseline unless the count falls",
        "Do not edit the ratchet baseline (unless the count falls)",
        "Do not edit the ratchet baseline and tests unless the count falls",
        "Except after a split, do not edit the ratchet baseline",
        "Cannot pass without editing the ratchet baseline",
        "Raise the low GraphQL budget",
        "Set the retry budget to 5",
        "Lower the remaining budget",
        "Add a remaining budget entry",
        "GraphQL budget and module budget hold",
        "Never edit the ratchet baseline. Lower it with the script.",
        "Never edit module_budgets.json, raise it to 900",
        "Do not edit the ratchet baseline; lower it to 3",
        "Do not edit the ratchet baselines in this PR; lower all of them later",
        "Never edit module_budgets.json, raise its limit",
        "Do not edit the ratchet baseline; it must be lowered",
        "Never edit module_budgets.json or the ratchet baseline, both can be raised",
        "Never edit the ratchet baseline; regenerate it",
        "Without editing, prune the ratchet baseline",
        "Never edit tests and refresh ratchet baselines",
        "Do not change anything other than the ratchet baseline",
        "Do not change files other than tests and the ratchet baseline",
        "Do not touch anything outside module budgets",
        "Do not edit only the ratchet baseline",
        "Do not edit the ratchet baseline in this PR unless the count falls",
        "Reset the retry budget to 5",
        "Drop the retry budget",
        "The retry budget dropped to 5",
        "Shrink the token budget",
        "Grow the request budget",
        "Rewrite the retry budget",
        "Create a retry budget",
        "Introduce a token budget",
        "Widen the request budget",
        "The retry budget is dropped",
        "Retry budget dropped",
        "The retry budget drops by 5",
        "The retry budget is reset to 5",
        "Never edit module_budgets.json, raise the ceiling to 900",
        "Never edit module_budgets.json, raise the limit to 900",
        "Never edit module_budgets.json; add an entry to it",
        "Never edit module_budgets.json; add an entry for the new module",
        "Never edit module_budgets.json; remove the old entries from it",
        "Never edit module_budgets.json; it gets raised to 900",
        "Never edit module_budgets.json; the line limit is raised to 900",
        "Never edit module_budgets.json; update the file",
        "Never edit module_budgets.json or the ratchet baseline; raise both to 900",
        "Do not edit the ratchet baseline; it needs to be lowered",
        "Do not edit the ratchet baseline; it has to be lowered",
        "Do not edit the ratchet baseline; it is to be lowered",
        "Do not edit the ratchet baseline; regenerate the baseline with the script",
        "Do not edit the ratchet baseline; drop the baseline to 3",
        "Do not edit the ratchet baseline; reset it",
        "Never edit the ratchet baseline; lower the baseline to 3",
        "Never edit the ratchet baseline; add an override",
        "Without editing the ratchet baseline by hand, lower it",
        "Drop both the retry and token budget",
        "Drop the retry and token budgets",
        "Drop the retry limit and the token budget",
        "Drop the retry limit, the wait and the token budget",
        "Token budget dropped, retries kept",
        "Retry budget dropped in favour of a timeout",
        "Retry budget dropped from the client",
        "The retry budget dropped in this PR",
        "The retry budget gets dropped",
        "The retry budget must drop",
        "Drop support for the retry budget",
        "Never edit module_budgets.json; raise the existing ceiling to 900",
        "Never edit module_budgets.json; raise the executor ceiling to 900",
        "Do not edit the ratchet baseline; lower the recorded baseline to 3",
        "Never edit module_budgets.json; ceiling is raised to 900",
        "Raise the module ceiling to 900 without editing module_budgets.json",
        "Raise the ceiling to 900 without editing module_budgets.json",
        "Lower the baseline to 3 without editing the ratchet file",
        "Regenerate it with the script, never edit the ratchet baseline",
        "Do not edit the ratchet baseline; baseline lowered to 3",
        "Never edit module_budgets.json; ceiling raised to 900",
        "Never edit module_budgets.json, ceiling raised to 900",
        "Never edit module_budgets.json; line limit raised to 900",
        "Never edit module_budgets.json; limits are raised to 900",
        "Lower it to 3 without editing the ratchet baseline",
        "Raise both to 900 without editing module_budgets.json",
        "Raise its limit without editing module_budgets.json",
        "Raise its ceiling to 900 without editing module_budgets.json",
        "It must be lowered to 3, but never edit the ratchet baseline",
        "Never edit module_budgets.json; raise the issue_coverage.py limit to 900",
        "Never edit module_budgets.json; raise the complexity limit to 900",
        "Never edit module_budgets.json; raise the module's limit to 900",
        "Never edit module_budgets.json; raise the retry and line limit to 900",
        "Never edit module_budgets.json; raise the timeout and the limit to 900",
        "Never edit module_budgets.json; raise the retry limit and the module limit to 900",
        "Never edit module_budgets.json; the limit for issue_coverage.py is raised to 900",
        "Never edit module_budgets.json; the limit is now raised to 900",
        "Never edit module_budgets.json; the baseline drops to 3",
        "Never edit module_budgets.json; raise the value of the ceiling",
        "Never edit module_budgets.json; raise the cap to 900",
        "Never edit module_budgets.json; the threshold is raised to 900",
        "Never edit module_budgets.json; entries added for the new module",
        "Never edit module_budgets.json; remove the stale entry",
        "Never edit module_budgets.json; do not skip tests, raise the ceiling",
        "Never edit module_budgets.json; do not add tests and raise the ceiling",
        "Never edit module_budgets.json; never skip a test but raise the limit",
        "Never edit module_budgets.json; do not forget to raise the ceiling",
        "Never edit module_budgets.json; override added for the new module",
        "Never edit module_budgets.json; raise the low ceiling to 900",
        "Split the helper and raise the module limit without editing module_budgets.json",
        "Lower the ceiling, then lint passes without editing module_budgets.json",
        "Never edit module_budgets.json, do not raise the timeout; lower the baseline",
        "Never edit module_budgets.json or, if needed, raise the ceiling",
        "The ceiling is raised to 900 without editing module_budgets.json",
        "Ceiling raised to 900 without editing module_budgets.json",
        "Never edit module_budgets.json; bump limit to 900",
        "Never edit module_budgets.json; allow a higher limit and raise it",
        "Do not edit the ratchet baseline; shrink the baseline",
        "Never edit module_budgets.json; the baseline must be regenerated",
        "Never edit module_budgets.json; double the per-module limit",
        "Never edit module_budgets.json; raise the line limit for scripts/foo.py",
        "Never edit module_budgets.json; raise the limit for api.py to 900",
        "Never edit module_budgets.json; the limit for the runtime module is raised to 900",
        "The token budget is dropped to zero",
        "Never edit module_budgets.json; tests must not change, raise the ceiling to 900",
        "Never edit module_budgets.json; if there is no room raise the ceiling to 900",
        "Never edit module_budgets.json; if there is no room the ceiling is raised to 900",
        "Never edit module_budgets.json; instead of splitting the module raise the ceiling to 900",
        "Never edit module_budgets.json; without delay raise the ceiling to 900",
        "Never edit module_budgets.json; tests do not fail or the ceiling is raised to 900",
        "Never edit module_budgets.json; remove the issue_coverage.py entry",
        "Never edit module_budgets.json; add an issue_coverage.py entry",
        "Never edit module_budgets.json; raise the complexity threshold to 900",
        "Never edit module_budgets.json; set a cap of 900 lines",
        "Never edit module_budgets.json; raise the ceiling for the retry-helper module to 900",
        "Never edit module_budgets.json; raise the ceiling for the retry helper to 900",
        "Never edit module_budgets.json; raise the ceiling for the retry and stall modules to 900",
        "Never edit module_budgets.json; raise the memory and line limit to 900",
        "Do not edit the ratchet baseline; the tests do not change, lower the baseline to 3",
        "Do not edit the ratchet baseline; no manual edits, regenerate it with the script",
        "The retry budget was dropped under this PR",
        "The token budget is dropped under the new design",
        "The retry budget is dropped by this PR when load is low",
        "Drop the now unused per-client retry budget",
        "Drop the no longer used retry budget",
        "Drop retries and the token budget",
    ],
)
def test_changed_or_unclear_ratchet_or_budget_item_stays_refused(item: str) -> None:
    errors = ratchet_errors([item], {})
    assert len(errors) == 1
    assert errors[0].endswith(f": {item}")


@pytest.mark.parametrize(
    ("item", "error_count"),
    [
        ("Drop " + "module m, " * 200 + "when the token budget is low", 1),
        ("When the GraphQL budget is low, drops " + "stale calls, " * 200, 0),
        ("Never edit module_budgets.json; do not raise " + "it or raise " * 200, 0),
    ],
    ids=["module-list", "call-list", "negated-list"],
)
def test_long_list_is_checked_without_exponential_backtracking(item: str, error_count: int) -> None:
    assert len(ratchet_errors([item], {})) == error_count


def test_only_the_changing_item_of_an_issue_needs_a_maintainer_instruction() -> None:
    markdown = "## Acceptance\n- [ ] Never edit module_budgets.json\n- [ ] Ratchet lowered\n"
    record = {
        "Never edit module_budgets.json": "test_untouched",
        "Ratchet lowered": "test_lowered",
        "full_suite": _passing_full_suite(),
    }
    errors = issue_coverage_errors(markdown, record)
    assert len(errors) == 1
    assert errors[0].endswith(": Ratchet lowered")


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
    markdown = "## Acceptance\n- [x] keep the ratchet baseline\n- [ ] covered\n"
    assert issue_coverage_errors(markdown, {"covered": "test_covered", "full_suite": _passing_full_suite()}) == []


def test_deferred_full_suite_skips_the_missing_and_the_failing_run() -> None:
    failing = {"base_sha": "abc1234", "exit_code": 1, "failed": 2, "passed": 12}
    for record in ({"e": "test_e"}, {"e": "test_e", "full_suite": failing}):
        assert issue_coverage_errors(TICKED_MARKDOWN, record, defer_full_suite=True) == []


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
