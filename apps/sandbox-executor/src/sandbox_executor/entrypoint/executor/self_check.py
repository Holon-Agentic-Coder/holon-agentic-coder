from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Any

from sandbox_executor.entrypoint.conflict_resolver import run_agent_turn
from sandbox_executor.entrypoint.executor.commands import _entrypoint_git_runner
from sandbox_executor.entrypoint.executor.self_check_base_tests import (
    CODE_FILE_SUFFIX,
    NODE_SEPARATOR,
    TEST_FUNCTION_DEFINITION,
    changed_base_verdicts,
)
from sandbox_executor.entrypoint.executor_impacted_tests import _is_test_module
from sandbox_executor.git import GitRunner, changed_paths
from sandbox_executor.redaction import redact_agent_secrets

AddedLine = tuple[str, int, str]

HITS_FOUND_FIELD = "self_check_hits_found"
HITS_REMAINING_FIELD = "self_check_hits_remaining"
SECONDS_FIELD = "self_check_seconds"
PRINTED_HIT_LIMIT = 20
INTENT_TEXT_FIELDS = ("goal", "description", "acceptance_criteria", "constraints")
CONSTRAINTS_FIELD = "constraints"
CHANGE_SET_STEP = "change set"
FORBIDDEN_CONSTRUCT_CHECK = "forbidden construct"
NAMED_TEST_CHECK = "named test"
CHANGED_VERDICT_CHECK = "changed verdict"
SELF_CHECK_ERRORS = (OSError, RuntimeError, ValueError, subprocess.SubprocessError)

ENVIRONMENT_READ = "direct environment read"
BROAD_HANDLER = "broad or bare exception handler"
SHELL_EXECUTION = "shell execution of a subprocess"
SUPPRESSION_MARKER = "lint or type suppression marker"
SLEEPING_CALL = "sleeping call"

REPAIR_PROMPT = (
    "Stage 3 ran its deterministic self-check on your changes against the plan tip, before the tests are measured, "
    "and it reported these hits:\n{hits}\n\nFix each hit once. For a forbidden construct, replace the construct on "
    "the reported line with one the intent constraints allow. For a named test, add the test the intent names; "
    "leave the name alone when the intent does not mean it as a test. For a changed verdict, a test case of the plan "
    "tip no longer passes against your change: restore the behaviour, but keep a verdict change the intent asks for. "
    "Do not commit, push, switch branches or edit the ledger."
)

_ADDED_LINES_DIFF = ["-c", "core.quotePath=false", "diff", "--no-color", "--no-ext-diff", "--no-renames", "--unified=0"]
_UNTRACKED_LISTING = ["ls-files", "--others", "--exclude-standard", "-z"]
_TEST_FILE_LISTING = ["ls-files", "--cached", "--others", "--exclude-standard", "-z"]
_HEAD_BRANCH = ["rev-parse", "--abbrev-ref", "HEAD"]
_HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_INTENT_WORD = re.compile(r"[^\s`'\"(),;]+")
_PATH_WORD = re.compile(r"[\w./-]+")
_TEST_IDENTIFIER = re.compile(r"test_\w+")
_PARAMETER_SUFFIX = re.compile(r"\[.*\]$")
_SENTENCE_PUNCTUATION = ".:!?"


@dataclass(frozen=True, order=True)
class SelfCheckHit:
    check: str
    location: str
    detail: str

    def as_line(self) -> str:
        return f"- {self.check}: {self.location}: {self.detail}"


@dataclass(frozen=True)
class ForbiddenToken:
    token_class: str
    literal: str
    sample: str


@dataclass(frozen=True)
class SelfCheckFindings:
    hits: tuple[SelfCheckHit, ...] = ()
    bound_statements: tuple[str, ...] = ()


def _token(token_class: str, fragments: tuple[str, ...], sample_template: str) -> ForbiddenToken:
    literal = "".join(fragments)
    return ForbiddenToken(token_class, literal, sample_template.format(token=literal))


# why: every literal is joined from fragments so no line of this module holds a token the check reports.
FORBIDDEN_TOKENS: tuple[ForbiddenToken, ...] = (
    _token(ENVIRONMENT_READ, ("os.", "environ"), "home = {token}['HOME']"),
    _token(ENVIRONMENT_READ, ("os.", "getenv"), "home = {token}('HOME')"),
    _token(BROAD_HANDLER, ("except ", "Exception"), "{token} as error:"),
    _token(BROAD_HANDLER, ("except ", "BaseException"), "{token}:"),
    _token(BROAD_HANDLER, ("except", ":"), "{token}"),
    _token(SHELL_EXECUTION, ("shell", "=True"), "subprocess.run(command, {token})"),
    _token(SHELL_EXECUTION, ("os.", "system"), "{token}(command)"),
    _token(SUPPRESSION_MARKER, ("no", "qa"), "import unused  # {token}"),
    _token(SUPPRESSION_MARKER, ("type: ", "ignore"), "value = call()  # {token}"),
    _token(SUPPRESSION_MARKER, ("pyright: ", "ignore"), "value = call()  # {token}"),
    _token(SLEEPING_CALL, ("time.", "sleep"), "{token}(1)"),
    _token(SLEEPING_CALL, ("asyncio.", "sleep"), "await {token}(1)"),
)


def intent_texts(intent_data: Any) -> dict[str, list[str]]:
    texts: dict[str, list[str]] = {}
    for field_name in INTENT_TEXT_FIELDS:
        value = intent_data.get(field_name) if isinstance(intent_data, dict) else None
        entries = [value] if isinstance(value, str) else value if isinstance(value, list) else []
        texts[field_name] = [entry for entry in entries if isinstance(entry, str)]
    return texts


def named_forbidden_tokens(constraints: Iterable[str]) -> list[ForbiddenToken]:
    constraint_texts = list(constraints)
    return [token for token in FORBIDDEN_TOKENS if any(token.literal in text for text in constraint_texts)]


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


def _readable_text(repo_dir: str, path: str) -> str:
    try:
        with open(os.path.join(repo_dir, path), encoding="utf-8") as handle:
            return handle.read()
    except (OSError, UnicodeDecodeError):
        # why: a deleted, binary or unreadable file holds no added line and defines no test, so it reads as empty.
        return ""


def _untracked_file_lines(repo_dir: str, git: GitRunner, code_files: list[str]) -> Iterator[AddedLine]:
    untracked = set(git([*_UNTRACKED_LISTING, "--", *code_files]).split("\0"))
    for path in code_files:
        if path in untracked:
            lines = _readable_text(repo_dir, path).split("\n")
            yield from ((path, number, text) for number, text in enumerate(lines, start=1))


def forbidden_construct_hits(tokens: Iterable[ForbiddenToken], added_lines: Iterable[AddedLine]) -> list[SelfCheckHit]:
    named_tokens = list(tokens)
    return [
        SelfCheckHit(FORBIDDEN_CONSTRUCT_CHECK, f"{path}:{number}", f"{token.token_class} `{token.literal}`")
        for path, number, text in added_lines
        for token in named_tokens
        if token.literal in text
    ]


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


def _undefined_test_functions(repo_dir: str, test_files: list[str], identifiers: set[str]) -> set[str]:
    undefined = set(identifiers)
    for test_file in test_files:
        if not undefined:
            break
        undefined.difference_update(TEST_FUNCTION_DEFINITION.findall(_readable_text(repo_dir, test_file)))
    return undefined


class _Inspection:
    def __init__(self, run: Any) -> None:
        self.repo_dir: str = run.repo_dir
        self.plan_tip: str = run.plan_tip
        self.git: GitRunner = _entrypoint_git_runner(run.repo_dir)
        self.texts = intent_texts(run.intent_data)
        self.change_set: list[str] = []

    def read_change_set(self) -> SelfCheckFindings:
        self.change_set = changed_paths(self.repo_dir, self.plan_tip, git_runner=self.git)
        return SelfCheckFindings()

    def check_forbidden_constructs(self) -> SelfCheckFindings:
        tokens = named_forbidden_tokens(self.texts[CONSTRAINTS_FIELD])
        code_files = [path for path in self.change_set if path.endswith(CODE_FILE_SUFFIX)]
        if not tokens or not code_files:
            return SelfCheckFindings()
        diff_text = self.git([*_ADDED_LINES_DIFF, self.plan_tip, "--", *code_files])
        added_lines = (*added_lines_of_diff(diff_text), *_untracked_file_lines(self.repo_dir, self.git, code_files))
        return SelfCheckFindings(tuple(forbidden_construct_hits(tokens, added_lines)))

    def check_named_tests(self) -> SelfCheckFindings:
        paths, identifiers = tests_named_in(text for field_texts in self.texts.values() for text in field_texts)
        if not paths and not identifiers:
            return SelfCheckFindings()
        test_files = [
            path
            for path in self.git(list(_TEST_FILE_LISTING)).split("\0")
            if _is_test_module(path) and os.path.isfile(os.path.join(self.repo_dir, path))
        ]
        stems = {os.path.basename(test_file).removesuffix(CODE_FILE_SUFFIX) for test_file in test_files}
        undefined = _undefined_test_functions(self.repo_dir, test_files, identifiers - stems)
        unmatched = unmatched_named_paths(paths, test_files) | undefined
        detail = "the intent names this test and no added or existing test matches it"
        return SelfCheckFindings(tuple(SelfCheckHit(NAMED_TEST_CHECK, name, detail) for name in unmatched))

    def check_changed_verdicts(self) -> SelfCheckFindings:
        report = changed_base_verdicts(self.repo_dir, self.plan_tip, self.change_set, self.git)
        detail = "this test case of the plan tip no longer passes against the change"
        hits = tuple(SelfCheckHit(CHANGED_VERDICT_CHECK, case, detail) for case in report.changed_test_cases)
        return SelfCheckFindings(hits, report.bound_statements)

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


def collect_findings(run: Any) -> SelfCheckFindings:
    hits: set[SelfCheckHit] = set()
    bound_statements: list[str] = []
    for check_name, check in _Inspection(run).checks():
        try:
            findings = check()
        except SELF_CHECK_ERRORS as error:
            _warn(f"step '{check_name}'", error)
            continue
        hits.update(findings.hits)
        bound_statements.extend(findings.bound_statements)
    return SelfCheckFindings(tuple(sorted(hits)), tuple(bound_statements))


def _run_one_repair_turn(run: Any, hits: tuple[SelfCheckHit, ...]) -> None:
    git = _entrypoint_git_runner(run.repo_dir)
    prompt = REPAIR_PROMPT.format(hits="\n".join(hit.as_line() for hit in hits))
    try:
        branch = git(list(_HEAD_BRANCH)).strip()
        verdict = run_agent_turn(run.repo_dir, run.args.agent_name, run.args.model_name, prompt)
        if verdict is not None:
            reason = redact_agent_secrets(str(verdict.reason or verdict.verdict))
            print(f"Warning: the self-check repair turn failed: {reason}; continuing.", file=sys.stderr)
        if git(list(_HEAD_BRANCH)).strip() != branch:
            print("Warning: the self-check repair turn moved the HEAD branch; continuing.", file=sys.stderr)
    except SELF_CHECK_ERRORS as error:
        _warn("repair turn", error)


def _print_summary(found: SelfCheckFindings, remaining: SelfCheckFindings) -> None:
    bound_statements = tuple(dict.fromkeys((*found.bound_statements, *remaining.bound_statements)))
    if not found.hits and not bound_statements:
        return
    counts = f"Self-check: {len(found.hits)} hit(s) found, {len(remaining.hits)} remaining"
    print(redact_agent_secrets("; ".join((counts, *bound_statements))))
    for hit in remaining.hits[:PRINTED_HIT_LIMIT]:
        print(redact_agent_secrets(hit.as_line()))
    if len(remaining.hits) > PRINTED_HIT_LIMIT:
        print(f"- and {len(remaining.hits) - PRINTED_HIT_LIMIT} more")


def run_self_check(run: Any) -> dict[str, Any]:
    started = time.monotonic()
    found = collect_findings(run)
    remaining = found
    if found.hits:
        _run_one_repair_turn(run, found.hits)
        remaining = collect_findings(run)
    seconds = round(time.monotonic() - started, 1)
    _print_summary(found, remaining)
    return {HITS_FOUND_FIELD: len(found.hits), HITS_REMAINING_FIELD: len(remaining.hits), SECONDS_FIELD: seconds}
