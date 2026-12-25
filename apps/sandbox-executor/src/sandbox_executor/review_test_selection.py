from __future__ import annotations

import ast
import re
import shlex
from collections.abc import Sequence

ADDOPTS = "PYTEST_ADDOPTS"
SELECTION_FLAGS = ("-k", "-m")
_RUNS_NO_TESTS = frozenset({"--collect-only", "--co", "--help", "-h", "--version"})
_VALUE_FLAGS = frozenset(
    {"-k", "-m", "-n", "-c", "-p", "-o", "-W", "--dist", "--maxfail", "--tb", "--deselect", "--ignore"}
    | {"--ignore-glob", "--rootdir", "--confcutdir", "--basetemp", "--junitxml", "--durations"}
)
_SHORT_VALUE_FLAGS = frozenset(flag for flag in _VALUE_FLAGS if len(flag) == 2)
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


def addopts_arguments(assignment: str) -> list[str]:
    try:
        return shlex.split(assignment.partition("=")[2])
    except ValueError:
        return []


# why: pytest reads PYTEST_ADDOPTS before the command line and keeps only the last -k and -m, so the order decides.
def narrows_tests(arguments: Sequence[str]) -> bool:
    last: dict[str, str] = {}
    named, words = False, list(arguments)
    at = 0
    while at < len(words):
        flag, value, at = _option_value(words, at)
        if flag in SELECTION_FLAGS:
            last[flag] = value
        named |= flag is None and (value in _RUNS_NO_TESTS or _TEST_FILE_RE.fullmatch(value) is not None)
    return named or any(positive_selection(last.get(flag, "")) for flag in SELECTION_FLAGS)


def _option_value(words: Sequence[str], at: int) -> tuple[str | None, str, int]:
    word = words[at]
    flag, equals, value = word.partition("=")
    if flag in _VALUE_FLAGS:
        return (flag, value, at + 1) if equals else (flag, next(iter(words[at + 1 :]), ""), at + 2)
    if word[:2] in _SHORT_VALUE_FLAGS and len(word) > 2:
        return word[:2], word[2:].removeprefix("="), at + 1
    return None, word, at + 1
