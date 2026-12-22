from __future__ import annotations

from sandbox_executor.ref_names import INTENT_SUFFIX


def lineage_root(branch: str) -> str:
    intent_segment, _separator, _below_intent = branch.partition("/")
    root, _separator, _child_suffix = intent_segment.partition("--")
    return root


def execution_id_of(branch: str) -> str:
    _plan_prefix, _separator, leaf = branch.removesuffix(INTENT_SUFFIX).rpartition("/")
    return leaf
