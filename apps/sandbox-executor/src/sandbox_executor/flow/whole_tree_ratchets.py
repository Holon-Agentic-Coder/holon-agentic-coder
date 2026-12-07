from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sandbox_executor.flow.base_files import _resolve_base_ref
from sandbox_executor.flow.in_flight import AdmissionUnavailable, GitRunner, command_failure, host_git
from sandbox_executor.touch_set import TouchSet, TouchSetEntry, code_paths, entry_matches, normalise_touch_path
from sandbox_executor.touch_set_overlap import expand_entry

WHOLE_TREE_RATCHETS_CONFIG = "holon-config/hygiene/whole_tree_ratchets.json"


def _parse_entries(data: dict[str, Any], key: str) -> tuple[TouchSetEntry, ...] | AdmissionUnavailable:
    raw_items = data.get(key)
    if not isinstance(raw_items, list) or not all(isinstance(item, str) and item.strip() for item in raw_items):
        return AdmissionUnavailable(f"{WHOLE_TREE_RATCHETS_CONFIG} field {key!r} must be a list of non-empty strings")
    entries: list[TouchSetEntry] = []
    seen: set[str] = set()
    for item in raw_items:
        path = normalise_touch_path(item)
        if not path or path in seen:
            continue
        seen.add(path)
        entries.append(TouchSetEntry(path))
    return tuple(entries)


def parse_whole_tree_ratchets(raw: str) -> WholeTreeRatchets | AdmissionUnavailable:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        return AdmissionUnavailable(f"{WHOLE_TREE_RATCHETS_CONFIG} is not valid JSON: {exc.msg}")
    if not isinstance(data, dict):
        return AdmissionUnavailable(f"{WHOLE_TREE_RATCHETS_CONFIG} must contain a JSON object")
    scan_roots = _parse_entries(data, "scan_roots")
    if isinstance(scan_roots, AdmissionUnavailable):
        return scan_roots
    ratchet_paths = _parse_entries(data, "ratchet_paths")
    if isinstance(ratchet_paths, AdmissionUnavailable):
        return ratchet_paths
    return WholeTreeRatchets(ratchet_paths=ratchet_paths, scan_roots=scan_roots)


def _read_config_from_base(repo_dir: str, base_branch: str, git: GitRunner) -> str | AdmissionUnavailable:
    ref = _resolve_base_ref(repo_dir, base_branch, git)
    if ref is None:
        return AdmissionUnavailable(f"the base branch {base_branch} could not be resolved")
    result = git(["show", f"{ref}:{WHOLE_TREE_RATCHETS_CONFIG}"], repo_dir)
    if result.returncode != 0:
        return command_failure(f"git show {ref}:{WHOLE_TREE_RATCHETS_CONFIG}", result)
    return result.stdout or ""


def load_whole_tree_ratchets(
    repo_dir: str,
    base_branch: str,
    base_files: frozenset[str],
    run_git: GitRunner | None = None,
) -> WholeTreeRatchets | AdmissionUnavailable:
    if WHOLE_TREE_RATCHETS_CONFIG in base_files:
        raw = _read_config_from_base(repo_dir, base_branch, run_git or host_git)
        return raw if isinstance(raw, AdmissionUnavailable) else parse_whole_tree_ratchets(raw)
    config_file = Path(repo_dir) / WHOLE_TREE_RATCHETS_CONFIG
    if not config_file.is_file():
        return WholeTreeRatchets()
    try:
        raw_text = config_file.read_text(encoding="utf-8")
    except OSError as exc:
        return AdmissionUnavailable(f"failed to read {WHOLE_TREE_RATCHETS_CONFIG}: {exc}")
    return parse_whole_tree_ratchets(raw_text)


def _matching_changed_paths(changed_files: Iterable[str], entries: tuple[TouchSetEntry, ...]) -> list[str]:
    paths = code_paths(list(changed_files))
    return sorted(path for path in paths if any(entry_matches(entry, path) for entry in entries))


def _declared_ratchet_matches(
    touch_set: TouchSet, base_files: frozenset[str], ratchets: tuple[TouchSetEntry, ...]
) -> list[str]:
    matched = {
        path
        for entry in touch_set.entries
        for path in expand_entry(entry, base_files)
        if any(entry_matches(ratchet, path) for ratchet in ratchets)
    }
    matched.update(
        ratchet.path for ratchet in ratchets if any(entry_matches(entry, ratchet.path) for entry in touch_set.entries)
    )
    return sorted(matched)


def _entry_touches_scan_root(entry: TouchSetEntry, root: TouchSetEntry, base_files: frozenset[str]) -> bool:
    if entry_matches(root, entry.path) or entry_matches(entry, root.path):
        return True
    return any(entry_matches(root, path) for path in expand_entry(entry, base_files))


def _declared_scan_root_matches(
    touch_set: TouchSet, base_files: frozenset[str], scan_roots: tuple[TouchSetEntry, ...]
) -> list[str]:
    return sorted(
        {
            entry.path
            for entry in touch_set.entries
            if any(_entry_touches_scan_root(entry, root, base_files) for root in scan_roots)
        }
    )


def _symmetric_parts(
    own_ratchets: list[str],
    own_guarded: list[str],
    other_ratchets: list[str],
    other_guarded: list[str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    ratchets: set[str] = set()
    guarded: set[str] = set()
    if own_ratchets and other_guarded:
        ratchets.update(own_ratchets)
        guarded.update(other_guarded)
    if other_ratchets and own_guarded:
        ratchets.update(other_ratchets)
        guarded.update(own_guarded)
    return tuple(sorted(ratchets)), tuple(sorted(guarded - ratchets))


def _symmetric_overlap(
    own_ratchets: list[str],
    own_guarded: list[str],
    other_ratchets: list[str],
    other_guarded: list[str],
) -> list[str]:
    ratchets, guarded = _symmetric_parts(own_ratchets, own_guarded, other_ratchets, other_guarded)
    return sorted({*ratchets, *guarded})


@dataclass(frozen=True)
class WholeTreeRatchets:
    ratchet_paths: tuple[TouchSetEntry, ...] = ()
    scan_roots: tuple[TouchSetEntry, ...] = ()
    config_path: str = WHOLE_TREE_RATCHETS_CONFIG

    @property
    def active(self) -> bool:
        return bool(self.scan_roots)

    @property
    def effective_ratchets(self) -> tuple[TouchSetEntry, ...]:
        config_entry = TouchSetEntry(normalise_touch_path(self.config_path))
        if any(entry.path == config_entry.path for entry in self.ratchet_paths):
            return self.ratchet_paths
        return (*self.ratchet_paths, config_entry)

    def declared_overlap_parts(
        self, own: TouchSet, other: TouchSet, base_files: frozenset[str]
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        if not self.active:
            return (), ()
        ratchets = self.effective_ratchets
        return _symmetric_parts(
            _declared_ratchet_matches(own, base_files, ratchets),
            _declared_scan_root_matches(own, base_files, self.scan_roots),
            _declared_ratchet_matches(other, base_files, ratchets),
            _declared_scan_root_matches(other, base_files, self.scan_roots),
        )

    def declared_overlap(self, own: TouchSet, other: TouchSet, base_files: frozenset[str]) -> list[str]:
        ratchets, guarded = self.declared_overlap_parts(own, other, base_files)
        return sorted({*ratchets, *guarded})

    def changed_files_overlap_parts(
        self, own: TouchSet, changed_files: Iterable[str], base_files: frozenset[str]
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        if not self.active:
            return (), ()
        ratchets = self.effective_ratchets
        changed = list(changed_files)
        return _symmetric_parts(
            _declared_ratchet_matches(own, base_files, ratchets),
            _declared_scan_root_matches(own, base_files, self.scan_roots),
            _matching_changed_paths(changed, ratchets),
            _matching_changed_paths(changed, self.scan_roots),
        )

    def changed_files_overlap(
        self, own: TouchSet, changed_files: Iterable[str], base_files: frozenset[str]
    ) -> list[str]:
        ratchets, guarded = self.changed_files_overlap_parts(own, changed_files, base_files)
        return sorted({*ratchets, *guarded})
