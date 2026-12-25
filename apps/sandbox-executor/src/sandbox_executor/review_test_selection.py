from __future__ import annotations

import ast
import re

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
