from __future__ import annotations

import re
import time

import pytest
from sandbox_executor.cli.commands._flow_terminal_evidence import (
    NAMED_FILE_NOT_IN_DIFF_REASON,
    PullRequestEvidence,
    _extract_path_tokens,
    _target_branch_file_paths,
    criterion_verdict,
)
from sandbox_executor.flow.pr_changed_files import PullRequestPatch

TARGET_BRANCH_URL_RE = re.compile(r"https?://[^\s)\]>\"'`]+")
TARGET_BRANCH_BACKTICK_TOKEN_RE = re.compile(r"`([^`\n]+)`")
TARGET_BRANCH_BACKTICK_PATH_RE = re.compile(
    r"(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+|[A-Za-z0-9_.-]+\.(?:py|md|json|toml|yaml|yml|sh))"
)
TARGET_BRANCH_FILE_PATH_RE = re.compile(r"(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.(?:py|md|json|toml|yaml|yml|sh)\b")
CHANGED_PATHS = ("src/other.py", "tests/test_other.py")
EVIDENCE = PullRequestEvidence(
    changed_paths=CHANGED_PATHS,
    patch=PullRequestPatch(
        "diff --git a/src/other.py b/src/other.py\n+++ b/src/other.py\n@@ -1 +1,2 @@\n+value = 1\n"
        "diff --git a/tests/test_other.py b/tests/test_other.py\n+++ b/tests/test_other.py\n@@ -1 +1,2 @@\n"
        "+def test_value():\n"
    ),
    ci_green=True,
)
LOWER_BOUND_CASES = [
    "src/missing.py:12",
    "src/missing.py-based",
    "src/other.py;src/missing.py",
    "[the guide](docs/missing.md)",
    "src/other.py->src/missing.py",
    "config=src/missing.json",
    "src/[id]/page.py",
    "src/*/missing.py",
    "(src/missing.py)",
    '"src/missing.py"',
    "src/missing.py.",
    "a.py-b.py",
    "`src/missing/`",
    "src/missing.py[1]",
    "**src/missing.py**",
    "x.py/a/b",
]


def target_branch_path_tokens(text: str) -> list[str]:
    cleaned = TARGET_BRANCH_URL_RE.sub(" ", text)
    tokens = [
        tok
        for raw in TARGET_BRANCH_BACKTICK_TOKEN_RE.findall(cleaned)
        if (tok := raw.strip().rstrip(".")) and TARGET_BRANCH_BACKTICK_PATH_RE.fullmatch(tok)
    ]
    unquoted = TARGET_BRANCH_BACKTICK_TOKEN_RE.sub(" ", cleaned)
    tokens.extend(raw.rstrip(".") for raw in TARGET_BRANCH_FILE_PATH_RE.findall(unquoted))
    return list(dict.fromkeys(tok for tok in tokens if tok))


def with_patch_of(changed_paths: tuple[str, ...]) -> PullRequestEvidence:
    return PullRequestEvidence(changed_paths=changed_paths, patch=EVIDENCE.patch, ci_green=True)


@pytest.mark.parametrize("case", LOWER_BOUND_CASES)
def test_the_gate_names_every_path_the_target_branch_patterns_find(case: str) -> None:
    named = _extract_path_tokens(f"Update {case}")

    assert set(target_branch_path_tokens(f"Update {case}")) <= set(named.paths)


@pytest.mark.parametrize("case", LOWER_BOUND_CASES)
def test_a_criterion_naming_a_path_missing_from_the_diff_is_unmet(case: str) -> None:
    met, reason = criterion_verdict(f"Update {case}", False, EVIDENCE)

    assert met is False
    assert reason.startswith(f"{NAMED_FILE_NOT_IN_DIFF_REASON}:")


@pytest.mark.parametrize("case", [*LOWER_BOUND_CASES, "x.py/" + "a/" * 5000, "a//b.py", "/.py x/..py é.py a.pyé"])
def test_the_linear_scanner_finds_what_the_target_branch_pattern_finds(case: str) -> None:
    expected = [raw.rstrip(".") for raw in TARGET_BRANCH_FILE_PATH_RE.findall(case)]

    assert [path.rstrip(".") for path in _target_branch_file_paths(case)] == expected


def test_a_long_line_of_path_characters_is_scanned_in_bounded_time() -> None:
    started = time.perf_counter()
    _target_branch_file_paths("a" * 50000 + "/b" * 25000)

    assert time.perf_counter() - started < 1.0


def test_a_bracketed_segment_is_part_of_the_path_name() -> None:
    criterion = "Update src/[id]/page.py"

    assert "src/[id]/page.py" in _extract_path_tokens(criterion).paths
    assert criterion_verdict(criterion, False, with_patch_of(("src/[id]/page.py",))) == (True, "changed_path_matched")
    assert criterion_verdict(criterion, False, with_patch_of(("src/id/page.py",)))[0] is False


@pytest.mark.parametrize(
    ("glob", "met"),
    [
        ("src/*.py", True),
        ("**/test_*.py", True),
        ("src/*/missing.py", False),
        ("*.json", False),
        ("config/?.yaml", False),
    ],
)
def test_a_glob_is_proven_only_when_a_changed_path_matches_it(glob: str, met: bool) -> None:
    met_actual, reason = criterion_verdict(f"Files matching {glob} stay sorted", False, EVIDENCE)

    assert met_actual is met
    assert met or reason.startswith(f"{NAMED_FILE_NOT_IN_DIFF_REASON}:")
    assert glob in _extract_path_tokens(f"Files matching {glob}").globs


def test_brackets_inside_a_glob_match_only_a_literal_segment() -> None:
    criterion = "Files matching src/[ab]*.py stay sorted"

    assert criterion_verdict(criterion, False, with_patch_of(("src/a.py",)))[0] is False
    assert criterion_verdict(criterion, False, with_patch_of(("src/[ab]x.py",))) == (True, "changed_path_matched")


def test_a_reused_path_exemption_never_applies_to_a_glob() -> None:
    criterion = "Gate reuses src/*_gate.py"

    assert criterion_verdict(criterion, False, EVIDENCE)[0] is False
