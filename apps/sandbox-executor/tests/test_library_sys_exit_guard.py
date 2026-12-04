from __future__ import annotations

import ast
from pathlib import Path, PurePosixPath

_PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "src" / "sandbox_executor"
_PENDING_LIBRARY_SYS_EXIT = frozenset({"agent_runner.py"})
_CONVERTED_MODULES = (
    "runners/antigravity.py",
    "flow/run_lock.py",
    "cli/commands/_role.py",
    "cli/commands/_flow_context.py",
    "cli/commands/_flow_worktree.py",
    "cli/commands/_flow_resume.py",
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


def _sys_exit_lines(relative_path: str) -> list[int]:
    return _sys_exit_lines_in_source((_PACKAGE_ROOT / relative_path).read_text(encoding="utf-8"))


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
    offenders = [
        f"{relative_path}:{line}"
        for relative_path in _package_modules()
        if not _is_allowed_entrypoint(relative_path) and relative_path not in _PENDING_LIBRARY_SYS_EXIT
        for line in _sys_exit_lines(relative_path)
    ]
    assert offenders == [], f"raise a sandbox_executor.exit_errors exception instead of sys.exit at: {offenders}"


def test_pending_library_sys_exit_set_only_shrinks() -> None:
    converted = [
        relative_path
        for relative_path in sorted(_PENDING_LIBRARY_SYS_EXIT)
        if not (_PACKAGE_ROOT / relative_path).is_file() or not _sys_exit_lines(relative_path)
    ]
    assert converted == [], f"remove {converted} from _PENDING_LIBRARY_SYS_EXIT: it no longer calls sys.exit"


def test_converted_modules_stay_free_of_sys_exit() -> None:
    assert {path: _sys_exit_lines(path) for path in _CONVERTED_MODULES} == {path: [] for path in _CONVERTED_MODULES}
    assert _sys_exit_lines("agent_runner.py") != []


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
