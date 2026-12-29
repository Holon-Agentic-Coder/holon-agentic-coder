from __future__ import annotations

import ast
import io
import os
import re
import tokenize
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from sandbox_executor.entrypoint.executor.self_check_base_tests import CODE_FILE_SUFFIX, readable_text
from sandbox_executor.entrypoint.executor.self_check_constraint_wording import negated_subject_classes

AddedLine = tuple[str, int, str]

FORBIDDEN_CONSTRUCT_CHECK = "forbidden construct"

ENVIRONMENT_READ = "direct environment read"
BROAD_HANDLER = "broad or bare exception handler"
SHELL_EXECUTION = "shell execution of a subprocess"
SUPPRESSION_MARKER = "lint or type suppression marker"
SLEEPING_CALL = "sleeping call"
DOCSTRING = "docstring"
COMMENT = "comment other than a why comment"
SHELL_SCRIPT_SUFFIXES = (".sh", ".bash", ".dash", ".zsh", ".ksh")
HASH_COMMENT_SUFFIXES = (*SHELL_SCRIPT_SUFFIXES, ".yaml", ".yml")
CONSTRUCT_FILE_SUFFIXES = (".py", *HASH_COMMENT_SUFFIXES)
WHY_COMMENT_PREFIX = "# why:"
INTERPRETER_PREFIX = "#!"
SHEBANG_READ_LIMIT = 256
SHELL_INTERPRETERS = frozenset({"sh", "bash", "dash", "zsh", "ksh"})
SHELL_SLEEP_SPELLING = "sleep"
SHELL_SLEEP_COMMAND = re.compile(r"(?:^|[;&|({]|\b(?:then|do|else)\b)\s*sleep\s+[^\s;&|]")

PHRASE_TOKEN_CLASSES: dict[str, str] = {
    "direct environment read": ENVIRONMENT_READ,
    "environment variable read": ENVIRONMENT_READ,
    "broad exception handler": BROAD_HANDLER,
    "broad except": BROAD_HANDLER,
    "bare except": BROAD_HANDLER,
    "bare exception handler": BROAD_HANDLER,
    "catch-all handler": BROAD_HANDLER,
    "shell execution": SHELL_EXECUTION,
    "shell subprocess": SHELL_EXECUTION,
    "suppression marker": SUPPRESSION_MARKER,
    "suppression comment": SUPPRESSION_MARKER,
    "lint suppression": SUPPRESSION_MARKER,
    "type suppression": SUPPRESSION_MARKER,
    "sleeping call": SLEEPING_CALL,
    "sleep call": SLEEPING_CALL,
    "wall-clock wait": SLEEPING_CALL,
    "docstring": DOCSTRING,
    "sleeps for real": SLEEPING_CALL,
    "test sleeps": SLEEPING_CALL,
    "real sleep": SLEEPING_CALL,
    "no sleeping": SLEEPING_CALL,
    "new environment read": ENVIRONMENT_READ,
    "no environment read": ENVIRONMENT_READ,
    "read no environment variables": ENVIRONMENT_READ,
    "no broad handler": BROAD_HANDLER,
    "blanket except": BROAD_HANDLER,
    "catch-all except": BROAD_HANDLER,
    "no exception handler": BROAD_HANDLER,
    "through a shell": SHELL_EXECUTION,
}

COMMENT_PHRASES: tuple[str, ...] = (
    "comments except",
    "no comments",
    "explanatory comments",
    "docstrings or comments",
    "only allowed comment",
)

SUBJECT_WORD_CLASSES: dict[str, str] = {
    **dict.fromkeys(("sleep", "sleeps", "sleeping"), SLEEPING_CALL),
    **dict.fromkeys(("environment", "env"), ENVIRONMENT_READ),
    **dict.fromkeys(("exception", "exceptions"), BROAD_HANDLER),
    **dict.fromkeys(("comment", "comments"), COMMENT),
    **dict.fromkeys(("docstring", "docstrings"), DOCSTRING),
    "shell": SHELL_EXECUTION,
    **dict.fromkeys(("suppression", "suppressions"), SUPPRESSION_MARKER),
}

_DOCSTRING_OWNERS = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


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
class SelectedConstructs:
    tokens: tuple[ForbiddenToken, ...] = ()
    docstrings: bool = False
    comments: bool = False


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


# why: tools read directives, so a comment constraint never forbids them; suppression keeps its own token class.
MACHINE_DIRECTIVES = (
    "no" + r"qa\b",
    "type:",
    "pyright:",
    "mypy:",
    r"pragma\b",
    "fmt:",
    "isort:",
    r"shellcheck\b",
    "coding[:=]",
)
MACHINE_DIRECTIVE = re.compile(rf"#\s*(-\*-.*)?({'|'.join(MACHINE_DIRECTIVES)})")


def phrase_selected_classes(constraints: Iterable[str]) -> set[str]:
    folded = [constraint.casefold() for constraint in constraints]
    classes = {
        token_class for phrase, token_class in PHRASE_TOKEN_CLASSES.items() if any(phrase in text for text in folded)
    }
    if any(phrase in text for phrase in COMMENT_PHRASES for text in folded):
        classes.add(COMMENT)
    return classes


def word_selected_classes(constraints: Iterable[str]) -> set[str]:
    constraint_texts = list(constraints)
    return negated_subject_classes(constraint_texts, SUBJECT_WORD_CLASSES) - phrase_selected_classes(constraint_texts)


def phrase_selected_constructs(constraints: Iterable[str]) -> SelectedConstructs:
    constraint_texts = list(constraints)
    classes = phrase_selected_classes(constraint_texts)
    tokens = tuple(
        token
        for token in FORBIDDEN_TOKENS
        if token.token_class in classes or any(token.literal in text for text in constraint_texts)
    )
    return SelectedConstructs(tokens, DOCSTRING in classes, COMMENT in classes)


def report_only_constructs(constraints: Iterable[str]) -> SelectedConstructs:
    constraint_texts = list(constraints)
    repair = phrase_selected_constructs(constraint_texts)
    repair_tokens = set(repair.tokens)
    classes = word_selected_classes(constraint_texts)
    tokens = tuple(token for token in FORBIDDEN_TOKENS if token.token_class in classes and token not in repair_tokens)
    return SelectedConstructs(
        tokens, DOCSTRING in classes and not repair.docstrings, COMMENT in classes and not repair.comments
    )


def selected_constructs(constraints: Iterable[str]) -> SelectedConstructs:
    constraint_texts = list(constraints)
    classes = phrase_selected_classes(constraint_texts) | word_selected_classes(constraint_texts)
    tokens = tuple(
        token
        for token in FORBIDDEN_TOKENS
        if token.token_class in classes or any(token.literal in text for text in constraint_texts)
    )
    return SelectedConstructs(tokens, DOCSTRING in classes, COMMENT in classes)


def forbidden_construct_hits(tokens: Iterable[ForbiddenToken], added_lines: Iterable[AddedLine]) -> list[SelfCheckHit]:
    named_tokens = list(tokens)
    return [
        SelfCheckHit(FORBIDDEN_CONSTRUCT_CHECK, f"{path}:{number}", f"{token.token_class} `{token.literal}`")
        for path, number, text in added_lines
        for token in named_tokens
        if token.literal in text
    ]


def _first_line_prefix(repo_dir: str, path: str) -> str:
    try:
        with open(os.path.join(repo_dir, path), encoding="utf-8") as handle:
            return handle.read(SHEBANG_READ_LIMIT).split("\n", 1)[0]
    except (OSError, UnicodeDecodeError):
        return ""


def has_shell_interpreter(first_line: str) -> bool:
    if not first_line.startswith(INTERPRETER_PREFIX):
        return False
    tokens = first_line[len(INTERPRETER_PREFIX) :].split(None, 2)
    if not tokens:
        return False
    command = os.path.basename(tokens[0])
    if command == "env":
        if len(tokens) < 2:
            return False
        command = os.path.basename(tokens[1])
    return command in SHELL_INTERPRETERS


def is_shell_script(repo_dir: str, path: str) -> bool:
    if path.endswith(SHELL_SCRIPT_SUFFIXES):
        return True
    if os.path.splitext(path)[1]:
        return False
    return has_shell_interpreter(_first_line_prefix(repo_dir, path))


def shell_sleep_hits(shell_lines: Iterable[AddedLine]) -> list[SelfCheckHit]:
    return [
        SelfCheckHit(FORBIDDEN_CONSTRUCT_CHECK, f"{path}:{number}", f"{SLEEPING_CALL} `{SHELL_SLEEP_SPELLING}`")
        for path, number, text in shell_lines
        if not text.lstrip().startswith("#") and SHELL_SLEEP_COMMAND.search(text)
    ]


def _first_statement_is_a_string(node: ast.AST) -> ast.Expr | None:
    body = getattr(node, "body", None) if isinstance(node, _DOCSTRING_OWNERS) else None
    first = body[0] if body else None
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
        return first
    return None


def docstring_spans(text: str) -> Iterator[tuple[int, int]]:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        # why: a file that does not parse, or holds a null byte, has no syntax tree and so holds no docstring hit.
        return
    for node in ast.walk(tree):
        docstring = _first_statement_is_a_string(node)
        if docstring is not None:
            yield docstring.lineno, docstring.end_lineno or docstring.lineno


def added_numbers_by_path(added_lines: Iterable[AddedLine], suffixes: tuple[str, ...]) -> dict[str, set[int]]:
    added_numbers: dict[str, set[int]] = defaultdict(set)
    for path, number, _text in added_lines:
        if path.endswith(suffixes):
            added_numbers[path].add(number)
    return added_numbers


def docstring_hits(repo_dir: str, added_lines: Iterable[AddedLine]) -> list[SelfCheckHit]:
    added_numbers = added_numbers_by_path(added_lines, (CODE_FILE_SUFFIX,))
    return [
        SelfCheckHit(FORBIDDEN_CONSTRUCT_CHECK, f"{path}:{start}", DOCSTRING)
        for path, numbers in sorted(added_numbers.items())
        for start, end in docstring_spans(readable_text(repo_dir, path))
        if numbers.intersection(range(start, end + 1))
    ]


def is_allowed_comment(text: str, line: int) -> bool:
    comment = text.lstrip()
    return (
        comment.startswith(WHY_COMMENT_PREFIX)
        or MACHINE_DIRECTIVE.match(comment) is not None
        or (line == 1 and comment.startswith(INTERPRETER_PREFIX))
    )


def python_comment_lines(text: str) -> Iterator[tuple[int, str]]:
    try:
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            if token.type == tokenize.COMMENT:
                yield token.start[0], token.string
    except (tokenize.TokenError, SyntaxError):
        # why: a file that does not tokenize has no reliable comment tokens, mirroring the docstring check.
        return


def hash_comment_lines(added_lines: Iterable[AddedLine]) -> Iterator[tuple[str, int, str]]:
    for path, number, text in added_lines:
        if path.endswith(HASH_COMMENT_SUFFIXES) and text.lstrip().startswith("#"):
            yield path, number, text


def comment_hits(repo_dir: str, added_lines: Iterable[AddedLine]) -> list[SelfCheckHit]:
    lines = list(added_lines)
    python_comments = (
        (path, number, comment)
        for path, numbers in sorted(added_numbers_by_path(lines, (CODE_FILE_SUFFIX,)).items())
        for number, comment in python_comment_lines(readable_text(repo_dir, path))
        if number in numbers
    )
    return [
        SelfCheckHit(FORBIDDEN_CONSTRUCT_CHECK, f"{path}:{number}", COMMENT)
        for path, number, comment in (*python_comments, *hash_comment_lines(lines))
        if not is_allowed_comment(comment, number)
    ]
