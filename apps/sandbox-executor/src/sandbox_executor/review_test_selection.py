from __future__ import annotations

import ast
import re
import shlex
from collections.abc import Iterator, Sequence

ADDOPTS = "PYTEST_ADDOPTS"
PLAIN_FLAGS = frozenset({"-q", "-v", "-vv", "-x", "-s", "--collect-only", "--co", "--help", "-h", "--version"})
PLAIN_VALUE_FLAGS = frozenset({"-k", "-m", "-n", "--dist", "--maxfail", "--tb"})
SELECTION_FLAGS = ("-k", "-m")
_RUNS_NO_TESTS = frozenset({"--collect-only", "--co", "--help", "-h", "--version"})
_TEST_FILE_RE = re.compile(r"(?:[\w.-]+/)*(?:test_[\w-]*|[\w-]+_test)\.py(?:::[^\n]+)?")
_SELECTION_WORDS = frozenset({"and", "or", "not", "(", ")"})


# why: an expression that still holds when no test name matches keeps nearly every test, so it does not select.
def positive_selection(expression: str) -> bool:
    words = [word if word in _SELECTION_WORDS else "False" for word in re.findall(r"[()]|[^\s()]+", expression)]
    try:
        return bool(words) and not _holds(ast.parse(" ".join(words), mode="eval").body)
    except (SyntaxError, RecursionError):
        return False


def _holds(node: ast.expr) -> bool:
    if isinstance(node, ast.BoolOp):
        return (all if isinstance(node.op, ast.And) else any)(map(_holds, node.values))
    return isinstance(node, ast.UnaryOp) and not _holds(node.operand)


def addopts_arguments(assignment: str) -> list[str] | None:
    try:
        return shlex.split(assignment.partition("=")[2])
    except ValueError:
        return None


# why: pytest reads PYTEST_ADDOPTS before the command line and keeps only the last -k and -m, so the order decides.
def selects_tests(arguments: Sequence[str]) -> bool:
    last: dict[str, str] = {}
    targeted, words = False, iter(arguments)
    for word in words:
        option = _value_option(word, words)
        if option is not None:
            last[option[0]] = option[1]
        elif word in PLAIN_FLAGS or _TEST_FILE_RE.fullmatch(word):
            targeted |= word not in PLAIN_FLAGS or word in _RUNS_NO_TESTS
        else:
            return False
    return targeted or any(positive_selection(last.get(flag, "")) for flag in SELECTION_FLAGS)


def _value_option(word: str, rest: Iterator[str]) -> tuple[str, str] | None:
    if word[:2] in PLAIN_VALUE_FLAGS:
        attached = word[2:]
        return word[:2], attached.removeprefix("=") if attached else next(rest, "")
    flag, equals, value = word.partition("=")
    if flag in PLAIN_VALUE_FLAGS:
        return flag, value if equals else next(rest, "")
    return None
