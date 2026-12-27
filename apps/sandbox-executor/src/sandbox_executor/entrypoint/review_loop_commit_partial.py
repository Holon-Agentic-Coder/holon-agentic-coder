from __future__ import annotations

import dataclasses
import keyword
import re
from collections.abc import Sequence
from pathlib import Path

from sandbox_executor.entrypoint.review_loop_commit_status import (
    RunCmd,
    commits_since,
    discard_uncommitted_changes,
    is_ledger_path,
    status_failure_detail,
)
from sandbox_executor.entrypoint.review_loop_prompt import FindingDisposition
from sandbox_executor.failure_mode_leftovers import is_failure_mode_leftover
from sandbox_executor.touch_set import normalise_touch_path

PARTIAL_ISOLATION_REASON_PREFIX = "mixed applied and open"
_IMPORT_LINE = re.compile(r"import\s|from\s+\S+\s+import\b")
_WORDS_WITHOUT_CONTENT = frozenset(keyword.kwlist) | {
    *("self", "cls", "property", "staticmethod", "classmethod", "__init__", "__name__", "__main__"),
    *("null", "true", "false"),
}


class _GitReadError(RuntimeError):
    pass


def _shared_applied_open_paths(dispositions: Sequence[FindingDisposition]) -> tuple[str, ...]:
    applied = {
        normalise_touch_path(d.path) for d in dispositions if d.disposition == "applied" and d.path and d.path.strip()
    }
    opened = {
        normalise_touch_path(d.path) for d in dispositions if d.disposition == "open" and d.path and d.path.strip()
    }
    return tuple(sorted(applied & opened))


def _committed_paths_since(repo_dir: str, pre_resolver_head: str | None, run_cmd: RunCmd) -> set[str]:
    if not pre_resolver_head:
        return set()
    head_res = run_cmd(["git", "rev-parse", "--verify", "HEAD^{commit}"], cwd=repo_dir, check=False)
    head = (head_res.stdout or "").strip()
    if head_res.returncode != 0 or not head or head == pre_resolver_head:
        return set()
    diff_res = run_cmd(
        ["git", "diff", "--name-only", "--no-renames", "-z", pre_resolver_head, head],
        cwd=repo_dir,
        check=False,
    )
    if diff_res.returncode != 0:
        return set()
    return {normalise_touch_path(path) for path in (diff_res.stdout or "").split("\0") if path}


def _has_uncommitted_edit(repo_dir: str, rel_path: str, run_cmd: RunCmd) -> bool:
    res = run_cmd(["git", "status", "--porcelain", "--", rel_path], cwd=repo_dir, check=False)
    return res.returncode == 0 and bool((res.stdout or "").strip())


def _read_git(repo_dir: str, args: Sequence[str], run_cmd: RunCmd) -> str:
    res = run_cmd(["git", *args], cwd=repo_dir, check=False)
    if res.returncode != 0:
        raise _GitReadError(status_failure_detail(res, f"git {args[0]} failed"))
    return res.stdout or ""


def _carries_content(line: str) -> bool:
    # why: a line with undecodable bytes cannot be judged, so its loss is never ruled out.
    if "\N{REPLACEMENT CHARACTER}" in line:
        return True
    words = re.findall(r"\w+", line)
    names = {word for word in words if not word.isdigit()}
    only_syntax = bool(names) and names <= _WORDS_WITHOUT_CONTENT
    return bool(words) and not only_syntax and not _IMPORT_LINE.match(line)


def _content_lines(text: str) -> set[str]:
    return {line for line in map(str.strip, text.splitlines()) if _carries_content(line)}


def _worktree_lines(repo_dir: str, rel_path: str) -> set[str]:
    path = Path(repo_dir, rel_path)
    if path.is_symlink():
        return _content_lines(str(path.readlink()))
    return _content_lines(path.read_text(encoding="utf-8", errors="replace")) if path.is_file() else set()


def _blobs_at(repo_dir: str, revision: str, run_cmd: RunCmd) -> dict[str, str]:
    listing = _read_git(repo_dir, ["ls-tree", "-r", "-z", revision], run_cmd)
    entries = [entry.partition("\t") for entry in listing.split("\0") if entry]
    return {path: meta.split()[2] for meta, _tab, path in entries if meta.split()[1] == "blob"}


def _blob_lines(repo_dir: str, blob: str | None, run_cmd: RunCmd) -> set[str]:
    if blob is None:
        return set()
    # why: the command runner decodes strictly, so a blob that is not UTF-8 is only readable through a file.
    unpacked = Path(repo_dir, _read_git(repo_dir, ["unpack-file", blob], run_cmd).strip())
    try:
        return _content_lines(unpacked.read_text(encoding="utf-8", errors="replace"))
    finally:
        unpacked.unlink()


def _unshared_changes(repo_dir: str, base: str, shared: Sequence[str], run_cmd: RunCmd) -> list[str]:
    tracked = _read_git(repo_dir, ["diff", "--name-only", "--no-renames", "-z", base], run_cmd).split("\0")
    untracked = _read_git(repo_dir, ["ls-files", "--others", "--exclude-standard", "-z"], run_cmd).split("\0")
    changed = {*tracked, *(path for path in untracked if not is_failure_mode_leftover(path))} - {"", *shared}
    # why: a ledger file never enters the commit, neither as a deletion nor as the place that keeps moved content.
    return sorted(path for path in changed if not is_ledger_path(path))


def _moves_lost_by_discard(repo_dir: str, base: str, shared: Sequence[str], run_cmd: RunCmd) -> list[str]:
    head_blobs = _blobs_at(repo_dir, "HEAD", run_cmd)
    remaining = {path: _blob_lines(repo_dir, head_blobs.get(path), run_cmd) for path in shared}
    discarded = {path: _worktree_lines(repo_dir, path) - remaining[path] for path in shared}
    if not any(discarded.values()):
        return []
    for path in _unshared_changes(repo_dir, base, shared, run_cmd):
        remaining[path] = _worktree_lines(repo_dir, path)
    kept = set().union(*remaining.values())
    # why: the commit replaces everything since the base, so a removal the resolver committed itself counts too.
    base_blobs = _blobs_at(repo_dir, base, run_cmd)
    moves: list[str] = []
    for source in remaining:
        lost = _blob_lines(repo_dir, base_blobs.get(source), run_cmd) - kept
        moves.extend(f"{source} -> {target}" for target in shared if target != source and lost & discarded[target])
    return moves


def _shared_move_error(repo_dir: str, base: str, shared: Sequence[str], run_cmd: RunCmd) -> str | None:
    try:
        moves = _moves_lost_by_discard(repo_dir, base, shared, run_cmd)
    except _GitReadError as exc:
        return str(exc)
    return f"content moved into shared file(s) would be lost: {', '.join(moves)}" if moves else None


def _downgrade_paths(
    dispositions: tuple[FindingDisposition, ...],
    blocked_paths: set[str],
    reason: str,
) -> tuple[FindingDisposition, ...]:
    return tuple(
        dataclasses.replace(d, disposition="open", commit_sha=None, evidence=reason)
        if d.disposition == "applied" and normalise_touch_path(d.path) in blocked_paths
        else d
        for d in dispositions
    )


def _downgrade_single_file_mixed(
    dispositions: tuple[FindingDisposition, ...],
    reason: str,
) -> tuple[FindingDisposition, ...]:
    updated: list[FindingDisposition] = []
    for item in dispositions:
        if item.disposition == "applied":
            updated.append(dataclasses.replace(item, disposition="open", commit_sha=None, evidence=reason))
        elif item.disposition == "open":
            evidence = f"{item.evidence}; {reason}" if item.evidence else reason
            updated.append(dataclasses.replace(item, commit_sha=None, evidence=evidence))
        else:
            updated.append(item)
    return tuple(updated)


def _isolate_single_file_mixed(
    repo_dir: str,
    pre_resolver_head: str | None,
    dispositions: tuple[FindingDisposition, ...],
    single_path: str,
    run_cmd: RunCmd,
) -> tuple[tuple[FindingDisposition, ...], bool, str | None]:
    count = commits_since(repo_dir, pre_resolver_head, run_cmd)
    if count == 1:
        err = discard_uncommitted_changes(repo_dir, "HEAD", run_cmd)
        if err is not None:
            return dispositions, False, f"Resolver partial-edit isolation failed: {err}"
        return dispositions, True, None
    count_label = f"{count} commits" if count >= 0 else "unknown commit count"
    reason = f"{PARTIAL_ISOLATION_REASON_PREFIX} findings on {single_path} ({count_label} since base)"
    updated = _downgrade_single_file_mixed(dispositions, reason)
    err = discard_uncommitted_changes(repo_dir, pre_resolver_head or "HEAD", run_cmd)
    if err is not None:
        return updated, False, f"Resolver partial-edit isolation failed: {err}"
    return updated, False, None


def _isolate_multi_file_shared(
    repo_dir: str,
    pre_resolver_head: str | None,
    dispositions: tuple[FindingDisposition, ...],
    run_cmd: RunCmd,
) -> tuple[tuple[FindingDisposition, ...], bool, str | None]:
    shared = [path for path in _shared_applied_open_paths(dispositions) if not is_ledger_path(path)]
    if not shared:
        return dispositions, True, None
    committed = _committed_paths_since(repo_dir, pre_resolver_head, run_cmd)
    inseparable = [path for path in shared if path not in committed and _has_uncommitted_edit(repo_dir, path, run_cmd)]
    updated = dispositions
    if inseparable:
        reason = f"{PARTIAL_ISOLATION_REASON_PREFIX} edits on shared file(s): {', '.join(inseparable)}"
        updated = _downgrade_paths(dispositions, set(inseparable), reason)
    err = _shared_move_error(repo_dir, pre_resolver_head or "HEAD", shared, run_cmd)
    if err is None:
        err = discard_uncommitted_changes(repo_dir, "HEAD", run_cmd, paths=shared)
    if err is not None:
        return updated, False, f"Resolver partial-edit isolation failed: {err}"
    return updated, any(d.disposition == "applied" for d in updated), None


def isolate_partial_file_edits(
    repo_dir: str,
    pre_resolver_head: str | None,
    dispositions: tuple[FindingDisposition, ...],
    run_cmd: RunCmd,
) -> tuple[tuple[FindingDisposition, ...], bool, str | None]:
    has_applied = any(d.disposition == "applied" for d in dispositions)
    has_open = any(d.disposition == "open" for d in dispositions)
    if not (has_applied and has_open):
        return dispositions, True, None
    normalised_paths = [normalise_touch_path(d.path) if d.path and d.path.strip() else "" for d in dispositions]
    if all(normalised_paths):
        distinct_paths = tuple(sorted(set(normalised_paths)))
        if len(distinct_paths) == 1:
            return _isolate_single_file_mixed(repo_dir, pre_resolver_head, dispositions, distinct_paths[0], run_cmd)
    return _isolate_multi_file_shared(repo_dir, pre_resolver_head, dispositions, run_cmd)
