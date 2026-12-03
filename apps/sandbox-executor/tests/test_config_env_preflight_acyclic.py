from __future__ import annotations

import ast
import sys
from pathlib import Path

from sandbox_executor import config_env, config_env_keys, preflight

from tests.test_import_cycle_ratchet import (
    PACKAGE_DIR,
    collect_node_import_sites,
    cycle_edge_counts,
    strongly_connected_components,
)

_SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
_CONFIG_ENV_KEYS_FILE = _SRC_ROOT / "sandbox_executor" / "config_env_keys.py"
_CONFIG_ENV_FILE = _SRC_ROOT / "sandbox_executor" / "config_env.py"


def _resolve_import_from(node: ast.ImportFrom, package_parts: tuple[str, ...]) -> list[str]:
    if node.level > 0:
        pop_count = node.level - 1
        base_parts = package_parts[: len(package_parts) - pop_count] if pop_count > 0 else package_parts
        prefix = ".".join((*base_parts, node.module)) if node.module else ".".join(base_parts)
    else:
        prefix = node.module or ""

    targets: list[str] = []
    if prefix:
        targets.append(prefix)
    for alias in node.names:
        if alias.name != "*":
            targets.append(f"{prefix}.{alias.name}" if prefix else alias.name)
    return targets


def _extract_imported_modules(source: str, package_parts: tuple[str, ...]) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            modules.update(_resolve_import_from(node, package_parts))
    return modules


def _matches_prefix(module_name: str, prefix: str) -> bool:
    return module_name == prefix or module_name.startswith(f"{prefix}.")


def test_ast_helper_detects_absolute_relative_and_deferred_preflight_and_launcher_imports() -> None:
    package_parts = ("sandbox_executor",)
    preflight_cases = [
        "import sandbox_executor.preflight\n",
        "from sandbox_executor import preflight\n",
        "from sandbox_executor.preflight import DEFAULT_TIMEOUT_SECONDS\n",
        "from . import preflight\n",
        "from .preflight import SKIP_ENV_VAR\n",
        "def f():\n    import sandbox_executor.preflight\n",
        "def f():\n    from .preflight import TIMEOUT_ENV_VAR\n",
    ]
    for source in preflight_cases:
        imported = _extract_imported_modules(source, package_parts)
        assert any(_matches_prefix(target, "sandbox_executor.preflight") for target in imported), source

    launcher_cases = [
        "import sandbox_executor.launcher\n",
        "from sandbox_executor import launcher\n",
        "from sandbox_executor.launcher import container_env\n",
        "from . import launcher\n",
        "from .launcher.container_env import forwarded_env\n",
        "def f():\n    from sandbox_executor.launcher import mounts\n",
        "def f():\n    from .launcher import container_env\n",
    ]
    for source in launcher_cases:
        imported = _extract_imported_modules(source, package_parts)
        assert any(_matches_prefix(target, "sandbox_executor.launcher") for target in imported), source


def test_config_env_keys_has_zero_sandbox_executor_imports() -> None:
    source = _CONFIG_ENV_KEYS_FILE.read_text(encoding="utf-8")
    imported = _extract_imported_modules(source, ("sandbox_executor",))
    for target in imported:
        assert not _matches_prefix(target, "sandbox_executor"), f"Forbidden internal import: {target}"
        top_level = target.split(".", 1)[0]
        assert top_level in sys.stdlib_module_names or top_level == "__future__", f"Unexpected import: {target}"


def test_config_env_has_zero_preflight_or_launcher_imports() -> None:
    source = _CONFIG_ENV_FILE.read_text(encoding="utf-8")
    imported = _extract_imported_modules(source, ("sandbox_executor",))
    forbidden = [
        target
        for target in sorted(imported)
        if _matches_prefix(target, "sandbox_executor.preflight") or _matches_prefix(target, "sandbox_executor.launcher")
    ]
    assert forbidden == []


def test_config_env_preflight_launcher_scc_is_broken() -> None:
    sites = collect_node_import_sites(PACKAGE_DIR)
    counts = {edge: len(edge_sites) for edge, edge_sites in sites.items()}
    components = strongly_connected_components(counts)
    for node in ("config_env", "preflight", "launcher"):
        assert all(node not in component for component in components), f"{node} still in an SCC: {components}"
    actual_cycle_edges = cycle_edge_counts(counts)
    assert ("config_env", "preflight") not in actual_cycle_edges


def test_preflight_constants_parity_across_modules() -> None:
    assert preflight.DEFAULT_TIMEOUT_SECONDS == config_env_keys.PREFLIGHT_DEFAULT_TIMEOUT_SECONDS == 60.0
    assert preflight.TIMEOUT_ENV_VAR == config_env_keys.PREFLIGHT_TIMEOUT_ENV_VAR == "HOLON_PREFLIGHT_TIMEOUT"
    assert preflight.SKIP_ENV_VAR == config_env_keys.PREFLIGHT_SKIP_ENV_VAR == "HOLON_SKIP_PREFLIGHT"
    assert config_env.DEFAULTS[config_env_keys.PREFLIGHT_TIMEOUT_ENV_VAR] == "60"
    assert config_env_keys.PREFLIGHT_SKIP_ENV_VAR in config_env.RESERVED_KEYS
