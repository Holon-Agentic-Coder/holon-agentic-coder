from __future__ import annotations

import ast
from pathlib import Path

from sandbox_executor.entrypoint.executor.impacted_tests import (
    DEFAULT_IMPACTED_TEST_CAP,
    FULL_SUITE_COMMAND,
    ImpactedTestSelection,
    impacted_test_files,
    resolve_impacted_tests,
    touch_set_from_plan,
)

PLAN_WITH_TOUCH_SET = """# Plan for I-456/_

## Goal

Do the thing.

## Touch Set

- `apps/sandbox-executor/src/sandbox_executor/entrypoint/executor_test_run.py`
- `apps/sandbox-executor/tests/test_executor_outcome.py`

## Justification

Because.
"""


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_touch_set_from_plan_lists_only_the_touch_set_section() -> None:
    assert touch_set_from_plan(PLAN_WITH_TOUCH_SET) == [
        "apps/sandbox-executor/src/sandbox_executor/entrypoint/executor_test_run.py",
        "apps/sandbox-executor/tests/test_executor_outcome.py",
    ]
    assert touch_set_from_plan("# Plan\n\n## Goal\n\nNothing here.\n") == []


def test_direct_touch_set_tests_are_resolved_and_sorted(tmp_path: Path) -> None:
    _write(tmp_path / "tests" / "test_b.py", "def test_b(): assert True\n")
    _write(tmp_path / "tests" / "test_a.py", "def test_a(): assert True\n")

    files = impacted_test_files(str(tmp_path), ["tests/test_b.py", "tests/test_a.py"])

    assert files == ["tests/test_a.py", "tests/test_b.py"]


def test_non_python_touch_set_paths_are_never_direct_hits(tmp_path: Path) -> None:
    _write(tmp_path / "tests" / "notes.md", "# notes\n")

    assert impacted_test_files(str(tmp_path), ["tests/notes.md", "README.md"]) == []


def test_import_discovery_covers_plain_and_from_imports(tmp_path: Path) -> None:
    _write(tmp_path / "pkg" / "mod.py", "VALUE = 1\n")
    _write(tmp_path / "tests" / "test_plain.py", "import pkg.mod\n")
    _write(tmp_path / "tests" / "test_from.py", "from pkg.mod import VALUE\n")
    _write(tmp_path / "tests" / "test_other.py", "import json\n")

    files = impacted_test_files(str(tmp_path), ["pkg/mod.py"])

    assert files == ["tests/test_from.py", "tests/test_plain.py"]


def test_import_discovery_matches_dotted_package_imports(tmp_path: Path) -> None:
    _write(tmp_path / "apps" / "x" / "src" / "sandbox_executor" / "entrypoint" / "thing.py", "X = 1\n")
    _write(tmp_path / "tests" / "test_deep.py", "from sandbox_executor.entrypoint.thing import X\n")

    assert impacted_test_files(str(tmp_path), ["apps/x/src/sandbox_executor/entrypoint/thing.py"]) == [
        "tests/test_deep.py"
    ]


def test_non_python_candidates_are_skipped_without_parsing(tmp_path: Path) -> None:
    _write(tmp_path / "pkg" / "mod.py", "VALUE = 1\n")
    _write(tmp_path / "tests" / "helper.py", "VALUE = 2\n")
    _write(tmp_path / "tests" / "test_data.txt", "import pkg.mod\n")
    _write(tmp_path / "tests" / "test_reads.py", "from pkg.mod import VALUE\n")

    assert impacted_test_files(str(tmp_path), ["pkg/mod.py"]) == ["tests/test_reads.py"]


def test_syntax_error_in_a_candidate_is_skipped(tmp_path: Path) -> None:
    _write(tmp_path / "pkg" / "mod.py", "VALUE = 1\n")
    _write(tmp_path / "tests" / "test_broken.py", "def test(:\n    ???\n")
    _write(tmp_path / "tests" / "test_reads.py", "import pkg.mod\n")

    assert impacted_test_files(str(tmp_path), ["pkg/mod.py"]) == ["tests/test_reads.py"]


def test_cap_overflow_falls_back_to_the_full_suite(tmp_path: Path) -> None:
    _write(tmp_path / "pkg" / "mod.py", "VALUE = 1\n")
    _write(tmp_path / "tests" / "test_one.py", "import pkg.mod\n")
    _write(tmp_path / "tests" / "test_two.py", "import pkg.mod\n")

    files = impacted_test_files(str(tmp_path), ["pkg/mod.py"], cap=1)

    assert files == []
    selection = resolve_impacted_tests(str(tmp_path), ["pkg/mod.py"], cap=1)
    assert selection == ImpactedTestSelection((), FULL_SUITE_COMMAND)
    assert " ".join(selection.command) == "uv run task test"


def test_resolve_returns_sorted_files_and_a_targeted_pytest_command(tmp_path: Path) -> None:
    _write(tmp_path / "pkg" / "mod.py", "VALUE = 1\n")
    _write(tmp_path / "tests" / "test_reads.py", "import pkg.mod\n")

    selection = resolve_impacted_tests(str(tmp_path), ["pkg/mod.py"])

    assert selection.files == ("tests/test_reads.py",)
    assert selection.command == ("uv", "run", "pytest", "tests/test_reads.py")
    assert not selection.runs_full_suite


def test_no_impacted_tests_falls_back_to_the_full_suite_command(tmp_path: Path) -> None:
    _write(tmp_path / "tests" / "test_unrelated.py", "import json\n")

    selection = resolve_impacted_tests(str(tmp_path), ["pkg/other.py"])

    assert selection.runs_full_suite
    assert selection.files == ()
    assert selection.command == FULL_SUITE_COMMAND


def test_missing_direct_hit_test_files_are_ignored(tmp_path: Path) -> None:
    assert impacted_test_files(str(tmp_path), ["tests/test_gone.py"]) == []


def test_a_conftest_only_touch_set_falls_back_to_the_full_suite(tmp_path: Path) -> None:
    _write(tmp_path / "tests" / "conftest.py", "import pytest\n")
    _write(tmp_path / "tests" / "helpers.py", "VALUE = 1\n")

    selection = resolve_impacted_tests(str(tmp_path), ["tests/conftest.py", "tests/helpers.py"])

    assert selection.files == ()
    assert selection.runs_full_suite
    assert selection.command == FULL_SUITE_COMMAND


def test_a_test_module_next_to_a_conftest_is_still_a_direct_hit(tmp_path: Path) -> None:
    _write(tmp_path / "tests" / "conftest.py", "import pytest\n")
    _write(tmp_path / "tests" / "test_reads.py", "def test_reads(): assert True\n")

    assert impacted_test_files(str(tmp_path), ["tests/conftest.py", "tests/test_reads.py"]) == ["tests/test_reads.py"]


def test_from_import_of_a_module_name_matches_the_touched_file(tmp_path: Path) -> None:
    _write(tmp_path / "pkg" / "__init__.py", "")
    _write(tmp_path / "pkg" / "mod.py", "VALUE = 1\n")
    _write(tmp_path / "tests" / "test_alias.py", "from pkg import mod\n")

    assert impacted_test_files(str(tmp_path), ["pkg/mod.py"]) == ["tests/test_alias.py"]


def test_default_cap_is_exported_for_callers(tmp_path: Path) -> None:
    assert DEFAULT_IMPACTED_TEST_CAP == 100
    _write(tmp_path / "pkg" / "mod.py", "VALUE = 1\n")
    for number in range(DEFAULT_IMPACTED_TEST_CAP + 1):
        _write(tmp_path / "tests" / f"test_{number:03d}.py", "import pkg.mod\n")

    assert impacted_test_files(str(tmp_path), ["pkg/mod.py"]) == []


def _prompt_inputs(plan_content: str):
    from sandbox_executor.entrypoint.executor.prompt import ExecutionPromptInputs

    return ExecutionPromptInputs({"plan_id": "P-123"}, plan_content, {"intent_id": "I-456"})


def test_build_execution_prompt_appends_impacted_test_guidance(tmp_path: Path) -> None:
    from sandbox_executor.entrypoint.executor.prompt import build_execution_prompt

    _write(tmp_path / "pkg" / "mod.py", "VALUE = 1\n")
    _write(tmp_path / "tests" / "test_reads.py", "import pkg.mod\n")

    plan_content = PLAN_WITH_TOUCH_SET.replace(
        "apps/sandbox-executor/src/sandbox_executor/entrypoint/executor_test_run.py", "pkg/mod.py"
    ).replace("apps/sandbox-executor/tests/test_executor_outcome.py", "tests/test_reads.py")
    prompt = build_execution_prompt(str(tmp_path), "I-456/P-123/_", _prompt_inputs(plan_content), "E-1")

    assert "uv run pytest tests/test_reads.py" in prompt
    assert "uv run task test" in prompt
    assert "- tests/test_reads.py" in prompt


def test_build_execution_prompt_without_impacted_tests_keeps_the_prompt_unchanged(tmp_path: Path) -> None:
    import json

    from sandbox_executor.entrypoint.executor.prompt import build_execution_prompt

    plan = "# Plan\n\n## Goal\n\nNothing."
    prompt = build_execution_prompt(str(tmp_path), "I-456/P-123/_", _prompt_inputs(plan), "E-1")
    intent_json = json.dumps({"intent_id": "I-456"}, indent=2)

    assert "Impacted tests" not in prompt
    assert prompt == f"Execute plan I-456/P-123/_.\n\nPlan content:\n{plan}\n\nIntent data:\n{intent_json}"


ENTRYPOINT_DIR = Path(__file__).resolve().parent.parent / "src" / "sandbox_executor" / "entrypoint"
EXECUTOR_PACKAGE_MODULE = "sandbox_executor.entrypoint.executor"
EXECUTOR_TEST_RUN_MODULE = "sandbox_executor.entrypoint.executor_test_run"
LEAF_MODULE = "sandbox_executor.entrypoint.executor_impacted_tests"
REEXPORTED_SYMBOLS = (
    "DEFAULT_IMPACTED_TEST_CAP",
    "FULL_SUITE_COMMAND",
    "TARGETED_COMMAND_PREFIX",
    "TOUCH_SET_HEADING",
    "ImpactedTestSelection",
    "impacted_test_files",
    "resolve_impacted_tests",
    "touch_set_from_plan",
)


def _node_for_module(module_name: str) -> str | None:
    if module_name == EXECUTOR_TEST_RUN_MODULE:
        return "executor_test_run"
    if module_name == LEAF_MODULE:
        return "executor_impacted_tests"
    if module_name == EXECUTOR_PACKAGE_MODULE or module_name.startswith(f"{EXECUTOR_PACKAGE_MODULE}."):
        return "executor"
    return None


def _module_name_from_import(node: ast.AST) -> str | None:
    if isinstance(node, ast.Import):
        return node.names[0].name
    if isinstance(node, ast.ImportFrom):
        return node.module
    return None


def _source_node_for_file(path: Path) -> str | None:
    if path.parent.name == "executor":
        return "executor"
    return {"executor_test_run.py": "executor_test_run", "executor_impacted_tests.py": "executor_impacted_tests"}.get(
        path.name
    )


def _entrypoint_import_edges() -> set[tuple[str, str]]:
    edges: set[tuple[str, str]] = set()
    for path in sorted(ENTRYPOINT_DIR.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        source_node = _source_node_for_file(path)
        if source_node is None:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            imported_module = _module_name_from_import(node)
            target_node = _node_for_module(imported_module) if imported_module else None
            if target_node is not None and target_node != source_node:
                edges.add((source_node, target_node))
    return edges


def _reaches_target(edges: set[tuple[str, str]], start: str, target: str, seen: frozenset[str] = frozenset()) -> bool:
    return any(
        neighbour == target
        or _reaches_target(edges, neighbour, target, seen | {neighbour})
        for source, neighbour in edges
        if source == start and neighbour != start and neighbour not in seen
    )


def test_executor_package_and_executor_test_run_import_graph_has_no_cycle() -> None:
    edges = _entrypoint_import_edges()
    assert ("executor", "executor_test_run") in edges
    assert not _reaches_target(edges, "executor_test_run", "executor_test_run")
    assert not _reaches_target(edges, "executor", "executor")


def test_shim_reexports_are_the_same_objects_as_the_leaf_symbols() -> None:
    from sandbox_executor.entrypoint import executor_impacted_tests as leaf_module
    from sandbox_executor.entrypoint.executor import impacted_tests as shimmed_impacted_tests

    for symbol in REEXPORTED_SYMBOLS:
        assert getattr(shimmed_impacted_tests, symbol) is getattr(leaf_module, symbol)


def test_build_execution_prompt_placeholder_substitution_is_unchanged(tmp_path: Path) -> None:
    from sandbox_executor.entrypoint.executor.prompt import build_execution_prompt

    template_path = tmp_path / "holon-config" / "prompts"
    template_path.mkdir(parents=True)
    (template_path / "executor.template.md").write_text(
        "Repo {repo_dir}; plan {plan_id}; content:\n{plan_content}", encoding="utf-8"
    )

    prompt = build_execution_prompt(str(tmp_path), "I-456/P-123/_", _prompt_inputs("# Plan\n"), "E-1")

    assert prompt.startswith(f"Repo {tmp_path}; plan P-123; content:\n# Plan\n")
    assert "Impacted tests" not in prompt
