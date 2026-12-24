from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from sandbox_executor.entrypoint.executor.self_check_base_tests import CODE_FILE_SUFFIX, readable_text

AddedLine = tuple[str, int, str]

FORBIDDEN_CONSTRUCT_CHECK = "forbidden construct"

ENVIRONMENT_READ = "direct environment read"
BROAD_HANDLER = "broad or bare exception handler"
SHELL_EXECUTION = "shell execution of a subprocess"
SUPPRESSION_MARKER = "lint or type suppression marker"
SLEEPING_CALL = "sleeping call"
DOCSTRING = "docstring"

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


def phrase_selected_classes(constraints: Iterable[str]) -> set[str]:
    folded = [constraint.casefold() for constraint in constraints]
    return {
        token_class for phrase, token_class in PHRASE_TOKEN_CLASSES.items() if any(phrase in text for text in folded)
    }


def selected_constructs(constraints: Iterable[str]) -> SelectedConstructs:
    constraint_texts = list(constraints)
    classes = phrase_selected_classes(constraint_texts)
    tokens = tuple(
        token
        for token in FORBIDDEN_TOKENS
        if token.token_class in classes or any(token.literal in text for text in constraint_texts)
    )
    return SelectedConstructs(tokens, DOCSTRING in classes)


def forbidden_construct_hits(tokens: Iterable[ForbiddenToken], added_lines: Iterable[AddedLine]) -> list[SelfCheckHit]:
    named_tokens = list(tokens)
    return [
        SelfCheckHit(FORBIDDEN_CONSTRUCT_CHECK, f"{path}:{number}", f"{token.token_class} `{token.literal}`")
        for path, number, text in added_lines
        for token in named_tokens
        if token.literal in text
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


def docstring_hits(repo_dir: str, added_lines: Iterable[AddedLine]) -> list[SelfCheckHit]:
    added_numbers: dict[str, set[int]] = defaultdict(set)
    for path, number, _text in added_lines:
        if path.endswith(CODE_FILE_SUFFIX):
            added_numbers[path].add(number)
    return [
        SelfCheckHit(FORBIDDEN_CONSTRUCT_CHECK, f"{path}:{start}", DOCSTRING)
        for path, numbers in sorted(added_numbers.items())
        for start, end in docstring_spans(readable_text(repo_dir, path))
        if numbers.intersection(range(start, end + 1))
    ]
