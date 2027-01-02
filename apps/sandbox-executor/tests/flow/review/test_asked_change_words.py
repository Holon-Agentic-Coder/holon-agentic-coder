from __future__ import annotations

import time
from pathlib import Path

import pytest
from sandbox_executor.flow.review.asked_change_words import _criterion_asks_to_change

from scripts import check_self_explaining

TARGET = "scripts/measure.sh"
OTHER = "greetings.toml"

IMPERATIVE_VERBS = (
    "add",
    "create",
    "change",
    "update",
    "modify",
    "extend",
    "edit",
    "rename",
    "replace",
    "remove",
    "delete",
)
PAST_VERBS = (
    "added",
    "created",
    "changed",
    "updated",
    "modified",
    "extended",
    "edited",
    "renamed",
    "replaced",
    "removed",
    "deleted",
)
PASSIVE_AUXILIARIES = ("is", "are", "was", "were", "must be", "should be", "has been")
ARTIFACT_NOUNS = ("file", "files", "module", "script", "test", "workflow", "pattern")
FORMATS = ("{name}", "`{name}`", "**{name}**", "*{name}*", "_{name}_", "**`{name}`**")


@pytest.mark.parametrize("verb", IMPERATIVE_VERBS)
@pytest.mark.parametrize("fmt", FORMATS)
def test_clause_initial_imperative_matches_at_start_and_in_later_clause(verb: str, fmt: str) -> None:
    rendered = fmt.format(name=TARGET)
    assert _criterion_asks_to_change(f"{verb.capitalize()} {rendered}", TARGET) is True
    assert _criterion_asks_to_change(f"Keep the greeting; {verb} {rendered}", TARGET) is True
    assert _criterion_asks_to_change(f"Keep the greeting, and {verb} {rendered}", TARGET) is True


@pytest.mark.parametrize("aux", PASSIVE_AUXILIARIES)
@pytest.mark.parametrize("past", PAST_VERBS)
@pytest.mark.parametrize("fmt", FORMATS)
def test_passive_voice_matches_every_auxiliary_and_past_form(aux: str, past: str, fmt: str) -> None:
    rendered = fmt.format(name=TARGET)
    assert _criterion_asks_to_change(f"{rendered} {aux} {past}", TARGET) is True
    assert _criterion_asks_to_change(f"**{rendered} {aux} {past}**", TARGET) is True


@pytest.mark.parametrize("noun", ARTIFACT_NOUNS)
@pytest.mark.parametrize("fmt", FORMATS)
def test_new_artifact_noun_matches_every_noun_and_format(noun: str, fmt: str) -> None:
    rendered = fmt.format(name=TARGET)
    assert _criterion_asks_to_change(f"A new {noun} {rendered} prints the greeting", TARGET) is True
    assert _criterion_asks_to_change(f"The **new {noun}** {rendered} handles it", TARGET) is True


def test_emphasised_glob_pattern_is_not_corrupted() -> None:
    assert _criterion_asks_to_change("Add **_test.py**", "*_test.py") is True
    assert _criterion_asks_to_change("Add `*_test.py`", "*_test.py") is True
    assert _criterion_asks_to_change("*_test.py is **now** added to src/*", "*_test.py") is True
    assert _criterion_asks_to_change("A new pattern `config/*.json` is added", "config/*.json") is True


def test_name_both_asked_and_mentioned_counts_as_asked() -> None:
    criterion = f"The gate reads `{TARGET}`. Update `{TARGET}` to support flags."
    assert _criterion_asks_to_change(criterion, TARGET) is True


def test_both_of_two_asked_names_are_seen() -> None:
    assert _criterion_asks_to_change(f"Add `{TARGET}` and `{OTHER}`", TARGET) is True
    assert _criterion_asks_to_change(f"Add `{TARGET}` and `{OTHER}`", OTHER) is True
    assert _criterion_asks_to_change(f"Add `{TARGET}`, `{OTHER}`", TARGET) is True
    assert _criterion_asks_to_change(f"Add `{TARGET}`, `{OTHER}`", OTHER) is True
    assert _criterion_asks_to_change(f"`{TARGET}` and `{OTHER}` are updated", TARGET) is True
    assert _criterion_asks_to_change(f"`{TARGET}` and `{OTHER}` are updated", OTHER) is True
    assert _criterion_asks_to_change(f"Add new files `{TARGET}` and `{OTHER}`", TARGET) is True
    assert _criterion_asks_to_change(f"Add new files `{TARGET}` and `{OTHER}`", OTHER) is True


def test_wording_does_not_bleed_across_sentence_boundary() -> None:
    criterion = f"Add `{TARGET}`. The gate reads `{OTHER}`."
    assert _criterion_asks_to_change(criterion, TARGET) is True
    assert _criterion_asks_to_change(criterion, OTHER) is False

    passive = f"`{TARGET}` is updated! `{OTHER}` stays unchanged."
    assert _criterion_asks_to_change(passive, TARGET) is True
    assert _criterion_asks_to_change(passive, OTHER) is False

    multiline = f"Add `{TARGET}`\nThe gate handles `{OTHER}`"
    assert _criterion_asks_to_change(multiline, TARGET) is True
    assert _criterion_asks_to_change(multiline, OTHER) is False


@pytest.mark.parametrize(
    "criterion",
    [
        f"When `{TARGET}` is changed, the gate runs",
        f"Whenever `{TARGET}` is updated, the greeting refreshes",
        f"If `{TARGET}` is modified, the check reruns",
        f"Unless `{TARGET}` is removed, the job stays active",
        f"Once `{TARGET}` is created, the runner starts",
        f"After `{TARGET}` is edited, tests pass",
        f"Before `{TARGET}` is replaced, backup runs",
        f"While `{TARGET}` is extended, locks hold",
        f"Until `{TARGET}` is deleted, old output stays",
        f"Each time `{TARGET}` is changed, the greeting updates",
        f"The gate reruns when a new file `{TARGET}` is added",
        f"The gate reruns each time `{TARGET}` is changed",
    ],
)
def test_condition_and_time_clauses_do_not_ask_for_a_change(criterion: str) -> None:
    assert _criterion_asks_to_change(criterion, TARGET) is False


def test_main_clause_after_condition_clause_still_matches() -> None:
    criterion = f"When `{TARGET}` is changed, update `{OTHER}`"
    assert _criterion_asks_to_change(criterion, TARGET) is False
    assert _criterion_asks_to_change(criterion, OTHER) is True


@pytest.mark.parametrize(
    "criterion",
    [
        f"`{TARGET}` is updated by a command",
        f"`{TARGET}` is created by the command",
        f"`{TARGET}` is updated by a run",
        f"`{TARGET}` is created by the run",
        f"`{TARGET}` is modified by running the tool",
        f"`{TARGET}` is created during a run",
        f"`{TARGET}` is updated at run time",
        f"`{TARGET}` is updated at runtime",
        f"A new file `{TARGET}` is created at run time",
        f"A new file `{TARGET}` is added by a run",
        f"The command creates a new file `{TARGET}`",
        f"A run adds a new file `{TARGET}`",
    ],
)
def test_runtime_or_command_driven_changes_do_not_ask_for_a_change(criterion: str) -> None:
    assert _criterion_asks_to_change(criterion, TARGET) is False


@pytest.mark.parametrize(
    "criterion",
    [
        f"`{TARGET}` is not changed",
        f"`{TARGET}` is never updated",
        f"`{TARGET}` must not be updated",
        f"`{TARGET}` should not be modified",
        f"`{TARGET}` has not been removed",
        f"No new file `{TARGET}` is added",
        f"Without a new file `{TARGET}`",
        f"Not a new file `{TARGET}`",
        f"Do not add `{TARGET}`",
        f"Don't update `{TARGET}`",
        f"Never remove `{TARGET}`",
        f"A new file `{TARGET}` is not added",
        f"Update `{OTHER}` without changing `{TARGET}`",
        f"Do not add a new file `{TARGET}`",
        f"Never create a new module `{TARGET}`",
        f"Update `{OTHER}` without creating a new file `{TARGET}`",
        f"Update `{OTHER}` without adding a new file `{TARGET}`",
        f"This isn't a new file `{TARGET}`",
        f"Don't add a new file `{TARGET}`",
        f"The gate will not add, update or delete `{TARGET}`",
        f"Do not add, update, or delete `{TARGET}`",
        f"Do not add and update `{TARGET}`",
    ],
)
def test_negations_do_not_ask_for_a_change(criterion: str) -> None:
    assert _criterion_asks_to_change(criterion, TARGET) is False


@pytest.mark.parametrize(
    "criterion",
    [
        f"The gate reads `{TARGET}`, and the summary is updated",
        f"The gate reads `{TARGET}`, and `{OTHER}` is updated",
        f"The gate reads `{TARGET}` and `{OTHER}` is updated",
        f"The gate reads `{TARGET}`, `{OTHER}` is updated",
        f"`{TARGET}` reads `{OTHER}` and the summary are updated",
        f"The tests read and update `{TARGET}`",
        f"Update `{OTHER}` to read `{TARGET}`",
        f"Update `{OTHER}` to match the format that `{TARGET}` reads",
        f"Update `{OTHER}` so each turn adds a row to `{TARGET}`",
        f"Update `{OTHER}` which reads `{TARGET}`",
    ],
)
def test_coordinate_subordinate_and_compound_clauses_do_not_bleed(criterion: str) -> None:
    assert _criterion_asks_to_change(criterion, TARGET) is False


def test_mixed_imperative_matches_asked_target_but_not_mentioned_target() -> None:
    criterion = f"Update `{OTHER}` to read `{TARGET}`"
    assert _criterion_asks_to_change(criterion, OTHER) is True
    assert _criterion_asks_to_change(criterion, TARGET) is False

    purpose = f"Update `{OTHER}` so each turn adds a row to `{TARGET}`"
    assert _criterion_asks_to_change(purpose, OTHER) is True
    assert _criterion_asks_to_change(purpose, TARGET) is False


@pytest.mark.parametrize(
    "criterion",
    [
        f"Each turn of the greeting adds a row to `{TARGET}`",
        f"The greeting has the format that `{TARGET}` reads",
        f"A push to main starts `{TARGET}` and prints the greeting",
        f"The gate handles `{TARGET}` as before",
        f"Every `{TARGET}` file is sorted",
        f"`{TARGET}` is only run",
        f"The greeting is printed after `{TARGET}` ran",
        f"Update `src/{TARGET}`",
    ],
)
def test_other_subjects_and_wordings_do_not_match(criterion: str) -> None:
    assert _criterion_asks_to_change(criterion, TARGET) is False


def test_empty_name_returns_false() -> None:
    assert _criterion_asks_to_change("Add scripts/measure.sh", "") is False


@pytest.mark.parametrize(
    ("criterion", "name"),
    [
        ("`scripts/release.sh` is updated.", "scripts/release.sh"),
        ("`jobs/nightly.py` is added.", "jobs/nightly.py"),
        ("`jobs/*.py` is added.", "jobs/*.py"),
        ("`.holon/settings.json` is created.", ".holon/settings.json"),
        ("`scripts/release.sh` must be changed.", "scripts/release.sh"),
        ("`a.py` is **added**.", "a.py"),
        ("`a.py` is _added_.", "a.py"),
        ("`a.py` is updated!", "a.py"),
        ("`a.py` is updated?", "a.py"),
    ],
)
def test_passive_voice_matches_with_trailing_punctuation_and_emphasis(criterion: str, name: str) -> None:
    assert _criterion_asks_to_change(criterion, name) is True


def test_negation_does_not_swallow_following_comma_imperative_or_semicolon_then() -> None:
    assert _criterion_asks_to_change("Do not change `a.py`, update `b.py`", "a.py") is False
    assert _criterion_asks_to_change("Do not change `a.py`, update `b.py`", "b.py") is True
    assert _criterion_asks_to_change("`a.py` is not modified, update `b.py`", "a.py") is False
    assert _criterion_asks_to_change("`a.py` is not modified, update `b.py`", "b.py") is True
    assert _criterion_asks_to_change("`a.py` is read first; then update `a.py`", "a.py") is True


@pytest.mark.parametrize(
    ("criterion", "asked", "mentioned"),
    [
        (
            "Add `a.py`, and each turn adds a row to `.holon/observability/turns.jsonl`",
            "a.py",
            ".holon/observability/turns.jsonl",
        ),
        ("Update `a.py`, and the gate reads `turns.jsonl`", "a.py", "turns.jsonl"),
        (
            "Update `src/app.py`, and `.holon/observability/turns.jsonl` logs each turn.",
            "src/app.py",
            ".holon/observability/turns.jsonl",
        ),
        ("Add `a.py` and read `b.py`", "a.py", "b.py"),
        ("Update `a.py` and start `b.py`", "a.py", "b.py"),
    ],
)
def test_imperative_does_not_leak_across_and_into_non_imperative_clauses(
    criterion: str, asked: str, mentioned: str
) -> None:
    assert _criterion_asks_to_change(criterion, asked) is True
    assert _criterion_asks_to_change(criterion, mentioned) is False


@pytest.mark.parametrize(
    ("criterion", "asked", "excluded"),
    [
        ("A new file `a.py` is created (not `b.py`)", "a.py", "b.py"),
        ("Add a new file `a.py` (like `b.py`)", "a.py", "b.py"),
        ("A new file `a.py` (not `b.py`)", "a.py", "b.py"),
    ],
)
def test_negated_and_comparison_parentheticals_after_new_artifact_are_excluded(
    criterion: str, asked: str, excluded: str
) -> None:
    assert _criterion_asks_to_change(criterion, asked) is True
    assert _criterion_asks_to_change(criterion, excluded) is False


@pytest.mark.parametrize(
    ("criterion", "asked", "mentioned"),
    [
        ("A new file `a.py` reads `b.py`", "a.py", "b.py"),
        ("A new script `a.py` starts `b.py`", "a.py", "b.py"),
        ("A new module `a.py` adds a row to `b.py`", "a.py", "b.py"),
        ("A new file `a.py` is created and `b.py` is read", "a.py", "b.py"),
        ("A new file `a.py` that reads `b.py`", "a.py", "b.py"),
        ("Update `a.py`, then `b.py` is read", "a.py", "b.py"),
        ("Update `a.py`, but `b.py` stays unchanged", "a.py", "b.py"),
        ("Update `a.py`, yet `b.py` remains untouched", "a.py", "b.py"),
    ],
)
def test_new_artifact_and_imperative_do_not_bleed_into_other_subject_or_clause(
    criterion: str, asked: str, mentioned: str
) -> None:
    assert _criterion_asks_to_change(criterion, asked) is True
    assert _criterion_asks_to_change(criterion, mentioned) is False


@pytest.mark.parametrize(
    ("criterion", "first", "second"),
    [
        ("`a.py` is added; `b.py` is updated.", "a.py", "b.py"),
        ("`a.py` is added and `b.py` is updated.", "a.py", "b.py"),
        ("`a.py` is added, and `b.py` is updated.", "a.py", "b.py"),
        ("Add `a.py` and update `b.py`.", "a.py", "b.py"),
        ("**Update** `a.py`; _remove_ `b.py`.", "a.py", "b.py"),
        ("A new file `a.py` and a new script `b.py` are created.", "a.py", "b.py"),
    ],
)
def test_two_asked_names_across_clauses_and_punctuation_are_both_seen(criterion: str, first: str, second: str) -> None:
    assert _criterion_asks_to_change(criterion, first) is True
    assert _criterion_asks_to_change(criterion, second) is True


@pytest.mark.parametrize(
    ("criterion", "name"),
    [
        ("Add _scripts/measure.sh_.", "scripts/measure.sh"),
        ("A new file _scripts/measure.sh_.", "scripts/measure.sh"),
        ("Update _a.py_. The gate reads _b.py_.", "a.py"),
        ("_scripts/measure.sh_ is _updated_.", "scripts/measure.sh"),
    ],
)
def test_underscore_emphasis_before_sentence_punctuation_matches(criterion: str, name: str) -> None:
    assert _criterion_asks_to_change(criterion, name) is True
    assert _criterion_asks_to_change("Update _a.py_. The gate reads _b.py_.", "b.py") is False


@pytest.mark.parametrize(
    ("criterion", "name"),
    [
        ("Ensure no new file `a.py` is created.", "a.py"),
        ("Verify that no `a.py` is deleted.", "a.py"),
        ("The gate ensures neither `a.py` nor `b.py` is changed.", "a.py"),
        ("The gate ensures neither `a.py` nor `b.py` is changed.", "b.py"),
        ("`a.py` is not changed, but `b.py` is updated.", "a.py"),
    ],
)
def test_embedded_clause_negation_does_not_ask_for_a_change(criterion: str, name: str) -> None:
    assert _criterion_asks_to_change(criterion, name) is False
    assert _criterion_asks_to_change("`a.py` is not changed, but `b.py` is updated.", "b.py") is True


@pytest.mark.parametrize(
    ("criterion", "first", "second"),
    [
        ("Add `a.py`, and `b.py`", "a.py", "b.py"),
        ("Add `a.py`, and `b.py`.", "a.py", "b.py"),
        ("Add a.py, and b.py", "a.py", "b.py"),
        ("Update `a.py`, and `b.py`.", "a.py", "b.py"),
    ],
)
def test_two_item_comma_and_target_lists_match_both_names(criterion: str, first: str, second: str) -> None:
    assert _criterion_asks_to_change(criterion, first) is True
    assert _criterion_asks_to_change(criterion, second) is True


def test_passive_negation_resets_at_and_before_following_clause() -> None:
    criterion = "`a.py` is not changed and `b.py` is updated."
    assert _criterion_asks_to_change(criterion, "a.py") is False
    assert _criterion_asks_to_change(criterion, "b.py") is True


@pytest.mark.parametrize(
    ("criterion", "asked", "mentioned"),
    [
        ("Add `a.py` and `b.py` is not changed.", "a.py", "b.py"),
        ("Add `a.py`, `b.py` is not changed.", "a.py", "b.py"),
        ("Add `a.py` and `b.py` is unchanged.", "a.py", "b.py"),
        ("Add `a.py` and `b.py` stays untouched.", "a.py", "b.py"),
        ("Add `a.py` and `b.py` is read.", "a.py", "b.py"),
        (
            "Update `src/app.py` and `.holon/observability/turns.jsonl` logs each turn.",
            "src/app.py",
            ".holon/observability/turns.jsonl",
        ),
        ("Add `a.py` and `b.py` logs each turn.", "a.py", "b.py"),
        ("A new file `a.py` and `b.py` is unchanged.", "a.py", "b.py"),
        ("A new file `a.py` and `b.py` logs each turn.", "a.py", "b.py"),
        ("Update `a.py` and `b.py` is still met.", "a.py", "b.py"),
        ("Update `a.py` and the runner invokes `b.py`", "a.py", "b.py"),
    ],
)
def test_imperative_and_new_artifact_stop_before_separate_clause_after_and_or_comma(
    criterion: str, asked: str, mentioned: str
) -> None:
    assert _criterion_asks_to_change(criterion, asked) is True
    assert _criterion_asks_to_change(criterion, mentioned) is False


def test_linear_time_on_long_non_matching_and_near_matching_lines() -> None:
    no_match = "word " * 20_000
    near_match = ("when scripts/measure.sh is not changed; " * 2_600) + "a" * 1_200
    whitespace_run = f"Update {OTHER} " + (" " * 100_000) + f"and {TARGET}"
    unsplit_conjunctions = "The gate reads " + ("and update " * 9_100) + TARGET
    repeated_new_artifact = ("new file word " * 7_200) + ("word " * 10) + TARGET
    unclosed_parens = ("(not " * 20_000) + TARGET
    repeated_comma_and = ", " + (", and " * 17_000) + TARGET
    empty_condition_commas = "when " + ("," * 100_000) + TARGET
    assert len(no_match) >= 100_000
    assert len(near_match) >= 100_000
    assert len(whitespace_run) >= 100_000
    assert len(unsplit_conjunctions) >= 100_000
    assert len(repeated_new_artifact) >= 100_000
    assert len(unclosed_parens) >= 100_000
    assert len(repeated_comma_and) >= 100_000
    assert len(empty_condition_commas) >= 100_000

    started = time.monotonic()
    assert _criterion_asks_to_change(no_match, TARGET) is False
    assert _criterion_asks_to_change(near_match, TARGET) is False
    assert _criterion_asks_to_change(whitespace_run, TARGET) is True
    assert _criterion_asks_to_change(unsplit_conjunctions, TARGET) is False
    assert _criterion_asks_to_change(repeated_new_artifact, TARGET) is False
    assert _criterion_asks_to_change(unclosed_parens, TARGET) is False
    assert _criterion_asks_to_change(repeated_comma_and, TARGET) is False
    assert _criterion_asks_to_change(empty_condition_commas, TARGET) is False
    elapsed = time.monotonic() - started
    assert elapsed < 2.0


def test_changed_files_have_no_docstrings_or_non_why_comments() -> None:
    repo_root = Path(__file__).resolve().parents[5]
    touched_files = [
        "apps/sandbox-executor/src/sandbox_executor/flow/review/_asked_change_clauses.py",
        "apps/sandbox-executor/src/sandbox_executor/flow/review/asked_change_words.py",
        "apps/sandbox-executor/src/sandbox_executor/flow/review/named_path_rule.py",
        "apps/sandbox-executor/src/sandbox_executor/flow/review/acceptance_gate_rules.py",
        "apps/sandbox-executor/tests/flow/review/test_asked_change_words.py",
        "apps/sandbox-executor/tests/flow/review/test_named_path_rule.py",
        "apps/sandbox-executor/tests/cli/test_flow_named_path_cli.py",
    ]
    for rel_path in touched_files:
        assert (repo_root / rel_path).is_file(), f"missing {rel_path}"
    assert check_self_explaining.whole_tree_findings(repo_root, touched_files) == []
