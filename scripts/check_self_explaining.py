#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

try:
    from scripts.self_explaining_comments import Finding, find_comments_and_docstrings
    from scripts.self_explaining_diff import (
        ChangedFile,
        RemovedFile,
        changed_files_against_merge_base,
        changed_files_between,
        merge_base,
        removed_files_against_merge_base,
        staged_changed_files,
        staged_removed_files,
    )
except ImportError:
    from self_explaining_comments import Finding, find_comments_and_docstrings
    from self_explaining_diff import (
        ChangedFile,
        RemovedFile,
        changed_files_against_merge_base,
        changed_files_between,
        merge_base,
        removed_files_against_merge_base,
        staged_changed_files,
        staged_removed_files,
    )

REPOSITORY_ROOT = Path(__file__).resolve().parent.parent
WHOLE_TREE_EXCLUDED_PREFIXES = ("docs/", "plans/", "executions/", "holon-knowledge/")
MISSING_MERGE_BASE_ERROR = (
    "self-explaining check failed: no merge base with origin/main, and none could be fetched from origin; "
    "make sure an origin remote exists, fetch origin main with full history and rerun"
)
MISSING_MERGE_BASE_EXIT = 2
VIOLATION_RULE = "code is self-explaining; only '# why:' reasons and machine directives are allowed"
STEP_SUMMARY_VARIABLE = "GITHUB_STEP_SUMMARY"
STEP_SUMMARY_ROWS = (
    ("files_checked", "Changed files checked"),
    ("added_docstrings", "Added docstrings"),
    ("added_comments", "Added comments (not '# why:')"),
    ("removed_docstrings", "Removed docstrings"),
    ("removed_comments", "Removed comments (not '# why:')"),
)
WHOLE_TREE_SUMMARY_ROWS = (
    ("files_checked", "Tracked files scanned"),
    ("found_docstrings", "Docstrings found"),
    ("found_comments", "Comments found"),
)


@dataclass(frozen=True)
class SelfExplainingCounts:
    files_checked: int
    added_docstrings: int
    added_comments: int
    removed_docstrings: int
    removed_comments: int

    def to_dict(self) -> dict[str, int]:
        return asdict(self)


def spans_any_line(finding: Finding, line_numbers: frozenset[int]) -> bool:
    return any(line in line_numbers for line in range(finding.first_line, finding.last_line + 1))


def is_docstring(finding: Finding) -> bool:
    return finding.kind.endswith("docstring")


def added_findings(changed_file: ChangedFile) -> list[Finding]:
    return [
        finding
        for finding in find_comments_and_docstrings(changed_file.path, changed_file.text)
        if spans_any_line(finding, changed_file.added_lines)
    ]


def removed_findings(removed_file: RemovedFile) -> list[Finding]:
    return [
        finding
        for finding in find_comments_and_docstrings(removed_file.path, removed_file.text)
        if spans_any_line(finding, removed_file.removed_lines)
    ]


def violations_in(changed_file: ChangedFile) -> list[str]:
    return [
        f"{changed_file.path}:{finding.first_line}: added {finding.kind} ({VIOLATION_RULE})"
        for finding in added_findings(changed_file)
    ]


def count_findings(changed_files: list[ChangedFile], removed: list[RemovedFile]) -> SelfExplainingCounts:
    added = [finding for changed_file in changed_files for finding in added_findings(changed_file)]
    gone = [finding for removed_file in removed for finding in removed_findings(removed_file)]
    added_docstrings = sum(1 for finding in added if is_docstring(finding))
    removed_docstrings = sum(1 for finding in gone if is_docstring(finding))
    return SelfExplainingCounts(
        files_checked=len(changed_files),
        added_docstrings=added_docstrings,
        added_comments=len(added) - added_docstrings,
        removed_docstrings=removed_docstrings,
        removed_comments=len(gone) - removed_docstrings,
    )


def step_summary_markdown(values: dict[str, int], rows_spec: tuple[tuple[str, str], ...], passed: bool) -> str:
    rows = [f"| {label} | {values[key]} |" for key, label in rows_spec]
    status = "passed" if passed else "failed"
    return "\n".join(
        ["### Self-explaining code", "", f"Status: {status}", "", "| Count | Value |", "| --- | --- |", *rows, ""]
    )


def append_step_summary(markdown: str) -> None:
    summary_path = os.environ.get(STEP_SUMMARY_VARIABLE)
    if not summary_path:
        return
    try:
        with open(summary_path, "a", encoding="utf-8") as summary:
            summary.write(markdown)
    except OSError as error:
        print(f"self-explaining check: could not append the step summary: {error}", file=sys.stderr)


def violations_by_file(changed_files: list[ChangedFile]) -> dict[str, list[str]]:
    violations_by_path = {}
    for changed_file in changed_files:
        violations = violations_in(changed_file)
        if violations:
            violations_by_path[changed_file.path] = violations
    return violations_by_path


def report_violations(violations_by_path: dict[str, list[str]]) -> None:
    for violations in violations_by_path.values():
        for violation in violations:
            print(violation, file=sys.stderr)
    for path, violations in violations_by_path.items():
        print(f"{path}: {len(violations)} added docstring(s)/comment(s)", file=sys.stderr)
    total = sum(len(violations) for violations in violations_by_path.values())
    print(f"{total} added docstring(s) or comment(s) found.", file=sys.stderr)


def parse_arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Fail when a change adds a docstring or an explanatory comment.")
    parser.add_argument("--staged", action="store_true", help="Compare the index with HEAD.")
    parser.add_argument("--root", type=Path, default=REPOSITORY_ROOT, help="Repository root.")
    parser.add_argument("--head", help="Compare the merge base of REF with origin/main against REF, commit to commit.")
    parser.add_argument("--counts-json", action="store_true", help="Print the counts as JSON and exit 0.")
    parser.add_argument("--all", action="store_true", help="Scan every tracked code file in the tree.")
    arguments = parser.parse_args(argv)
    if arguments.staged and arguments.head:
        parser.error("--staged compares the index with HEAD and cannot be combined with --head")
    if arguments.all and (arguments.staged or arguments.head or arguments.counts_json):
        parser.error("--all scans the whole tree and cannot be combined with --staged, --head, or --counts-json")
    return arguments


def tracked_plain_files(root: Path) -> list[str]:
    listing = subprocess.run(["git", "ls-files", "-z"], cwd=root, check=True, capture_output=True)
    names = listing.stdout.decode("utf-8").split("\0")
    return [
        name for name in names if name and not name.startswith(WHOLE_TREE_EXCLUDED_PREFIXES) and (root / name).is_file()
    ]


def whole_tree_findings(root: Path, tracked: list[str]) -> list[tuple[str, Finding]]:
    findings = []
    for name in tracked:
        try:
            text = (root / name).read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        findings.extend((name, finding) for finding in find_comments_and_docstrings(name, text))
    return findings


def whole_tree_violations(findings: list[tuple[str, Finding]]) -> list[str]:
    return [f"{name}:{finding.first_line}: {finding.kind} ({VIOLATION_RULE})" for name, finding in findings]


def whole_tree_counts(tracked: list[str], findings: list[tuple[str, Finding]]) -> dict[str, int]:
    docstrings = sum(1 for _, finding in findings if is_docstring(finding))
    return {
        "files_checked": len(tracked),
        "found_docstrings": docstrings,
        "found_comments": len(findings) - docstrings,
    }


def run_whole_tree_check(root: Path) -> int:
    tracked = tracked_plain_files(root)
    findings = whole_tree_findings(root, tracked)
    violations = whole_tree_violations(findings)
    append_step_summary(
        step_summary_markdown(whole_tree_counts(tracked, findings), WHOLE_TREE_SUMMARY_ROWS, passed=not violations)
    )
    for violation in violations:
        print(violation, file=sys.stderr)
    if violations:
        print(f"{len(violations)} docstring(s) or comment(s) found.", file=sys.stderr)
        return 1
    print(f"Self-explaining whole-tree check passed ({len(tracked)} tracked file(s)).")
    return 0


def files_to_count(arguments: argparse.Namespace) -> tuple[list[ChangedFile], list[RemovedFile]] | None:
    root = arguments.root
    if arguments.staged:
        return staged_changed_files(root), staged_removed_files(root)
    if arguments.head:
        base = merge_base(root, head=arguments.head)
        if base is None:
            return None
        removed = removed_files_against_merge_base(root, base, head=arguments.head)
        return changed_files_between(root, base, arguments.head), removed
    base = merge_base(root)
    if base is None:
        return None
    return changed_files_against_merge_base(root, base), removed_files_against_merge_base(root, base)


def main(argv: list[str] | None = None) -> int:
    arguments = parse_arguments(argv)
    if arguments.all:
        return run_whole_tree_check(arguments.root)
    files = files_to_count(arguments)
    if files is None:
        print(MISSING_MERGE_BASE_ERROR, file=sys.stderr)
        return MISSING_MERGE_BASE_EXIT
    changed_files, removed = files
    counts = count_findings(changed_files, removed)
    if arguments.counts_json:
        print(json.dumps(counts.to_dict()))
        return 0
    violations_by_path = violations_by_file(changed_files)
    append_step_summary(step_summary_markdown(counts.to_dict(), STEP_SUMMARY_ROWS, passed=not violations_by_path))
    if violations_by_path:
        report_violations(violations_by_path)
        return 1
    print(f"Self-explaining check passed ({len(changed_files)} changed file(s)).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
