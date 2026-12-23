from __future__ import annotations

import ast
from collections.abc import Iterable
from pathlib import Path, PurePosixPath

_PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "src" / "sandbox_executor"
_PENDING_LIBRARY_SYS_EXIT: frozenset[str] = frozenset()
_CONVERTED_MODULES = (
    "runners/antigravity.py",
    "flow/run_lock.py",
    "cli/commands/_role.py",
    "cli/commands/_flow_context.py",
    "cli/commands/_flow_worktree.py",
    "cli/commands/_flow_resume.py",
    "agent_runner.py",
)


def _sys_module_and_exit_aliases(tree: ast.AST) -> tuple[set[str], set[str]]:
    sys_names, exit_names = {"sys"}, set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            sys_names.update(alias.asname or alias.name for alias in node.names if alias.name == "sys")
        elif isinstance(node, ast.ImportFrom) and node.module == "sys":
            exit_names.update(alias.asname or alias.name for alias in node.names if alias.name == "exit")
    return sys_names, exit_names


def _is_sys_exit_call(call: ast.Call, sys_names: set[str], exit_names: set[str]) -> bool:
    callee = call.func
    if isinstance(callee, ast.Attribute):
        return callee.attr == "exit" and isinstance(callee.value, ast.Name) and callee.value.id in sys_names
    return isinstance(callee, ast.Name) and callee.id in exit_names


def _sys_exit_lines_in_source(source: str) -> list[int]:
    tree = ast.parse(source)
    sys_names, exit_names = _sys_module_and_exit_aliases(tree)
    return sorted(
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _is_sys_exit_call(node, sys_names, exit_names)
    )


def _sys_exit_lines_by_module(relative_paths: Iterable[str]) -> dict[str, list[int]]:
    return {
        path: _sys_exit_lines_in_source((_PACKAGE_ROOT / path).read_text(encoding="utf-8")) for path in relative_paths
    }


def _package_modules() -> list[str]:
    return sorted(
        path.relative_to(_PACKAGE_ROOT).as_posix()
        for path in _PACKAGE_ROOT.rglob("*.py")
        if "__pycache__" not in path.parts
    )


def _is_allowed_entrypoint(relative_path: str) -> bool:
    path = PurePosixPath(relative_path)
    is_public_command = path.parent == PurePosixPath("cli/commands") and not path.name.startswith("_")
    return (
        relative_path == "cli/main.py"
        or is_public_command
        or path.parts[0] == "entrypoint"
        or path.name == "__main__.py"
    )


def test_library_modules_never_call_sys_exit() -> None:
    library_modules = [
        path
        for path in _package_modules()
        if not _is_allowed_entrypoint(path) and path not in _PENDING_LIBRARY_SYS_EXIT
    ]
    offenders = [
        f"{path}:{line}" for path, lines in _sys_exit_lines_by_module(library_modules).items() for line in lines
    ]
    assert offenders == [], f"raise a sandbox_executor.exit_errors exception instead of sys.exit at: {offenders}"


def test_pending_library_sys_exit_set_only_shrinks() -> None:
    existing = [path for path in _PENDING_LIBRARY_SYS_EXIT if (_PACKAGE_ROOT / path).is_file()]
    calling = {path for path, lines in _sys_exit_lines_by_module(existing).items() if lines}
    converted = sorted(_PENDING_LIBRARY_SYS_EXIT - calling)
    assert converted == [], f"remove {converted} from _PENDING_LIBRARY_SYS_EXIT: it no longer calls sys.exit"


def test_converted_modules_stay_free_of_sys_exit() -> None:
    assert _sys_exit_lines_by_module(_CONVERTED_MODULES) == {path: [] for path in _CONVERTED_MODULES}


def test_detector_finds_attribute_and_aliased_exit_calls() -> None:
    source = "import sys\nimport sys as system\nfrom sys import exit as quit\nsys.exit(1)\nsystem.exit(2)\nquit(3)\n"
    assert _sys_exit_lines_in_source(source) == [4, 5, 6]
    assert _sys_exit_lines_in_source("raise SystemExit(1)\nos.exit(1)\n") == []


def test_allowed_entrypoints_cover_only_the_cli_boundary() -> None:
    assert _is_allowed_entrypoint("cli/main.py")
    assert _is_allowed_entrypoint("cli/commands/flow.py")
    assert _is_allowed_entrypoint("entrypoint/review_loop.py")
    assert _is_allowed_entrypoint("benchmark/__main__.py")
    assert not _is_allowed_entrypoint("cli/commands/_role.py")
    assert not _is_allowed_entrypoint("cli/commands/sub/helper.py")
    assert not _is_allowed_entrypoint("flow/run_lock.py")
