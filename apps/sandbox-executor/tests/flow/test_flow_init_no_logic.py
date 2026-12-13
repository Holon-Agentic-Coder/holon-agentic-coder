from __future__ import annotations

import ast
import importlib
import subprocess
import sys
from pathlib import Path

import pytest
import sandbox_executor.flow as flow
from sandbox_executor.flow.lazy_exports import LAZY_EXPORTS

FLOW_PACKAGE_DIR = Path(flow.__file__).resolve().parent
SRC_DIR = Path(__file__).resolve().parents[2] / "src"
INIT_SOURCE = (FLOW_PACKAGE_DIR / "__init__.py").read_text(encoding="utf-8")
LAZY_NAME = "check_admission"
OWNER_MODULE = "sandbox_executor.flow.admission"


def is_allowed_init_statement(node: ast.stmt) -> bool:
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return True
    if isinstance(node, ast.Assign):
        return len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "__all__"
    return False


def forbidden_init_statements(source: str) -> list[str]:
    tree = ast.parse(source)
    return [f"line {node.lineno}: {type(node).__name__}" for node in tree.body if not is_allowed_init_statement(node)]


def test_every_flow_init_module_contains_only_imports_and_all() -> None:
    violations: dict[str, list[str]] = {}
    for init_path in sorted(FLOW_PACKAGE_DIR.rglob("__init__.py")):
        rel = init_path.relative_to(FLOW_PACKAGE_DIR).as_posix()
        found = forbidden_init_statements(init_path.read_text(encoding="utf-8"))
        if found:
            violations[rel] = found
    assert violations == {}


def test_flow_init_source_has_no_importlib_and_no_noqa() -> None:
    assert "importlib" not in INIT_SOURCE
    assert "noqa" not in INIT_SOURCE


def test_flow_all_covers_eager_bindings_and_every_lazy_export() -> None:
    lazy_names = {name for names in LAZY_EXPORTS.values() for name in names}
    assert isinstance(flow.__all__, list)
    assert {"admission_lock", "worktree_checkpoints", *lazy_names} <= set(flow.__all__)


def test_lazy_lookup_returns_the_object_defined_by_the_owner_module() -> None:
    owner = importlib.import_module(OWNER_MODULE)
    assert getattr(flow, LAZY_NAME) is getattr(owner, LAZY_NAME)


def test_owner_module_patch_is_visible_through_the_package_attribute(monkeypatch) -> None:
    owner = importlib.import_module(OWNER_MODULE)

    class Sentinel:
        pass

    monkeypatch.setattr(owner, LAZY_NAME, Sentinel)
    assert flow.check_admission is Sentinel


def test_dir_of_the_package_lists_eager_and_lazy_names() -> None:
    listing = dir(flow)
    assert "admission_lock" in listing
    assert LAZY_NAME in listing


def lookup_missing_export() -> object:
    return flow.no_such_flow_export


def test_missing_name_raises_attribute_error_naming_the_package() -> None:
    with pytest.raises(AttributeError) as raised:
        lookup_missing_export()
    assert str(raised.value) == "module 'sandbox_executor.flow' has no attribute 'no_such_flow_export'"


def test_importing_the_flow_package_leaves_heavy_submodules_unloaded() -> None:
    probe = (
        "import sys\n"
        "import sandbox_executor.flow\n"
        "print('pipeline_loaded' if 'sandbox_executor.flow.pipeline' in sys.modules else 'clean')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=SRC_DIR,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    assert result.stdout.strip() == "clean"
