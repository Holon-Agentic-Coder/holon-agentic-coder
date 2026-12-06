from __future__ import annotations

import ast
import re
import textwrap
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

COMPLEXITY_RULES: frozenset[str] = frozenset({"C901", "PLR0911", "PLR0912", "PLR0913", "PLR0915"})

# why: baseline frozen by intent I-1793334797-hac-ruff-complexity-gate-with-inline-baseline
BASELINE_COMPLEXITY_NOQA_COUNT: int = 23
BASELINE_ANNOTATED_FUNCTIONS_COUNT: int = 23

NOQA_DIRECTIVE_PATTERN = re.compile(r"#\s*noqa(?::\s*([A-Za-z0-9_,\s]+))?", re.IGNORECASE)
DEF_LINE_PATTERN = re.compile(r"^\s*(?:async\s+)?def\b")

SRC_DIR = Path(__file__).resolve().parent.parent / "src"

# why: unlike the raw counts, the frozen (path, rule codes) multiset rejects one-in-one-out swaps
BASELINE_SNAPSHOT: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("sandbox_executor/agent_runner.py", ("C901",)),
    ("sandbox_executor/agent_runner.py", ("PLR0913",)),
    ("sandbox_executor/budgets.py", ("PLR0913",)),
    ("sandbox_executor/entrypoint/intent_creator.py", ("PLR0915",)),
    ("sandbox_executor/flow/github/ci.py", ("PLR0913",)),
    ("sandbox_executor/flow/github/pr.py", ("PLR0913",)),
    # why: narrowed from PLR0912/PLR0913/PLR0915; post_pr_review_consensus keeps its six-parameter signature
    ("sandbox_executor/flow/github/review_post.py", ("PLR0913",)),
    ("sandbox_executor/flow/review/ensemble.py", ("PLR0913",)),
    # why: narrowed from C901/PLR0912/PLR0913/PLR0915; run_review_loop keeps its public 18-parameter signature
    ("sandbox_executor/flow/review/loop.py", ("PLR0913",)),
    ("sandbox_executor/flow/review/records.py", ("PLR0913",)),
    ("sandbox_executor/flow/review/records.py", ("PLR0913",)),
    ("sandbox_executor/knowledge/records.py", ("PLR0913",)),
    ("sandbox_executor/knowledge/stats.py", ("PLR0913",)),
    ("sandbox_executor/local_llm.py", ("PLR0913",)),
    ("sandbox_executor/preflight.py", ("PLR0913",)),
    ("sandbox_executor/review_ensemble.py", ("PLR0913",)),
    ("sandbox_executor/review_ensemble.py", ("PLR0913",)),
    ("sandbox_executor/review_ensemble.py", ("PLR0913",)),
    ("sandbox_executor/review_ensemble.py", ("PLR0913",)),
    ("sandbox_executor/review_ensemble.py", ("PLR0913",)),
    ("sandbox_executor/review_ensemble.py", ("PLR0913",)),
    ("sandbox_executor/turns.py", ("PLR0913",)),
    ("sandbox_executor/turns.py", ("PLR0913",)),
)


def extract_complexity_rules_from_line(line: str) -> list[str]:
    if not DEF_LINE_PATTERN.match(line):
        return []
    match = NOQA_DIRECTIVE_PATTERN.search(line)
    if not match:
        return []
    codes_str = match.group(1)
    if not codes_str:
        return []
    rules = [c.strip() for c in codes_str.split(",") if c.strip()]
    return [r for r in rules if r in COMPLEXITY_RULES]


def scan_complexity_noqa(src_dir: Path | str) -> dict[str, Any]:
    path = Path(src_dir)
    total_rule_count = 0
    annotated_functions_count = 0
    records: list[dict[str, Any]] = []

    for py_file in sorted(path.rglob("*.py")):
        with open(py_file, encoding="utf-8") as f:
            for line_no, line in enumerate(f, start=1):
                rules = extract_complexity_rules_from_line(line)
                if rules:
                    total_rule_count += len(rules)
                    annotated_functions_count += 1
                    records.append(
                        {
                            "file": str(py_file),
                            "line": line_no,
                            "rules": rules,
                            "source": line.strip(),
                        }
                    )

    return {
        "total_rule_count": total_rule_count,
        "annotated_functions_count": annotated_functions_count,
        "records": records,
    }


def assert_complexity_baseline(
    current_count: int,
    baseline_count: int = BASELINE_COMPLEXITY_NOQA_COUNT,
    annotated_functions: int | None = None,
    baseline_functions: int = BASELINE_ANNOTATED_FUNCTIONS_COUNT,
) -> None:
    assert current_count <= baseline_count, (
        f"Complexity # noqa baseline exceeded: current={current_count} > baseline={baseline_count}. "
        "Adding new complex functions or unapproved # noqa suppressions is strictly forbidden. "
        "Please refactor the offending function to reduce complexity."
    )
    if annotated_functions is not None:
        assert annotated_functions <= baseline_functions, (
            f"Annotated functions count exceeded: current={annotated_functions} > baseline={baseline_functions}. "
            "Please refactor rather than annotating new functions."
        )


def test_complexity_noqa_baseline_ratchet():
    assert SRC_DIR.is_dir(), f"Source directory not found: {SRC_DIR}"
    scan_result = scan_complexity_noqa(SRC_DIR)

    current_rules = scan_result["total_rule_count"]
    current_funcs = scan_result["annotated_functions_count"]

    assert_complexity_baseline(
        current_count=current_rules,
        baseline_count=BASELINE_COMPLEXITY_NOQA_COUNT,
        annotated_functions=current_funcs,
        baseline_functions=BASELINE_ANNOTATED_FUNCTIONS_COUNT,
    )

    if current_rules < BASELINE_COMPLEXITY_NOQA_COUNT:
        print(
            f"Notice: Complexity rules reduced from {BASELINE_COMPLEXITY_NOQA_COUNT} to {current_rules}. "
            "Update BASELINE_COMPLEXITY_NOQA_COUNT to ratchet down."
        )


def test_complexity_noqa_identity_baseline():
    assert SRC_DIR.is_dir(), f"Source directory not found: {SRC_DIR}"
    scan_result = scan_complexity_noqa(SRC_DIR)

    current: Counter[tuple[str, tuple[str, ...]]] = Counter(
        (Path(record["file"]).relative_to(SRC_DIR).as_posix(), tuple(record["rules"]))
        for record in scan_result["records"]
    )
    baseline: Counter[tuple[str, tuple[str, ...]]] = Counter(BASELINE_SNAPSHOT)

    new_entries = current - baseline
    assert not new_entries, (
        "Complexity # noqa annotations not present in the frozen baseline snapshot: "
        f"{sorted(new_entries.elements())}. Adding or relocating complexity suppressions is "
        "forbidden even when another suppression was removed. Refactor the function instead."
    )


def test_complexity_counting_logic_filters_correctly():
    assert extract_complexity_rules_from_line("def foo():  # noqa: F401") == []
    assert extract_complexity_rules_from_line("def foo():  # noqa: E501") == []
    assert extract_complexity_rules_from_line("def foo():  # noqa: UP036") == []
    assert extract_complexity_rules_from_line("def foo():  # noqa") == []

    assert extract_complexity_rules_from_line("x = 1  # noqa: C901") == []
    assert extract_complexity_rules_from_line("    return True  # noqa: PLR0911") == []

    assert extract_complexity_rules_from_line("def foo():  # noqa: C901") == ["C901"]
    assert extract_complexity_rules_from_line("def foo():  # noqa: C901, PLR0912") == ["C901", "PLR0912"]
    assert extract_complexity_rules_from_line("async def bar():  # noqa: PLR0911, PLR0913") == [
        "PLR0911",
        "PLR0913",
    ]
    assert extract_complexity_rules_from_line("    def baz(x, y):  # noqa: C901, PLR0912, PLR0915") == [
        "C901",
        "PLR0912",
        "PLR0915",
    ]

    assert extract_complexity_rules_from_line("def foo():  # noqa: F401, C901, E501") == ["C901"]


def test_complexity_ratchet_failure_mode():
    with pytest.raises(AssertionError, match="Complexity # noqa baseline exceeded"):
        assert_complexity_baseline(
            current_count=BASELINE_COMPLEXITY_NOQA_COUNT + 1,
            baseline_count=BASELINE_COMPLEXITY_NOQA_COUNT,
        )

    with pytest.raises(AssertionError, match="Annotated functions count exceeded"):
        assert_complexity_baseline(
            current_count=BASELINE_COMPLEXITY_NOQA_COUNT,
            baseline_count=BASELINE_COMPLEXITY_NOQA_COUNT,
            annotated_functions=BASELINE_ANNOTATED_FUNCTIONS_COUNT + 1,
            baseline_functions=BASELINE_ANNOTATED_FUNCTIONS_COUNT,
        )


# why: the scan matches raw line text, so complexity-rule noqa text must stay out of string literals in src
def test_no_complexity_noqa_outside_def_lines():
    violations: list[str] = []
    for py_file in sorted(SRC_DIR.rglob("*.py")):
        with open(py_file, encoding="utf-8") as f:
            for line_no, line in enumerate(f, start=1):
                if DEF_LINE_PATTERN.match(line):
                    continue
                match = NOQA_DIRECTIVE_PATTERN.search(line)
                if match and match.group(1):
                    found_rules = [r.strip() for r in match.group(1).split(",") if r.strip() in COMPLEXITY_RULES]
                    if found_rules:
                        violations.append(f"{py_file}:{line_no} -> {found_rules}")

    assert not violations, f"Found complexity # noqa directives outside function definitions: {violations}"


MAX_FUNCTION_COMPLEXITY: int = 15
MAX_FUNCTION_NESTING: int = 4

# why: these three nesting-5 functions belong to another change in flight; the allowlist may only shrink
ORIGINAL_FROZEN_FUNCTION_LIMITS: dict[tuple[str, str], tuple[int, int]] = {
    ("sandbox_executor/agent_runner.py", "_clear_dir_contents"): (MAX_FUNCTION_COMPLEXITY, 5),
    ("sandbox_executor/agent_runner.py", "StandardAgentRunner.resolve_credentials"): (MAX_FUNCTION_COMPLEXITY, 5),
    ("sandbox_executor/turns.py", "_drain_readers"): (MAX_FUNCTION_COMPLEXITY, 5),
}
FROZEN_FUNCTION_LIMITS: dict[tuple[str, str], tuple[int, int]] = dict(ORIGINAL_FROZEN_FUNCTION_LIMITS)

_NESTED_SCOPE_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
_NESTING_BLOCK_NODES = (
    ast.If,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.With,
    ast.AsyncWith,
    ast.Try,
    ast.TryStar,
    ast.Match,
)
_SINGLE_BRANCH_NODES = (ast.If, ast.IfExp, ast.With, ast.AsyncWith, ast.ExceptHandler, ast.match_case)
_LOOP_NODES = (ast.For, ast.AsyncFor, ast.While)
_TRY_NODES = (ast.Try, ast.TryStar)


def _iter_function_body_nodes(func: ast.FunctionDef | ast.AsyncFunctionDef) -> Iterator[ast.AST]:
    stack: list[ast.AST] = list(reversed(func.body))
    while stack:
        current = stack.pop()
        if isinstance(current, _NESTED_SCOPE_NODES):
            continue
        yield current
        stack.extend(reversed(list(ast.iter_child_nodes(current))))


def function_complexity(node: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    total = 1
    for child in _iter_function_body_nodes(node):
        if isinstance(child, _SINGLE_BRANCH_NODES):
            total += 1
        elif isinstance(child, _LOOP_NODES):
            total += 1 + int(bool(child.orelse))
        elif isinstance(child, _TRY_NODES):
            total += int(bool(child.orelse))
        elif isinstance(child, ast.comprehension):
            total += 1 + len(child.ifs)
        elif isinstance(child, ast.BoolOp):
            total += len(child.values) - 1
    return total


def _max_nesting_depth(nodes: list[ast.AST], depth: int) -> int:
    deepest = depth
    for child in nodes:
        if isinstance(child, _NESTED_SCOPE_NODES):
            continue
        next_depth = depth + 1 if isinstance(child, _NESTING_BLOCK_NODES) else depth
        child_deepest = _max_nesting_depth(list(ast.iter_child_nodes(child)), next_depth)
        deepest = max(deepest, child_deepest)
    return deepest


# why: AST-literal nesting counts elif as a nested If inside orelse, matching the intent's pre-launch scan
def function_nesting_depth(node: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    return _max_nesting_depth(list(node.body), 0)


def iter_qualified_functions(
    tree: ast.AST, prefix: str = ""
) -> Iterator[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    for child in ast.iter_child_nodes(tree):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            qualname = f"{prefix}{child.name}"
            yield qualname, child
            yield from iter_qualified_functions(child, f"{qualname}.")
        elif isinstance(child, ast.ClassDef):
            yield from iter_qualified_functions(child, f"{prefix}{child.name}.")
        else:
            yield from iter_qualified_functions(child, prefix)


def scan_function_limits(src_dir: Path | str) -> list[tuple[str, str, int, int]]:
    root = Path(src_dir)
    records: list[tuple[str, str, int, int]] = []
    for py_file in sorted(root.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        rel = py_file.relative_to(root).as_posix()
        for qualname, func in iter_qualified_functions(tree):
            records.append((rel, qualname, function_complexity(func), function_nesting_depth(func)))
    return records


def test_function_complexity_and_nesting_ratchet():
    assert SRC_DIR.is_dir(), f"Source directory not found: {SRC_DIR}"
    offenders: list[str] = []
    for rel, qualname, cc, depth in scan_function_limits(SRC_DIR):
        max_cc, max_depth = FROZEN_FUNCTION_LIMITS.get((rel, qualname), (MAX_FUNCTION_COMPLEXITY, MAX_FUNCTION_NESTING))
        if cc > max_cc or depth > max_depth:
            offenders.append(f"{rel}::{qualname} cc={cc} depth={depth} (limit cc<={max_cc} depth<={max_depth})")
    assert not offenders, "Functions exceeding complexity/nesting limits:\n" + "\n".join(offenders)


def test_frozen_function_allowlist_only_shrinks():
    extra_keys = set(FROZEN_FUNCTION_LIMITS) - set(ORIGINAL_FROZEN_FUNCTION_LIMITS)
    assert not extra_keys, f"Frozen function allowlist grew with new keys: {sorted(extra_keys)}"
    for key, (cc_limit, depth_limit) in FROZEN_FUNCTION_LIMITS.items():
        orig_cc, orig_depth = ORIGINAL_FROZEN_FUNCTION_LIMITS[key]
        assert cc_limit <= orig_cc and depth_limit <= orig_depth, (
            f"Frozen allowlist entry {key} grew from {(orig_cc, orig_depth)} to {(cc_limit, depth_limit)}"
        )
    measured = {(rel, qualname): (cc, depth) for rel, qualname, cc, depth in scan_function_limits(SRC_DIR)}
    for key in sorted(FROZEN_FUNCTION_LIMITS):
        cc, depth = measured.get(key, (0, 0))
        if cc <= MAX_FUNCTION_COMPLEXITY and depth <= MAX_FUNCTION_NESTING:
            print(
                f"Notice: Allowlisted function {key[0]}::{key[1]} now measures cc={cc} depth={depth}. "
                "Remove it from FROZEN_FUNCTION_LIMITS to ratchet down."
            )


def _measure_single_function(source: str) -> tuple[int, int]:
    tree = ast.parse(textwrap.dedent(source))
    funcs = list(iter_qualified_functions(tree))
    assert funcs, "Expected at least one function in snippet"
    _, node = funcs[0]
    return function_complexity(node), function_nesting_depth(node)


def test_function_metrics_bare_and_conditionals():
    assert _measure_single_function("def f():\n    return 1\n") == (1, 0)
    assert _measure_single_function("def f(x):\n    if x:\n        return 1\n    return 0\n") == (2, 1)
    assert _measure_single_function(
        """
        def f(x):
            if x == 1:
                return 1
            elif x == 2:
                return 2
            else:
                return 3
        """
    ) == (3, 2)
    assert _measure_single_function("def f(x):\n    return 1 if x else 0\n") == (2, 0)


def test_function_metrics_loops_with_try_and_match():
    assert _measure_single_function("def f(xs):\n    for x in xs:\n        pass\n") == (2, 1)
    assert _measure_single_function("def f(xs):\n    for x in xs:\n        pass\n    else:\n        pass\n") == (3, 1)
    assert _measure_single_function("def f(x):\n    while x:\n        break\n") == (2, 1)
    assert _measure_single_function("def f(x):\n    while x:\n        break\n    else:\n        pass\n") == (3, 1)
    assert _measure_single_function("async def f(xs):\n    async for x in xs:\n        pass\n") == (2, 1)
    assert _measure_single_function("def f(cm):\n    with cm:\n        pass\n") == (2, 1)
    assert _measure_single_function("async def f(cm):\n    async with cm:\n        pass\n") == (2, 1)
    assert _measure_single_function(
        """
        def f():
            try:
                pass
            except ValueError:
                pass
            except TypeError:
                pass
        """
    ) == (3, 1)
    assert _measure_single_function(
        """
        def f():
            try:
                pass
            except ValueError:
                pass
            else:
                pass
        """
    ) == (3, 1)
    assert _measure_single_function(
        """
        def f():
            try:
                pass
            finally:
                pass
        """
    ) == (1, 1)
    assert _measure_single_function(
        """
        def f(x):
            match x:
                case 1:
                    return 1
                case 2:
                    return 2
                case _:
                    return 0
        """
    ) == (4, 1)


def test_function_metrics_comprehensions_boolops_and_nesting():
    assert _measure_single_function("def f(xs):\n    return [x for x in xs if x > 0 if x < 10]\n") == (4, 0)
    assert _measure_single_function("def f(xss):\n    return [x for xs in xss for x in xs]\n") == (3, 0)
    assert _measure_single_function("def f(a, b, c):\n    return a and b and c\n") == (3, 0)
    assert _measure_single_function("def f(a, b, c):\n    return a or (b and c)\n") == (3, 0)
    assert _measure_single_function(
        """
        def f(cm, x):
            try:
                with cm:
                    if x:
                        return 1
            except ValueError:
                return 0
        """
    ) == (4, 3)


def test_function_metrics_exclude_nested_scopes_and_qualify_names():
    tree = ast.parse(
        textwrap.dedent(
            """
            def outer(x):
                def inner(y):
                    if y:
                        return 1
                    return 0
                fn = lambda z: 1 if z else 0
                class Local:
                    def method(self, v):
                        if v:
                            return 1
                        return 0
                return inner, fn, Local
            """
        )
    )
    found = {
        name: (function_complexity(node), function_nesting_depth(node)) for name, node in iter_qualified_functions(tree)
    }
    assert found == {
        "outer": (1, 0),
        "outer.inner": (2, 1),
        "outer.Local.method": (2, 1),
    }
