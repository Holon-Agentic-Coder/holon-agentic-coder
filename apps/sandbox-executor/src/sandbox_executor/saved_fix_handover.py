from __future__ import annotations

import contextlib
import json
import os
import shutil
from collections.abc import Iterable
from dataclasses import dataclass

from sandbox_executor.review_paths import REJECTED_DIR

RECORD_NAME = "saved-fix.json"
PATCH_NAME = "saved-fix.patch"
HANDOVER_FILE_NAMES = frozenset({RECORD_NAME, PATCH_NAME})
PATCH_RELATIVE_PATH = os.path.join(REJECTED_DIR, PATCH_NAME)
FAILED_TESTS_LIMIT = 50
REASON_MAX_CHARS = 2000


@dataclass(frozen=True)
class SavedFixHandover:
    head_branch: str
    patch_path: str
    failed_tests: tuple[str, ...]
    reason: str


def write_handover(workspace: str, head_branch: str, patch_file: str, failed_tests: Iterable[str], reason: str) -> bool:
    directory = os.path.join(workspace, REJECTED_DIR)
    record_path = os.path.join(directory, RECORD_NAME)
    atomic_tmp_path = record_path + ".tmp"
    record = {
        "head_branch": head_branch,
        "patch_path": PATCH_RELATIVE_PATH,
        "failed_tests": list(failed_tests)[:FAILED_TESTS_LIMIT],
        "reason": reason[:REASON_MAX_CHARS],
    }
    # why: without a record no handover waits, so a stopped write never pairs an old record with a new patch
    remove_handover(workspace)
    try:
        os.makedirs(directory, exist_ok=True)
        shutil.copyfile(patch_file, os.path.join(directory, PATCH_NAME))
        with open(atomic_tmp_path, "w", encoding="utf-8") as handle:
            json.dump(record, handle, indent=2)
        os.replace(atomic_tmp_path, record_path)
    except OSError:
        return False
    return True


def read_handover(workspace: str) -> SavedFixHandover | None:
    try:
        with open(os.path.join(workspace, REJECTED_DIR, RECORD_NAME), encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    head_branch, reason, tests = data.get("head_branch"), data.get("reason"), data.get("failed_tests")
    if not isinstance(head_branch, str):
        return None
    # why: the record names only the one fixed patch file, so its content never points a resolver outside this folder
    if data.get("patch_path") != PATCH_RELATIVE_PATH or not isinstance(reason, str) or not isinstance(tests, list):
        return None
    if not os.path.isfile(os.path.join(workspace, PATCH_RELATIVE_PATH)):
        return None
    names = tuple(test for test in tests if isinstance(test, str))[:FAILED_TESTS_LIMIT]
    return SavedFixHandover(head_branch, PATCH_RELATIVE_PATH, names, reason[:REASON_MAX_CHARS])


def handover_waits(workspace: str) -> bool:
    return read_handover(workspace) is not None


def remove_handover(workspace: str) -> None:
    for name in (RECORD_NAME, PATCH_NAME):
        with contextlib.suppress(FileNotFoundError):
            os.remove(os.path.join(workspace, REJECTED_DIR, name))


def remove_handover_of_another_branch(workspace: str, head_branch: str) -> bool:
    handover = read_handover(workspace)
    if handover is None or handover.head_branch == head_branch:
        return False
    remove_handover(workspace)
    return True


def remove_handover_after_pass(workspace: str, error: str | None, dry_run: bool) -> None:
    if error or dry_run:
        return
    remove_handover(workspace)
