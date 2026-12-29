from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from sandbox_executor.flow.target_sync_result import SyncResult
from sandbox_executor.flow.trusted_widenings import (
    _DIR_MODE,
    _LOOSE_MODE_BITS,
    _TRUSTED_STATE_DIR,
    _mounted_roots,
    _owner_only_state_dir,
    _refuse_mounted_location,
    _TrustedStateLocationError,
    _write_atomically,
)
from sandbox_executor.git import run_git
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.plan_paths import bare_branch

_logger = logging.getLogger(__name__)

_RECORD_VERSION = 1


class _HostRecordError(RuntimeError):
    pass


@dataclass(frozen=True)
class _RecordKind:
    subdir: str
    label: str
    subject_field: str
    listed_field: str


_SPLIT = _RecordKind("flow-splits", "the record of the split of plan branch", "plan_branch", "intent_branches")
_MERGE = _RecordKind("flow-merges", "the record of the merge commit", "merge_commit", "resolved_paths")


def _cause(exc: Exception) -> str:
    if isinstance(exc, _TrustedStateLocationError):
        return "the directory of the host records is not outside every mounted path and owner-only"
    if isinstance(exc, OSError):
        return exc.strerror or type(exc).__name__
    return "it holds no valid JSON"


def _owner_only_record_dir(worktree: str, subdir: str) -> str:
    record_dir = os.path.join(_owner_only_state_dir(worktree), subdir)
    _refuse_mounted_location(record_dir, _mounted_roots(worktree))
    os.makedirs(record_dir, mode=_DIR_MODE, exist_ok=True)
    if stat.S_IMODE(os.stat(record_dir).st_mode) != _DIR_MODE:
        os.chmod(record_dir, _DIR_MODE)
    return record_dir


@dataclass(frozen=True)
class _HostRecord:
    worktree: str
    kind: _RecordKind
    subject: str
    file_name: str

    def _failure(self, action: str, cause: str) -> _HostRecordError:
        record = f"{self.kind.label} '{self.subject}'"
        return _HostRecordError(f"{record} cannot be {action}: {cause}")

    def write(self, listed: Iterable[str]) -> None:
        data = {
            "version": _RECORD_VERSION,
            self.kind.subject_field: self.subject,
            self.kind.listed_field: list(listed),
            "recorded_at": utc_now_z(),
        }
        try:
            record_dir = _owner_only_record_dir(self.worktree, self.kind.subdir)
            _write_atomically(os.path.join(record_dir, self.file_name), data)
        except (_TrustedStateLocationError, OSError) as exc:
            raise self._failure("written", _cause(exc)) from exc

    def read(self) -> tuple[str, ...] | None:
        record_dir = os.path.join(os.path.expanduser(_TRUSTED_STATE_DIR), self.kind.subdir)
        record_file = os.path.join(record_dir, self.file_name)
        try:
            file_mode = os.lstat(record_file).st_mode
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise self._failure("read", _cause(exc)) from exc
        try:
            _refuse_mounted_location(record_dir, _mounted_roots(self.worktree))
            self._refuse_open_modes(file_mode, os.stat(record_dir).st_mode)
            with open(record_file, encoding="utf-8") as handle:
                return self._listed_in(json.load(handle))
        except (_TrustedStateLocationError, OSError, ValueError) as exc:
            raise self._failure("read", _cause(exc)) from exc

    def _refuse_open_modes(self, file_mode: int, dir_mode: int) -> None:
        if not stat.S_ISREG(file_mode):
            raise self._failure("read", "it is no regular file")
        if (file_mode | dir_mode) & _LOOSE_MODE_BITS:
            raise self._failure("read", "group or other permission bits are set on it or its directory")

    def _listed_in(self, data: Any) -> tuple[str, ...]:
        if not isinstance(data, dict):
            raise self._failure("read", "it holds no JSON object")
        version, listed = data.get("version"), data.get(self.kind.listed_field)
        if type(version) is not int or version != _RECORD_VERSION:
            raise self._failure("read", f"its version is not {_RECORD_VERSION}")
        if data.get(self.kind.subject_field) != self.subject:
            raise self._failure("read", f"its {self.kind.subject_field} is another one")
        if not isinstance(listed, list) or not all(isinstance(entry, str) and entry for entry in listed):
            raise self._failure("read", f"its {self.kind.listed_field} is no list of non-empty texts")
        return tuple(listed)


def _split_record(worktree: str, plan_branch: str) -> _HostRecord:
    plan = bare_branch(plan_branch)
    key = f"{os.path.realpath(worktree)}\0{plan}"
    return _HostRecord(worktree, _SPLIT, plan, hashlib.sha256(key.encode("utf-8")).hexdigest() + ".json")


def _merge_record(worktree: str, merge_commit: str) -> _HostRecord:
    file_name = f"{merge_commit}.json"
    return _HostRecord(worktree, _MERGE, merge_commit, file_name)


def _stored_parents(worktree: str, commit: str) -> list[str]:
    # why: the stored object names the true parents, whatever a graft or a replace reference claims
    stored = run_git(["--no-replace-objects", "cat-file", "commit", commit], cwd=worktree, check=False)
    if stored.returncode != 0:
        return []
    header = stored.stdout.partition("\n\n")[0].splitlines()
    return [line.removeprefix("parent ") for line in header if line.startswith("parent ")]


def _record_resolved_merge(worktree: str, result: SyncResult) -> None:
    resolved = {path for path, _conflict_class, _tier in result.resolutions} | set(result.resolver_test_edits)
    if not resolved or not result.head_after:
        return
    try:
        parents = _stored_parents(worktree, result.head_after)
        # why: a blocked sync commits only its ledger row, and that commit is no merge of the target
        if len(parents) == 2 and parents[1] == result.target_sha:
            _merge_record(worktree, result.head_after).write(sorted(resolved))
    except (_HostRecordError, OSError) as exc:
        reason = str(exc) if isinstance(exc, _HostRecordError) else _cause(exc)
        _logger.warning("The files resolved in merge commit %s count as edits: %s", result.head_after, reason)
