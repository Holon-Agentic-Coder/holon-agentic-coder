from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import PurePosixPath

from sandbox_executor.flow.base_files import _resolve_base_ref, list_base_files
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.git_refs import _git_show_text
from sandbox_executor.flow.in_flight import AdmissionUnavailable, host_git
from sandbox_executor.touch_set import TouchSet, entry_matches, is_literal_entry, normalise_touch_path

_ENV_REGISTRY_NAME = "env_registry.py"
_ENV_REGISTRY_PREFIX = "env_registry_"
_ENV_VARS_DOC = "docs/environment_variables.md"
_WORKFLOWS_DIR = PurePosixPath(".github/workflows")


def _registry_source_dirs(base_files: frozenset[str]) -> frozenset[PurePosixPath]:
    dirs: set[PurePosixPath] = set()
    for path in base_files:
        posix = PurePosixPath(path)
        if posix.name == _ENV_REGISTRY_NAME and "src" in posix.parts[:-1]:
            dirs.add(posix.parent)
    return frozenset(dirs)


def _planned_workflow_names(declared: TouchSet, base_files: frozenset[str]) -> frozenset[str]:
    names: set[str] = set()
    for entry in declared.entries:
        if is_literal_entry(entry):
            posix = PurePosixPath(entry.path)
            if posix.parent == _WORKFLOWS_DIR and posix.name:
                names.add(posix.name)
            continue
        for path in base_files:
            posix = PurePosixPath(path)
            if posix.parent == _WORKFLOWS_DIR and entry_matches(entry, path):
                names.add(posix.name)
    return frozenset(names)


def _is_registry_file(posix: PurePosixPath, registry_dirs: frozenset[PurePosixPath]) -> bool:
    if posix.parent not in registry_dirs:
        return False
    return posix.name == _ENV_REGISTRY_NAME or (
        posix.name.startswith(_ENV_REGISTRY_PREFIX) and posix.name.endswith(".py")
    )


def _is_target_workflow_test(
    repo_dir: str,
    base_ref: str,
    path: str,
    base_files: frozenset[str],
    workflow_names: frozenset[str],
) -> bool:
    if not workflow_names or path not in base_files:
        return False
    posix = PurePosixPath(path)
    if "tests" not in posix.parts[:-1] or not (posix.name.startswith("test_") and posix.name.endswith(".py")):
        return False
    # why: test text must come from the target branch, never from the execution branch or working tree.
    text = _git_show_text(repo_dir, base_ref, path)
    return text is not None and any(name in text for name in workflow_names)


def _partition_repository_rule_files(
    context: FlowContext,
    declared: TouchSet,
    files: Sequence[str],
) -> tuple[list[str], list[str]]:
    repo_dir = context.target_worktree
    if not files or not repo_dir or not os.path.exists(os.path.join(repo_dir, ".git")):
        return [], list(files)
    base_ref = _resolve_base_ref(repo_dir, context.target_branch, host_git)
    base_files = list_base_files(repo_dir, context.target_branch)
    if base_ref is None or isinstance(base_files, AdmissionUnavailable):
        return [], list(files)
    registry_dirs = _registry_source_dirs(base_files)
    workflow_names = _planned_workflow_names(declared, base_files)
    rule_files: list[str] = []
    remaining: list[str] = []
    for raw_path in files:
        normalised = normalise_touch_path(raw_path)
        if not normalised:
            remaining.append(raw_path)
            continue
        posix = PurePosixPath(normalised)
        is_rule = (
            _is_registry_file(posix, registry_dirs)
            or (normalised == _ENV_VARS_DOC and bool(registry_dirs))
            or _is_target_workflow_test(repo_dir, base_ref, normalised, base_files, workflow_names)
        )
        (rule_files if is_rule else remaining).append(raw_path)
    return rule_files, remaining
