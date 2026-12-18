from __future__ import annotations

from copy import deepcopy

from tests.test_import_cycle import PACKAGE_DIR, import_cycle_components, is_within, module_import_graph

MAX_ANCESTOR_MODULE_IMPORT_CYCLES = 2
ANCESTOR_CYCLE_FREE_PACKAGES = ("sandbox_executor.launcher",)


def _module_parts_prefixes(module: str) -> list[str]:
    parts = module.split(".")
    return [".".join(parts[:index]) for index in range(1, len(parts))]


def _ancestor_edges_from(name: str, target: str, graph: dict[str, set[str]]) -> set[str]:
    return {
        ancestor
        for ancestor in _module_parts_prefixes(target)
        if ancestor in graph and ancestor != name and not is_within(name, ancestor)
    }


def with_ancestor_edges(graph: dict[str, set[str]]) -> dict[str, set[str]]:
    return {
        name: set(targets) | {ancestor for target in targets for ancestor in _ancestor_edges_from(name, target, graph)}
        for name, targets in graph.items()
    }


def _ancestor_component_listing(components: list[list[str]]) -> str:
    return "\n".join(", ".join(component) for component in components)


def _tangled_ancestor_modules(components: list[list[str]]) -> list[str]:
    return [
        module
        for component in components
        for module in component
        if any(is_within(module, package) for package in ANCESTOR_CYCLE_FREE_PACKAGES)
    ]


def test_ancestor_edge_added_for_submodule_import_from_outside_the_package() -> None:
    graph = {"pkg.sub": set(), "pkg.sub.leaf": set(), "pkg.user": {"pkg.sub.leaf"}}
    result = with_ancestor_edges(graph)
    assert result["pkg.user"] == {"pkg.sub.leaf", "pkg.sub"}


def test_no_ancestor_edge_for_importer_inside_the_package() -> None:
    graph = {"pkg.sub": set(), "pkg.sub.leaf": set(), "pkg.sub.peer": {"pkg.sub.leaf"}}
    assert with_ancestor_edges(graph) == graph


def test_ancestor_edges_ignore_ancestors_that_are_not_modules() -> None:
    graph = {"pkg": set(), "pkg.sub": set(), "pkg.user": set(), "alt": set(), "pkg.user2": {"alt.a.b.leaf"}}
    result = with_ancestor_edges(graph)
    assert result["pkg.user2"] == {"alt.a.b.leaf", "alt"}


def test_input_graph_is_not_mutated() -> None:
    graph = {"pkg.sub": set(), "pkg.sub.leaf": set(), "pkg.user": {"pkg.sub.leaf"}}
    snapshot = deepcopy(graph)
    result = with_ancestor_edges(graph)
    assert graph == snapshot
    assert all(result[name] is not graph[name] for name in graph)


def test_synthetic_init_mediated_cycle_is_invisible_to_the_plain_graph_and_caught_with_ancestors() -> None:
    graph = {"pkg.sub": {"pkg.a"}, "pkg.a": {"pkg.sub.leaf"}, "pkg.sub.leaf": set()}
    assert import_cycle_components(graph) == []
    assert import_cycle_components(with_ancestor_edges(graph)) == [["pkg.a", "pkg.sub"]]


def test_ancestor_aware_import_cycles_are_ratcheted() -> None:
    components = import_cycle_components(with_ancestor_edges(module_import_graph(PACKAGE_DIR)))
    listing = _ancestor_component_listing(components)
    assert len(components) <= MAX_ANCESTOR_MODULE_IMPORT_CYCLES, f"ancestor-aware import cycles:\n{listing}"
    tangled = _tangled_ancestor_modules(components)
    assert tangled == [], f"launcher modules sit in an ancestor-aware import cycle:\n{listing}"
