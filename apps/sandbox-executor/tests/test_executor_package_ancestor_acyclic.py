from __future__ import annotations

import ast

from tests.test_import_cycle import (
    PACKAGE_DIR,
    import_cycle_components,
    module_import_graph,
)

EXECUTOR_PACKAGE = "sandbox_executor.entrypoint.executor"
HELPER_IMPORTERS = ("entrypoint/planner_run.py", "entrypoint/test_failure_loop.py")


def test_executor_package_is_not_in_an_ancestor_aware_cycle() -> None:
    components = import_cycle_components(module_import_graph(PACKAGE_DIR))
    listing = "\n".join(", ".join(component) for component in components)
    offenders = [
        module for component in components for module in component if f"{module}.".startswith(f"{EXECUTOR_PACKAGE}.")
    ]
    assert offenders == [], f"executor package modules sit in an ancestor-aware import cycle:\n{listing}"


def _executor_package_import_lines(source: str) -> list[int]:
    return [
        node.lineno
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ImportFrom)
        and node.module is not None
        and f"{node.module}.".startswith(f"{EXECUTOR_PACKAGE}.")
    ]


def test_helper_importers_do_not_name_the_executor_package() -> None:
    for importer in HELPER_IMPORTERS:
        source = (PACKAGE_DIR / importer).read_text(encoding="utf-8")
        assert _executor_package_import_lines(source) == [], f"{importer} imports from {EXECUTOR_PACKAGE}"
