from __future__ import annotations

from tests.test_import_cycle_ratchet import (
    PACKAGE_DIR,
    collect_node_import_sites,
    cycle_edge_counts,
)


def test_flow_and_flow_guard_have_no_cycle_edge() -> None:
    sites = collect_node_import_sites(PACKAGE_DIR)
    counts = {edge: len(edge_sites) for edge, edge_sites in sites.items()}
    cycle_edges = cycle_edge_counts(counts)
    assert ("flow", "flow_guard") not in cycle_edges
    assert ("flow_guard", "flow") not in cycle_edges
    assert ("flow_guard", "flow") not in sites
