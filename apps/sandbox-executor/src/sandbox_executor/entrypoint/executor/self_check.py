from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Any

import sandbox_executor.entrypoint.executor.self_check_base_tests as base_tests
from sandbox_executor.entrypoint.conflict_resolver import run_agent_turn
from sandbox_executor.entrypoint.executor.commands import _entrypoint_git_runner
from sandbox_executor.entrypoint.executor.self_check_base_tests import (
    CODE_FILE_SUFFIX,
    NODE_SEPARATOR,
    TEST_FUNCTION_DEFINITION,
    changed_base_verdicts,
    readable_text,
)
from sandbox_executor.entrypoint.executor.self_check_constructs import (
    CONSTRUCT_FILE_SUFFIXES,
    FORBIDDEN_CONSTRUCT_CHECK,
    AddedLine,
    SelectedConstructs,
    SelfCheckHit,
    comment_hits,
    docstring_hits,
    is_shell_script,
    phrase_selected_constructs,
    report_only_constructs,
)
from sandbox_executor.entrypoint.executor.self_check_python_constructs import construct_hits
from sandbox_executor.entrypoint.executor.self_check_test_runs import TimedBaseTestSession
from sandbox_executor.entrypoint.executor_impacted_tests import _is_test_module
from sandbox_executor.entrypoint.test_run_entries import printed_test_runs
from sandbox_executor.git import GitRunner, changed_paths
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.turn_identity import EXECUTOR_SELF_CHECK_REPAIR, turn_identity

HITS_FOUND_FIELD = "self_check_hits_found"
HITS_REMAINING_FIELD = "self_check_hits_remaining"
SECONDS_FIELD = "self_check_seconds"
ERRORS_FIELD = "self_check_errors"
PRINTED_HIT_LIMIT = 20
INTENT_TEXT_FIELDS = ("goal", "description", "acceptance_criteria", "constraints")
CONSTRAINTS_FIELD = "constraints"
CHANGE_SET_STEP = "change set"
NAMED_TEST_CHECK = "named test"
CHANGED_VERDICT_CHECK = "changed verdict"
UNRUN_TEST_FILE_CHECK = "unrun test file"
SELF_CHECK_ERRORS = (OSError, RuntimeError, ValueError, subprocess.SubprocessError)

REPAIR_PROMPT = (
    "Stage 3 ran its deterministic self-check on your changes against the plan tip, before the tests are measured, "
    "and it reported these hits:\n{hits}\n\nFix each hit once. For a forbidden construct, replace the construct on "
    "the reported line with one the intent constraints allow. For a named test, add the test the intent names; "
    "leave the name alone when the intent does not mean it as a test. For a changed verdict, a test case of the plan "
    "tip no longer passes against your change: restore the behaviour, but keep a verdict change the intent asks for. "
    "A case that now skips, or fails with the plan tip test helpers, is a changed verdict too: restore the plan tip "
    "skip condition or helper strength. "
    "For an unrun test file, the self-check could not run it: run that test file yourself against your change and "
    "fix what fails. Do not commit, push, switch branches or edit the ledger."
)

_ADDED_LINES_DIFF = [
    *("-c", "core.quotePath=false", "diff", "--no-color", "--no-ext-diff", "--no-renames"),
    *("--unified=0", "--inter-hunk-context=0", "--src-prefix=a/", "--dst-prefix=b/"),
]
_UNTRACKED_LISTING = ["ls-files", "--others", "--exclude-standard", "-z"]
_FILE_LISTING = ["ls-files", "--cached", "--others", "--exclude-standard", "-z"]
_HEAD_BRANCH = ["rev-parse", "--abbrev-ref", "HEAD"]
_HEAD_COMMIT = ["rev-parse", "HEAD"]
_WORKTREE_DIFF = ["diff", "--no-color", "--no-ext-diff", "HEAD"]
_HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_INTENT_WORD = re.compile(r"[^\s`'\"(),;]+")
_PATH_WORD = re.compile(r"[\w./-]+")
_TEST_IDENTIFIER = re.compile(r"test_\w+")
_PARAMETER_SUFFIX = re.compile(r"\[.*\]$")
_SENTENCE_PUNCTUATION = ".:!?"


@dataclass(frozen=True)
class SelfCheckFindings:
    hits: tuple[SelfCheckHit, ...] = ()
    step_errors: int = 0
    reported: tuple[SelfCheckHit, ...] = ()


def intent_texts(intent_data: Any) -> dict[str, list[str]]:
    texts: dict[str, list[str]] = {}
    for field_name in INTENT_TEXT_FIELDS:
        value = intent_data.get(field_name) if isinstance(intent_data, dict) else None
        entries = [value] if isinstance(value, str) else value if isinstance(value, list) else []
        texts[field_name] = [entry for entry in entries if isinstance(entry, str)]
    return texts


def added_lines_of_diff(diff_text: str) -> Iterator[AddedLine]:
    path, number, in_header = "", 0, False
    for line in diff_text.split("\n"):
        hunk = _HUNK_HEADER.match(line)
        if hunk:
            number, in_header = int(hunk.group(1)), False
            continue
        if line.startswith("diff --git "):
            in_header = True
        if in_header and line.startswith("+++ "):
            path = line[4:].rstrip("\t").removeprefix("b/")
        if not in_header and line.startswith("+"):
            yield path, number, line[1:]
            number += 1


def _untracked_file_lines(repo_dir: str, git: GitRunner, code_files: list[str]) -> Iterator[AddedLine]:
    untracked = set(git([*_UNTRACKED_LISTING, "--", *code_files]).split("\0"))
    for path in code_files:
        if path in untracked:
            lines = readable_text(repo_dir, path).split("\n")
            yield from ((path, number, text) for number, text in enumerate(lines, start=1))


def tests_named_in(texts: Iterable[str]) -> tuple[set[str], set[str]]:
    paths: set[str] = set()
    identifiers: set[str] = set()
    for text in texts:
        for word in _INTENT_WORD.findall(text):
            file_part, *node_parts = word.rstrip(_SENTENCE_PUNCTUATION).split(NODE_SEPARATOR)
            if _PATH_WORD.fullmatch(file_part) and _is_test_module(file_part):
                paths.add(file_part.removeprefix("./").lstrip("/"))
            node_names = (_PARAMETER_SUFFIX.sub("", part) for part in (file_part, *node_parts))
            identifiers.update(name for name in node_names if _TEST_IDENTIFIER.fullmatch(name))
    return paths, identifiers


def unmatched_named_paths(paths: set[str], test_files: list[str]) -> set[str]:
    return {path for path in paths if not any(f"/{test_file}".endswith(f"/{path}") for test_file in test_files)}


def bare_test_identifiers(texts: Iterable[str]) -> set[str]:
    words = (word.rstrip(_SENTENCE_PUNCTUATION) for text in texts for word in _INTENT_WORD.findall(text))
    names = (_PARAMETER_SUFFIX.sub("", word) for word in words)
    return {name for name in names if _TEST_IDENTIFIER.fullmatch(name)}


def words_used_in_code(repo_dir: str, code_files: Iterable[str], names: set[str]) -> set[str]:
    if not names:
        return set()
    whole_word = re.compile(r"\b(" + "|".join(re.escape(name) for name in sorted(names)) + r")\b")
    used: set[str] = set()
    for code_file in code_files:
        used.update(whole_word.findall(readable_text(repo_dir, code_file)))
        if used == names:
            break
    return used


def _undefined_test_functions(repo_dir: str, test_files: list[str], identifiers: set[str]) -> set[str]:
    undefined = set(identifiers)
    for test_file in test_files:
        if not undefined:
            break
        undefined.difference_update(TEST_FUNCTION_DEFINITION.findall(readable_text(repo_dir, test_file)))
    return undefined


class _Inspection:
    def __init__(self, run: Any, base_test_runs: list[dict[str, Any]] | None = None) -> None:
        self.repo_dir: str = run.repo_dir
        self.plan_tip: str = run.plan_tip
        self.git: GitRunner = _entrypoint_git_runner(run.repo_dir)
        self.texts = intent_texts(run.intent_data)
        self.change_set: list[str] = []
        self.base_test_runs: list[dict[str, Any]] = base_test_runs if base_test_runs is not None else []

    def read_change_set(self) -> SelfCheckFindings:
        self.change_set = changed_paths(self.repo_dir, self.plan_tip, git_runner=self.git)
        return SelfCheckFindings()

    def _hits_for_selection(
        self, selection: SelectedConstructs, added_lines: tuple[AddedLine, ...]
    ) -> list[SelfCheckHit]:
        if not (selection.tokens or selection.docstrings or selection.comments):
            return []
        hits = construct_hits(self.repo_dir, selection.tokens, added_lines)
        if selection.docstrings:
            hits.extend(docstring_hits(self.repo_dir, added_lines))
        if selection.comments:
            hits.extend(comment_hits(self.repo_dir, added_lines))
        return hits

    def check_forbidden_constructs(self) -> SelfCheckFindings:
        fixable_selection = phrase_selected_constructs(self.texts[CONSTRAINTS_FIELD])
        report_selection = report_only_constructs(self.texts[CONSTRAINTS_FIELD])
        code_files = [
            path
            for path in self.change_set
            if path.endswith(CONSTRUCT_FILE_SUFFIXES) or is_shell_script(self.repo_dir, path)
        ]
        has_selection = any(
            (selection.tokens or selection.docstrings or selection.comments)
            for selection in (fixable_selection, report_selection)
        )
        if not has_selection or not code_files:
            return SelfCheckFindings()
        diff_text = self.git([*_ADDED_LINES_DIFF, self.plan_tip, "--", *code_files])
        added_lines = (*added_lines_of_diff(diff_text), *_untracked_file_lines(self.repo_dir, self.git, code_files))
        fixable = self._hits_for_selection(fixable_selection, added_lines)
        report_only = [hit for hit in self._hits_for_selection(report_selection, added_lines) if hit not in fixable]
        return SelfCheckFindings(tuple(fixable), reported=tuple(report_only))

    def check_named_tests(self) -> SelfCheckFindings:
        intent_text = [text for field_texts in self.texts.values() for text in field_texts]
        paths, identifiers = tests_named_in(intent_text)
        if not paths and not identifiers:
            return SelfCheckFindings()
        code_files = [
            path
            for path in self.git(list(_FILE_LISTING)).split("\0")
            if path.endswith(CODE_FILE_SUFFIX) and os.path.isfile(os.path.join(self.repo_dir, path))
        ]
        test_files = [path for path in code_files if _is_test_module(path)]
        stems = {os.path.basename(test_file).removesuffix(CODE_FILE_SUFFIX) for test_file in test_files}
        undefined = _undefined_test_functions(self.repo_dir, test_files, identifiers - stems)
        source_files = (path for path in code_files if not _is_test_module(path))
        undefined -= words_used_in_code(self.repo_dir, source_files, undefined & bare_test_identifiers(intent_text))
        unmatched = unmatched_named_paths(paths, test_files) | undefined
        detail = "the intent names this test and no added or existing test matches it"
        return SelfCheckFindings(tuple(SelfCheckHit(NAMED_TEST_CHECK, name, detail) for name in unmatched))

    def check_changed_verdicts(self) -> SelfCheckFindings:
        # why: the default session is read from its module at call time so a test that replaces it is still timed.
        session = TimedBaseTestSession(base_tests.run_in_process_group, time.monotonic, self.base_test_runs)
        report = changed_base_verdicts(self.repo_dir, self.plan_tip, self.change_set, self.git, session)
        detail = "this test case of the plan tip no longer passes against the change"
        changed = (
            *(SelfCheckHit(CHANGED_VERDICT_CHECK, case, detail) for case in report.changed_test_cases),
            *(SelfCheckHit(CHANGED_VERDICT_CHECK, case, reason) for case, reason in report.changed_with_detail),
        )
        unrun = (SelfCheckHit(UNRUN_TEST_FILE_CHECK, path, reason) for path, reason in report.unrun_test_files)
        uncomparable = (
            SelfCheckHit(UNRUN_TEST_FILE_CHECK, case, reason) for case, reason in report.uncomparable_test_cases
        )
        return SelfCheckFindings(changed, reported=(*unrun, *uncomparable))

    def checks(self) -> tuple[tuple[str, Callable[[], SelfCheckFindings]], ...]:
        return (
            (CHANGE_SET_STEP, self.read_change_set),
            (FORBIDDEN_CONSTRUCT_CHECK, self.check_forbidden_constructs),
            (NAMED_TEST_CHECK, self.check_named_tests),
            (CHANGED_VERDICT_CHECK, self.check_changed_verdicts),
        )


def _warn(subject: str, error: BaseException) -> None:
    cause = redact_agent_secrets(f"{type(error).__name__}: {error}")
    print(f"Warning: the self-check {subject} could not run ({cause}); continuing.", file=sys.stderr)


def collect_findings(run: Any, base_test_runs: list[dict[str, Any]] | None = None) -> SelfCheckFindings:
    hits: set[SelfCheckHit] = set()
    reported: set[SelfCheckHit] = set()
    step_errors = 0
    for check_name, check in _Inspection(run, base_test_runs).checks():
        try:
            findings = check()
        except SELF_CHECK_ERRORS as error:
            _warn(f"step '{check_name}'", error)
            step_errors += 1
            continue
        hits.update(findings.hits)
        reported.update(findings.reported)
    return SelfCheckFindings(tuple(sorted(hits)), step_errors, tuple(sorted(reported - hits)))


def _file_digest(repo_dir: str, path: str) -> str:
    try:
        with open(os.path.join(repo_dir, path), "rb") as handle:
            return hashlib.sha256(handle.read()).hexdigest()
    except OSError:
        return ""


def _worktree_state(repo_dir: str, git: GitRunner) -> tuple[str, str, tuple[tuple[str, str], ...]] | None:
    try:
        head = git(list(_HEAD_COMMIT)).strip()
        tracked = git(list(_WORKTREE_DIFF))
        untracked = sorted(path for path in git(list(_UNTRACKED_LISTING)).split("\0") if path)
        return head, tracked, tuple((path, _file_digest(repo_dir, path)) for path in untracked)
    except SELF_CHECK_ERRORS:
        return None


def _run_one_repair_turn(run: Any, hits: tuple[SelfCheckHit, ...]) -> None:
    git = _entrypoint_git_runner(run.repo_dir)
    prompt = REPAIR_PROMPT.format(hits="\n".join(hit.as_line() for hit in hits))
    try:
        branch = git(list(_HEAD_BRANCH)).strip()
        with turn_identity(EXECUTOR_SELF_CHECK_REPAIR, "execute"):
            verdict = run_agent_turn(run.repo_dir, run.args.agent_name, run.args.model_name, prompt)
        if verdict is not None:
            reason = redact_agent_secrets(str(verdict.reason or verdict.verdict))
            print(f"Warning: the self-check repair turn failed: {reason}; continuing.", file=sys.stderr)
        if git(list(_HEAD_BRANCH)).strip() != branch:
            print("Warning: the self-check repair turn moved the HEAD branch; continuing.", file=sys.stderr)
    except SELF_CHECK_ERRORS as error:
        _warn("repair turn", error)


def _print_summary(found: SelfCheckFindings, remaining: SelfCheckFindings) -> None:
    entries = (*remaining.hits, *remaining.reported)
    if not found.hits and not entries:
        return
    print(f"Self-check: {len(found.hits)} hit(s) found, {len(remaining.hits)} remaining")
    for hit in entries[:PRINTED_HIT_LIMIT]:
        print(redact_agent_secrets(hit.as_line()))
    if len(entries) > PRINTED_HIT_LIMIT:
        print(f"- and {len(entries) - PRINTED_HIT_LIMIT} more")


def run_self_check(run: Any, record_base_test_runs: bool = False) -> dict[str, Any]:
    started = time.monotonic()
    base_test_runs: list[dict[str, Any]] = []
    found = collect_findings(run, base_test_runs)
    remaining = found
    if found.hits:
        git = _entrypoint_git_runner(run.repo_dir)
        before = _worktree_state(run.repo_dir, git)
        _run_one_repair_turn(run, found.hits)
        after = _worktree_state(run.repo_dir, git)
        if before is None or after is None or after != before:
            remaining = collect_findings(run, base_test_runs)
    seconds = round(time.monotonic() - started, 1)
    _print_summary(found, remaining)
    step_errors = found.step_errors + (remaining.step_errors if remaining is not found else 0)
    return {
        HITS_FOUND_FIELD: len(found.hits),
        HITS_REMAINING_FIELD: len(remaining.hits),
        SECONDS_FIELD: seconds,
        ERRORS_FIELD: step_errors,
        **(printed_test_runs(base_test_runs) if record_base_test_runs else {}),
    }
