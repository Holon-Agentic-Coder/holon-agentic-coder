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
BASELINE_COMPLEXITY_NOQA_COUNT: int = 22
BASELINE_ANNOTATED_FUNCTIONS_COUNT: int = 22
BASELINE_SCRIPTS_COMPLEXITY_NOQA_COUNT: int = 0

NOQA_DIRECTIVE_PATTERN = re.compile(r"#\s*noqa(?::\s*([A-Za-z0-9_,\s]+))?", re.IGNORECASE)
DEF_LINE_PATTERN = re.compile(r"^\s*(?:async\s+)?def\b")

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
SCRIPTS_DIR = Path(__file__).resolve().parents[3] / "scripts"

# why: unlike the raw counts, the frozen (path, rule codes) multiset rejects one-in-one-out swaps
BASELINE_SNAPSHOT: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("sandbox_executor/agent_runner_base.py", ("PLR0913",)),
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
    ("sandbox_executor/review_ensemble_support.py", ("PLR0913",)),
    ("sandbox_executor/review_ensemble_types.py", ("PLR0913",)),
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


def top_level_python_files(directory: Path) -> list[Path]:
    return sorted(directory.glob("*.py"))


def scan_complexity_noqa_in_files(py_files: list[Path]) -> dict[str, Any]:
    total_rule_count = 0
    annotated_functions_count = 0
    records: list[dict[str, Any]] = []

    for py_file in py_files:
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


def scan_complexity_noqa(src_dir: Path | str) -> dict[str, Any]:
    return scan_complexity_noqa_in_files(sorted(Path(src_dir).rglob("*.py")))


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
    assert current_count == baseline_count, (
        f"Complexity # noqa count fell below baseline: current={current_count} < baseline={baseline_count}. "
        "Lower BASELINE_COMPLEXITY_NOQA_COUNT, BASELINE_ANNOTATED_FUNCTIONS_COUNT and BASELINE_SNAPSHOT "
        "to the measured state in the same change; the baseline is never raised again."
    )
    if annotated_functions is not None:
        assert annotated_functions <= baseline_functions, (
            f"Annotated functions count exceeded: current={annotated_functions} > baseline={baseline_functions}. "
            "Please refactor rather than annotating new functions."
        )
        assert annotated_functions == baseline_functions, (
            f"Annotated functions count fell below baseline: current={annotated_functions} < "
            f"baseline={baseline_functions}. Lower BASELINE_ANNOTATED_FUNCTIONS_COUNT and BASELINE_SNAPSHOT "
            "to the measured state in the same change; the baseline is never raised again."
        )


def assert_complexity_identity_baseline(
    current: Counter[tuple[str, tuple[str, ...]]], baseline: Counter[tuple[str, tuple[str, ...]]]
) -> None:
    new_entries = current - baseline
    assert not new_entries, (
        "Complexity # noqa annotations not present in the frozen baseline snapshot: "
        f"{sorted(new_entries.elements())}. Adding or relocating complexity suppressions is "
        "forbidden even when another suppression was removed. Refactor the function instead."
    )
    retired_entries = baseline - current
    assert not retired_entries, (
        "Frozen baseline snapshot entries with no matching complexity # noqa annotation: "
        f"{sorted(retired_entries.elements())}. Remove them from BASELINE_SNAPSHOT and lower the baseline "
        "counts in the same change; the baseline is never raised again."
    )


def assert_top_level_scripts_carry_no_complexity_noqa(scripts_dir: Path) -> None:
    scan_result = scan_complexity_noqa_in_files(top_level_python_files(scripts_dir))
    annotated = [f"{record['file']}:{record['line']} -> {record['rules']}" for record in scan_result["records"]]
    try:
        assert_complexity_baseline(
            current_count=scan_result["total_rule_count"],
            baseline_count=BASELINE_SCRIPTS_COMPLEXITY_NOQA_COUNT,
            annotated_functions=scan_result["annotated_functions_count"],
            baseline_functions=BASELINE_SCRIPTS_COMPLEXITY_NOQA_COUNT,
        )
    except AssertionError as failure:
        raise AssertionError(f"{failure}\nComplexity # noqa in top-level scripts: {annotated}") from failure


def complexity_rules_outside_def_line(line: str) -> list[str]:
    match = NOQA_DIRECTIVE_PATTERN.search(line)
    if DEF_LINE_PATTERN.match(line) or not match or not match.group(1):
        return []
    return [r.strip() for r in match.group(1).split(",") if r.strip() in COMPLEXITY_RULES]


def complexity_noqa_outside_def_lines(py_files: list[Path]) -> list[str]:
    violations: list[str] = []
    for py_file in py_files:
        with open(py_file, encoding="utf-8") as f:
            for line_no, line in enumerate(f, start=1):
                if found_rules := complexity_rules_outside_def_line(line):
                    violations.append(f"{py_file}:{line_no} -> {found_rules}")
    return violations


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


def test_top_level_scripts_carry_no_complexity_noqa():
    assert SCRIPTS_DIR.is_dir(), f"Scripts directory not found: {SCRIPTS_DIR}"
    assert_top_level_scripts_carry_no_complexity_noqa(SCRIPTS_DIR)


def test_complexity_noqa_identity_baseline():
    assert SRC_DIR.is_dir(), f"Source directory not found: {SRC_DIR}"
    scan_result = scan_complexity_noqa(SRC_DIR)

    current: Counter[tuple[str, tuple[str, ...]]] = Counter(
        (Path(record["file"]).relative_to(SRC_DIR).as_posix(), tuple(record["rules"]))
        for record in scan_result["records"]
    )
    assert_complexity_identity_baseline(current, Counter(BASELINE_SNAPSHOT))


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


# why: the scan matches raw line text, so complexity-rule noqa text must stay out of string literals in src and scripts
def test_no_complexity_noqa_outside_def_lines():
    gated_files = [*sorted(SRC_DIR.rglob("*.py")), *top_level_python_files(SCRIPTS_DIR)]
    violations = complexity_noqa_outside_def_lines(gated_files)

    assert not violations, f"Found complexity # noqa directives outside function definitions: {violations}"


MAX_FUNCTION_COMPLEXITY: int = 15
MAX_FUNCTION_NESTING: int = 4

# why: empty frozen baseline so test_frozen_function_allowlist_only_shrinks rejects any future allowlist entry
ORIGINAL_FROZEN_FUNCTION_LIMITS: dict[tuple[str, str], tuple[int, int]] = {}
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


def scan_function_limits_in_files(py_files: list[Path], root: Path) -> list[tuple[str, str, int, int]]:
    records: list[tuple[str, str, int, int]] = []
    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        rel = py_file.relative_to(root).as_posix()
        for qualname, func in iter_qualified_functions(tree):
            records.append((rel, qualname, function_complexity(func), function_nesting_depth(func)))
    return records


def scan_function_limits(src_dir: Path | str) -> list[tuple[str, str, int, int]]:
    root = Path(src_dir)
    return scan_function_limits_in_files(sorted(root.rglob("*.py")), root)


def scan_gated_function_limits(
    src_dir: Path = SRC_DIR, scripts_dir: Path = SCRIPTS_DIR
) -> list[tuple[str, str, int, int]]:
    script_records = scan_function_limits_in_files(top_level_python_files(scripts_dir), scripts_dir.parent)
    return scan_function_limits(src_dir) + script_records


def function_limit_offenders(records: list[tuple[str, str, int, int]]) -> list[str]:
    offenders: list[str] = []
    for rel, qualname, cc, depth in records:
        max_cc, max_depth = FROZEN_FUNCTION_LIMITS.get((rel, qualname), (MAX_FUNCTION_COMPLEXITY, MAX_FUNCTION_NESTING))
        if cc > max_cc or depth > max_depth:
            offenders.append(f"{rel}::{qualname} cc={cc} depth={depth} (limit cc<={max_cc} depth<={max_depth})")
    return offenders


def test_function_complexity_and_nesting_ratchet():
    assert SRC_DIR.is_dir(), f"Source directory not found: {SRC_DIR}"
    assert SCRIPTS_DIR.is_dir(), f"Scripts directory not found: {SCRIPTS_DIR}"
    records = scan_gated_function_limits()
    measured_functions = {(rel, qualname) for rel, qualname, _, _ in records}
    assert ("scripts/check_no_harness_references.py", "added_lines") in measured_functions
    offenders = function_limit_offenders(records)
    assert not offenders, "Functions exceeding complexity/nesting limits:\n" + "\n".join(offenders)


def test_frozen_function_allowlist_only_shrinks():
    extra_keys = set(FROZEN_FUNCTION_LIMITS) - set(ORIGINAL_FROZEN_FUNCTION_LIMITS)
    assert not extra_keys, f"Frozen function allowlist grew with new keys: {sorted(extra_keys)}"
    for key, (cc_limit, depth_limit) in FROZEN_FUNCTION_LIMITS.items():
        orig_cc, orig_depth = ORIGINAL_FROZEN_FUNCTION_LIMITS[key]
        assert cc_limit <= orig_cc and depth_limit <= orig_depth, (
            f"Frozen allowlist entry {key} grew from {(orig_cc, orig_depth)} to {(cc_limit, depth_limit)}"
        )
    measured = {(rel, qualname): (cc, depth) for rel, qualname, cc, depth in scan_gated_function_limits()}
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


@pytest.mark.parametrize(
    ("rule_offset", "function_offset", "message"),
    [
        (1, 0, "Complexity # noqa baseline exceeded"),
        (-1, 0, "Complexity # noqa count fell below baseline"),
        (0, 1, "Annotated functions count exceeded"),
        (0, -1, "Annotated functions count fell below baseline"),
    ],
)
def test_complexity_count_guard_fails_above_and_below_the_baseline(
    rule_offset: int, function_offset: int, message: str
) -> None:
    with pytest.raises(AssertionError, match=message):
        assert_complexity_baseline(
            current_count=BASELINE_COMPLEXITY_NOQA_COUNT + rule_offset,
            annotated_functions=BASELINE_ANNOTATED_FUNCTIONS_COUNT + function_offset,
        )


def test_complexity_count_guard_passes_at_the_exact_baseline() -> None:
    assert_complexity_baseline(BASELINE_COMPLEXITY_NOQA_COUNT)
    assert_complexity_baseline(BASELINE_COMPLEXITY_NOQA_COUNT, annotated_functions=BASELINE_ANNOTATED_FUNCTIONS_COUNT)


KEPT_ESCAPE = ("pkg/kept.py", ("PLR0913",))
RETIRED_ESCAPE = ("pkg/retired.py", ("PLR0915",))
ADDED_ESCAPE = ("pkg/added.py", ("C901",))
SYNTHETIC_BASELINE = (KEPT_ESCAPE, KEPT_ESCAPE, RETIRED_ESCAPE)


@pytest.mark.parametrize(
    ("measured", "message"),
    [
        ((*SYNTHETIC_BASELINE, ADDED_ESCAPE), "not present in the frozen baseline snapshot"),
        ((*SYNTHETIC_BASELINE, KEPT_ESCAPE), "not present in the frozen baseline snapshot"),
        ((KEPT_ESCAPE, KEPT_ESCAPE), "no matching complexity # noqa annotation"),
        ((KEPT_ESCAPE, RETIRED_ESCAPE), "no matching complexity # noqa annotation"),
        ((KEPT_ESCAPE, KEPT_ESCAPE, ADDED_ESCAPE), "not present in the frozen baseline snapshot"),
    ],
    ids=["extra entry", "extra duplicate", "missing entry", "missing duplicate", "one-in-one-out swap"],
)
def test_complexity_identity_guard_fails_on_any_difference_from_the_snapshot(
    measured: tuple[tuple[str, tuple[str, ...]], ...], message: str
) -> None:
    with pytest.raises(AssertionError, match=message):
        assert_complexity_identity_baseline(Counter(measured), Counter(SYNTHETIC_BASELINE))


def test_complexity_identity_guard_passes_on_equal_multisets() -> None:
    assert_complexity_identity_baseline(Counter(reversed(SYNTHETIC_BASELINE)), Counter(SYNTHETIC_BASELINE))


ANNOTATED_SCRIPT = "def crowded(a, b):  # noqa: PLR0913\n    return a\n\n\nLIMIT = 1  # noqa: C901\n"
DEEP_SCRIPT = textwrap.dedent(
    """
    def shallow():
        return 1


    def deep(rows):
        for row in rows:
            for cell in row:
                if cell:
                    with cell:
                        while cell:
                            break
    """
)


def _write_top_level_and_nested_script(scripts_dir: Path, name: str, source: str) -> Path:
    (scripts_dir / "nested").mkdir(parents=True)
    (scripts_dir / "nested" / name).write_text(source, encoding="utf-8")
    (scripts_dir / name).write_text(source, encoding="utf-8")
    return scripts_dir / name


def test_scripts_noqa_guard_fails_on_a_top_level_script_and_skips_subdirectories(tmp_path: Path) -> None:
    top_level_script = _write_top_level_and_nested_script(tmp_path / "scripts", "annotated.py", ANNOTATED_SCRIPT)

    top_level_files = top_level_python_files(tmp_path / "scripts")
    assert top_level_files == [top_level_script]
    scan_result = scan_complexity_noqa_in_files(top_level_files)
    assert (scan_result["total_rule_count"], scan_result["annotated_functions_count"]) == (1, 1)
    assert complexity_noqa_outside_def_lines(top_level_files) == [f"{top_level_script}:5 -> ['C901']"]
    with pytest.raises(AssertionError, match="Complexity # noqa baseline exceeded") as failure:
        assert_top_level_scripts_carry_no_complexity_noqa(tmp_path / "scripts")
    assert f"{top_level_script}:1 -> ['PLR0913']" in str(failure.value)
    assert str(tmp_path / "scripts" / "nested") not in str(failure.value)


def test_function_limits_cover_top_level_scripts_and_skip_subdirectories(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    _write_top_level_and_nested_script(tmp_path / "scripts", "deep.py", DEEP_SCRIPT)

    records = scan_gated_function_limits(tmp_path / "src", tmp_path / "scripts")

    assert records == [("scripts/deep.py", "shallow", 1, 0), ("scripts/deep.py", "deep", 6, 5)]
    assert function_limit_offenders(records) == ["scripts/deep.py::deep cc=6 depth=5 (limit cc<=15 depth<=4)"]
