from __future__ import annotations

import ast
from pathlib import Path

import pytest

PACKAGE_DIR = Path(__file__).resolve().parents[1] / "src" / "sandbox_executor"

# why: bare print() is excluded -- it bypasses the redacting module loggers the intent protects.
VISIBLE_CALL_NAMES = frozenset(
    {"debug", "info", "warning", "error", "exception", "critical", "log", "warn", "print_exc"}
)

NESTED_BROAD_HANDLER = "try:\n    pass\nexcept Exception:\n    try:\n        pass\n    except OSError:\n"


def _own_body_nodes(handler: ast.ExceptHandler) -> list[ast.AST]:
    # why: a nested handler's logging must not credit the outer handler, so the walk prunes them.
    nodes: list[ast.AST] = []

    def descend(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ExceptHandler):
                continue
            nodes.append(child)
            descend(child)

    for statement in handler.body:
        nodes.append(statement)
        descend(statement)
    return nodes


def _is_broad_exception_type(expr: ast.expr | None) -> bool:
    if expr is None:
        return False
    if isinstance(expr, ast.Name):
        return expr.id == "Exception"
    if isinstance(expr, ast.Attribute):
        return expr.attr == "Exception" and isinstance(expr.value, ast.Name) and expr.value.id == "builtins"
    if isinstance(expr, ast.Tuple):
        return any(_is_broad_exception_type(elt) for elt in expr.elts)
    return False


def _handler_uses_bound_exception(handler: ast.ExceptHandler) -> bool:
    if handler.name is None:
        return False
    return any(isinstance(node, ast.Name) and node.id == handler.name for node in _own_body_nodes(handler))


def _handler_body_is_visible(handler: ast.ExceptHandler) -> bool:
    nodes = _own_body_nodes(handler)
    if any(isinstance(node, ast.Raise) for node in nodes):
        return True
    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        called = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None
        if called in VISIBLE_CALL_NAMES:
            return True
    return _handler_uses_bound_exception(handler)


def silent_broad_handler_at(source: str) -> list[int]:
    tree = ast.parse(source)
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.ExceptHandler)
        and _is_broad_exception_type(node.type)
        and not _handler_body_is_visible(node)
    ]


def silent_broad_handlers_in_package(package_dir: Path) -> list[str]:
    offenders: list[str] = []
    for path in sorted(package_dir.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        for lineno in silent_broad_handler_at(path.read_text(encoding="utf-8")):
            offenders.append(f"{path.relative_to(package_dir).as_posix()}:{lineno}")
    return offenders


def test_sandbox_executor_has_no_silent_broad_except_handler() -> None:
    assert any(PACKAGE_DIR.rglob("*.py"))
    offenders = silent_broad_handlers_in_package(PACKAGE_DIR)
    assert offenders == [], "\n".join(offenders)


@pytest.mark.parametrize(
    "source",
    [
        "try:\n    pass\nexcept Exception:\n    pass\n",
        "try:\n    pass\nexcept Exception:\n    return None\n",
        "try:\n    pass\nexcept (ValueError, Exception):\n    continue\n",
        "try:\n    pass\nexcept builtins.Exception:\n    pass\n",
        "try:\n    pass\nexcept Exception:\n    print('step failed')\n",
        NESTED_BROAD_HANDLER + "        logger.debug('inner failed')\n",
        NESTED_BROAD_HANDLER + "        raise\n",
    ],
)
def test_detector_flags_silent_broad_handlers(source: str) -> None:
    assert silent_broad_handler_at(source) == [3]


@pytest.mark.parametrize(
    "source",
    [
        "try:\n    pass\nexcept Exception as exc:\n    raise\n",
        "try:\n    pass\nexcept Exception as exc:\n    logger.warning('%s', type(exc).__name__)\n",
        "try:\n    pass\nexcept Exception:\n    logger.debug('step failed')\n",
        "try:\n    pass\nexcept Exception as exc:\n    if exc:\n        pass\n",
        "try:\n    pass\nexcept ValueError:\n    pass\n",
    ],
)
def test_detector_passes_visible_or_narrow_handlers(source: str) -> None:
    assert silent_broad_handler_at(source) == []
