from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sandbox_executor.plan_paths import bare_branch

LEDGER_DIR_REL = "holon-knowledge/ledger"
PENDING_DIR_REL = f"{LEDGER_DIR_REL}/pending"
LEDGER_NAMES = ("intents.jsonl", "plans.jsonl", "executions.jsonl")
UNSCOPED_ROOT = "_unscoped"
FRAGMENT_SUFFIX = ".jsonl"

_ROOT_BRANCH_KEYS = ("branch", "intent_branch", "plan_branch", "parent_branch")
_CHILD_SUFFIX = re.compile(r"--\d+-.*$")


def ledger_name_of(path: str) -> str | None:
    name = os.path.basename(path)
    parent = os.path.dirname(os.path.normpath(path)).replace(os.sep, "/")
    if name not in LEDGER_NAMES:
        return None
    return name if parent == LEDGER_DIR_REL or parent.endswith(f"/{LEDGER_DIR_REL}") else None


def pending_rel_dir(ledger_name: str) -> str:
    return f"{PENDING_DIR_REL}/{ledger_name.removesuffix(FRAGMENT_SUFFIX)}"


def iter_fragment_files(canonical_path: str) -> list[str]:
    if ledger_name_of(canonical_path) is None:
        return []
    layout = LedgerFragmentLayout.of(canonical_path)
    try:
        names = os.listdir(layout.pending_dir)
    except OSError:
        return []
    paths = (os.path.join(layout.pending_dir, name) for name in sorted(names))
    return [path for path in paths if layout.holds_fragment(path) and os.path.isfile(path)]


def root_intent_id(row: Mapping[str, Any]) -> str:
    for key in _ROOT_BRANCH_KEYS:
        value = row.get(key)
        if not isinstance(value, str):
            continue
        segment = bare_branch(value).split("/", 1)[0]
        root = _CHILD_SUFFIX.sub("", segment)
        if root:
            return root
    return UNSCOPED_ROOT


@dataclass(frozen=True)
class LedgerFragmentLayout:
    canonical_path: str
    stem: str
    pending_dir: str

    @classmethod
    def of(cls, canonical_path: str) -> LedgerFragmentLayout:
        ledger_dir, ledger_name = os.path.split(canonical_path)
        stem = ledger_name.removesuffix(FRAGMENT_SUFFIX)
        return cls(canonical_path, stem, os.path.join(ledger_dir, "pending", stem))

    def holds_fragment(self, path: str) -> bool:
        return os.path.dirname(path) == self.pending_dir and path.endswith(FRAGMENT_SUFFIX)

    def fragment_path(self, row: Mapping[str, Any] | None, fallback_root: str | None = None) -> str:
        root = UNSCOPED_ROOT if row is None else root_intent_id(row)
        # why: an unparseable line stays unscoped and never takes the checked-out branch's root
        if row is not None and fallback_root and root == UNSCOPED_ROOT:
            root = fallback_root
        return os.path.join(self.pending_dir, f"{root}{FRAGMENT_SUFFIX}")


REPO_LEDGER_LAYOUTS = tuple(LedgerFragmentLayout.of(f"{LEDGER_DIR_REL}/{name}") for name in LEDGER_NAMES)
PENDING_EXCLUDE_PATHSPEC = f":(exclude){PENDING_DIR_REL}"


def ledger_commit_paths(repo_dir: str, *ledger_names: str) -> list[str]:
    paths: list[str] = []
    for name in ledger_names or LEDGER_NAMES:
        for rel in (f"{LEDGER_DIR_REL}/{name}", pending_rel_dir(name)):
            if rel not in paths and os.path.exists(os.path.join(repo_dir, rel)):
                paths.append(rel)
    return paths


def is_ledger_commit_path(path: str) -> bool:
    return path in {f"{LEDGER_DIR_REL}/{name}" for name in LEDGER_NAMES} or path.startswith(f"{PENDING_DIR_REL}/")
