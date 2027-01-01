from __future__ import annotations

import ast
import re
from collections.abc import Iterable, Iterator
from pathlib import PurePosixPath

from sandbox_executor.intent_prototype_imports import ModuleIndex
from sandbox_executor.issue_test_imports import _literal_import_module_names

_TIMINGS_PATH = "scripts/unit_test_timings.json"
_SHARD_PATH = "scripts/unit_test_shard.py"
_MAKEFILE_PATH = "Makefile"
_REFERENCED_SUPPORT_FILES = (_TIMINGS_PATH, _SHARD_PATH)

_PYTHON_PATH = re.compile(r"[\w./-]+\.py\b")
_RUNS_PYTEST = re.compile(r"\bpytest\b")
_RUN_KEY = re.compile(r"^(\s*(?:-\s+)?)run:\s*(.*)$")
_BLOCK_SCALAR = re.compile(r"[|>](?:[+-]?\d*|\d*[+-]?)")
_COMMAND_SPLIT = re.compile(r"(?:&&|\|\||[;|&()])")
_ENV_ASSIGN = re.compile(r"[A-Za-z_]\w*=.*")
_SHELL_PREFIXES = frozenset(
    {"if", "then", "else", "elif", "do", "!", "env", "time", "exec", "command", "sudo", "nohup"}
)


def _in_tests_folder(path: str) -> bool:
    return "tests" in path.split("/")[:-1]


def _named_test_files(job_block: str, tracked: Iterable[str]) -> list[str]:
    named = {token.removeprefix("./") for token in _PYTHON_PATH.findall(job_block)}
    return sorted(path for path in named & set(tracked) if _in_tests_folder(path) or "/test_" in f"/{path}")


def _conftests(paths: Iterable[str]) -> set[str]:
    return {path for path in paths if PurePosixPath(path).name == "conftest.py"}


def _beside_or_above(files: Iterable[str], name: str) -> set[str]:
    return {str(folder / name) for file in files for folder in PurePosixPath(file).parents}


def _holds_test_class(path: str, test_class: str) -> bool:
    if not path.endswith(".py"):
        return False
    parts = path.removesuffix(".py").split("/")
    roots = [0, *(index for index, part in enumerate(parts) if part == "tests")]
    return any(f"{test_class}.".startswith(f"{'.'.join(parts[root:])}.") for root in roots)


def _runs_pytest(job_block: str) -> bool:
    return _RUNS_PYTEST.search(job_block) is not None


def _strip_comment(line: str) -> str:
    quote: str | None = None
    for index, ch in enumerate(line):
        if quote is None:
            if ch in ("'", '"'):
                quote = ch
            elif ch == "#" and (index == 0 or line[index - 1].isspace()):
                return line[:index]
        elif ch == quote and (quote == "'" or index == 0 or line[index - 1] != "\\"):
            quote = None
    return line


def _mentions_path(text: str, path: str) -> bool:
    return re.search(rf"(?<![\w./-])(?:\./)?{re.escape(path)}(?![\w./-])", text) is not None


def _unquote_scalar(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def _run_command_lines(job_block: str) -> Iterator[str]:
    lines = job_block.splitlines()
    index = 0
    while index < len(lines):
        raw = lines[index]
        match = _RUN_KEY.match(raw)
        index += 1
        if not match:
            continue
        rest = _strip_comment(match[2]).strip()
        if rest and not _BLOCK_SCALAR.fullmatch(rest):
            yield _unquote_scalar(rest)
            continue
        base_indent = len(match[1])
        while index < len(lines):
            nxt = lines[index]
            if nxt.strip() and len(nxt) - len(nxt.lstrip(" ")) <= base_indent:
                break
            cleaned = _strip_comment(nxt).strip()
            if cleaned:
                yield cleaned
            index += 1


def _invokes_make(command_line: str) -> bool:
    for segment in _COMMAND_SPLIT.split(command_line):
        for token in segment.split():
            if token in _SHELL_PREFIXES or _ENV_ASSIGN.fullmatch(token):
                continue
            if token == "make" or token.endswith("/make"):
                return True
            break
    return False


def _support_files(job_block: str, tracked: Iterable[str]) -> set[str]:
    tracked_set = set(tracked)
    uncommented = "\n".join(_strip_comment(line) for line in job_block.splitlines())
    found = {path for path in _REFERENCED_SUPPORT_FILES if path in tracked_set and _mentions_path(uncommented, path)}
    if _MAKEFILE_PATH in tracked_set and (
        _mentions_path(uncommented, _MAKEFILE_PATH)
        or any(_invokes_make(line) for line in _run_command_lines(job_block))
    ):
        found.add(_MAKEFILE_PATH)
    return found


def _string_literals(node: ast.expr) -> Iterator[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        yield node.value
    elif isinstance(node, ast.Tuple | ast.List | ast.Set):
        for element in node.elts:
            if isinstance(element, ast.Constant) and isinstance(element.value, str):
                yield element.value


def _pytest_plugins_value(stmt: ast.stmt) -> ast.expr | None:
    if isinstance(stmt, ast.Assign) and any(
        isinstance(target, ast.Name) and target.id == "pytest_plugins" for target in stmt.targets
    ):
        return stmt.value
    if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.target.id == "pytest_plugins":
        return stmt.value
    return None


def _pytest_plugins_names(tree: ast.Module) -> Iterator[str]:
    for stmt in tree.body:
        if (value := _pytest_plugins_value(stmt)) is not None:
            yield from _string_literals(value)


def _dynamic_test_modules(tree: ast.Module, importer_path: str, index: ModuleIndex) -> set[str]:
    names = (*_pytest_plugins_names(tree), *_literal_import_module_names(tree))
    return {resolved for dotted in names if (resolved := index.resolve(dotted, importer_path)) is not None}
