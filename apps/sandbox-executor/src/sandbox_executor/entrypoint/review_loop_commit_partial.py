from __future__ import annotations

import dataclasses
import keyword
import re
import sys
from collections.abc import Callable, Iterable, Sequence
from functools import partial
from itertools import pairwise
from pathlib import Path

from sandbox_executor.entrypoint.review_loop_commit_status import (
    GitReadError,
    RunCmd,
    blobs_at,
    commits_since,
    discard_uncommitted_changes,
    is_ledger_path,
    read_git,
    status_failure_detail,
)
from sandbox_executor.entrypoint.review_loop_prompt import FindingDisposition
from sandbox_executor.failure_mode_leftovers import is_failure_mode_leftover
from sandbox_executor.touch_set import normalise_touch_path

PARTIAL_ISOLATION_REASON_PREFIX = "mixed applied and open"
_FROM_IMPORT = re.compile(r"^([ \t]*from[ \t]+\S+[ \t]+import)\b[ \t]*(\([^)]*\)|[^\n]*)", re.MULTILINE)
_IMPORT_LINE = re.compile(r"(?:import|from(?=\s+\S+\s+import\b))\s+(\w*)")
_EXPORT_LIST_LINE = re.compile(r"__all__\b|[\"'][\w.]+[\"'],?$")
_BINDING = re.compile(r"\s*(?:async\s+def|def|class)\s+(\w+)|(\w[\w.-]*)\s*[:=]")
_MIN_RUN_WEIGHT = 4
_MIN_RESEMBLANCE = 0.3
_MAX_SEARCH_CHARS = 500
_WORDS_WITHOUT_CONTENT = frozenset(keyword.kwlist) | {
    *("self", "cls", "property", "staticmethod", "classmethod", "__init__", "__name__", "__main__"),
    *("null", "true", "false"),
}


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


def _one_name_per_import(match: re.Match[str]) -> str:
    names = [name.strip() for name in re.sub(r"#[^\n]*", "", match[2]).strip("() \t\r\n").split(",")]
    return "\n".join(f"{match[1]} {name}" for name in names if name) or match[0]


def _non_blank_lines(text: str) -> tuple[str, ...]:
    # why: a moved re-export is often regrouped, so each imported name is compared on its own.
    expanded = _FROM_IMPORT.sub(_one_name_per_import, text)
    return tuple(line.rstrip() for line in expanded.splitlines() if line.strip())


def _stripped(lines: Iterable[str]) -> set[str]:
    return {line.strip() for line in lines}


def _words(lines: Iterable[str]) -> set[str]:
    # why: undecodable bytes count as words, so a binary file is never taken for one without content.
    return {word for line in lines for word in re.findall("[\\w\N{REPLACEMENT CHARACTER}]+", line)}


def _content_lines(lines: Iterable[str]) -> list[str]:
    content = []
    for line in lines:
        words = _words([line])
        names = {word for word in words if not word.isdigit()}
        only_syntax = bool(names) and names <= _WORDS_WITHOUT_CONTENT
        if words and not only_syntax and not _IMPORT_LINE.match(line.strip()):
            content.append(line)
    return content


def _worktree_lines(repo_dir: str, rel_path: str) -> tuple[str, ...] | None:
    path = Path(repo_dir, rel_path)
    if path.is_symlink():
        return _non_blank_lines(str(path.readlink()))
    return _non_blank_lines(path.read_text(encoding="utf-8", errors="replace")) if path.is_file() else None


def _blob_lines(repo_dir: str, blob: str | None, run_cmd: RunCmd) -> tuple[str, ...] | None:
    if blob is None:
        return None
    # why: the command runner decodes strictly, so a blob that is not UTF-8 is only readable through a file.
    unpacked = Path(repo_dir, read_git(repo_dir, ["unpack-file", blob], run_cmd).strip())
    try:
        return _non_blank_lines(unpacked.read_text(encoding="utf-8", errors="replace"))
    finally:
        unpacked.unlink()


def _unshared_changes(repo_dir: str, base: str, shared: Sequence[str], run_cmd: RunCmd) -> list[str]:
    tracked = read_git(repo_dir, ["diff", "--name-only", "--no-renames", "-z", base], run_cmd).split("\0")
    untracked = read_git(repo_dir, ["ls-files", "--others", "--exclude-standard", "-z"], run_cmd).split("\0")
    changed = {*tracked, *(path for path in untracked if not is_failure_mode_leftover(path))} - {"", *shared}
    # why: a ledger file never enters the commit, neither as a deletion nor as the place that keeps moved content.
    return sorted(path for path in changed if not is_ledger_path(path))


def _resemblance(source: Sequence[str], other: Sequence[str]) -> float:
    # why: imports tell two files apart only when the source holds nothing else.
    source_content = _content_lines(source)
    first = _words(source_content or source) - _WORDS_WITHOUT_CONTENT
    second = _words(_content_lines(other) if source_content else other) - _WORDS_WITHOUT_CONTENT
    return len(first & second) / max(len(first), len(second), 1)


def _is_renamed(source: Sequence[str], target: Sequence[str], target_is_new: bool, kept: list[tuple[str, ...]]) -> bool:
    wanted = _stripped(source)
    target_holds_all, *kept_hold_all = [
        wanted <= _stripped(lines) and bool(source or not lines) for lines in (target, *kept)
    ]
    if target_holds_all:
        return not any(kept_hold_all)
    # why: files with a common line are judged by their lines, a rewritten one-line file has only its words.
    if not target_is_new or _stripped(_content_lines(source)) & _stripped(target):
        return False
    kept_lines = set().union(*map(_stripped, kept))
    lost = [line for line in _content_lines(source) or source if line.strip() not in kept_lines]
    score = _resemblance(lost, target)
    return score >= _MIN_RESEMBLANCE and all(_resemblance(lost, lines) < score for lines in kept)


def _stands_alone(line: str, still_bound: set[str]) -> bool:
    binding = _BINDING.match(line)
    return (binding[1] or binding[2]) not in still_bound if binding else not line[0].isspace()


def _moved_blocks(before: Sequence[str], after: Sequence[str], moved: set[str], target: Sequence[str]) -> list[str]:
    neighbours = set(pairwise(line.strip() for line in _content_lines(target)))
    runs: list[list[str]] = []
    previous = ""
    for line in _content_lines(before):
        current = line.strip()
        if current not in moved:
            previous = ""
            continue
        if (previous, current) in neighbours:
            runs[-1].append(line)
        else:
            runs.append([line])
        previous = current
    still_bound = {binding[1] or binding[2] for line in after if (binding := _BINDING.match(line))}
    evidence: list[str] = []
    for run in runs:
        names = {word for word in _words(run) - _WORDS_WITHOUT_CONTENT if not word.isdigit()}
        # why: one short line inside a body, such as a return, is equal by chance in unrelated edits.
        if len(run) + len(names) >= _MIN_RUN_WEIGHT or any(_stands_alone(line, still_bound) for line in run):
            evidence.extend(line.strip() for line in run)
    return evidence


def _moved_imports(before: Sequence[str], gone: set[str], moved: set[str]) -> list[str]:
    content = _stripped(_content_lines(before))
    # why: a file that also loses code loses the imports of that code, which is no move.
    if any(not _EXPORT_LIST_LINE.match(line) for line in content & gone):
        return []
    imports = [(line, match[1]) for line in moved if (match := _IMPORT_LINE.match(line))]
    return [line for line, module in imports if not content or module not in sys.stdlib_module_names]


def _survives_unchanged(repo_dir: str, base: str, untouched_blobs: dict[str, str], run_cmd: RunCmd, line: str) -> bool:
    import_prefix = _FROM_IMPORT.match(line)
    # why: a process argument holds no null byte and has a length limit, the full line is compared below.
    needle = import_prefix[1] if import_prefix else max(line.split("\0"), key=len)[:_MAX_SEARCH_CHARS]
    res = run_cmd(["git", "grep", "--no-color", "-l", "-z", "-F", "-e", needle, base], cwd=repo_dir, check=False)
    if res.returncode > 1:
        raise GitReadError(status_failure_detail(res, "git grep failed"))
    paths = [entry.removeprefix(f"{base}:") for entry in (res.stdout or "").split("\0")]
    blobs = [untouched_blobs[path] for path in paths if path in untouched_blobs]
    return any(line in _stripped(_blob_lines(repo_dir, blob, run_cmd) or ()) for blob in blobs)


def _targets_of_lost_moves(
    source: str,
    before: Sequence[str],
    remaining: dict[str, tuple[str, ...] | None],
    discarded: dict[str, tuple[str, ...]],
    survives: Callable[[str], bool],
) -> list[str]:
    after = remaining[source]
    kept = [lines for lines in remaining.values() if lines is not None]
    gone = _stripped(before) - set().union(*map(_stripped, kept))
    targets: list[str] = []
    for target, lines in discarded.items():
        if target == source:
            continue
        moved = gone & _stripped(lines)
        evidence = _moved_blocks(before, after or (), moved, lines) + _moved_imports(before, gone, moved)
        renamed = after is None and _is_renamed(before, lines, remaining[target] is None, kept)
        if renamed or not all(map(survives, evidence)):
            targets.append(target)
    return targets


def _moves_lost_by_discard(repo_dir: str, base: str, shared: Sequence[str], run_cmd: RunCmd) -> list[str]:
    head_blobs = blobs_at(repo_dir, "HEAD", run_cmd)
    remaining = {path: _blob_lines(repo_dir, head_blobs.get(path), run_cmd) for path in shared}
    worktree = {path: _worktree_lines(repo_dir, path) for path in shared}
    discarded = {path: lines for path, lines in worktree.items() if lines is not None and lines != remaining[path]}
    if not discarded:
        return []
    for path in _unshared_changes(repo_dir, base, shared, run_cmd):
        remaining[path] = _worktree_lines(repo_dir, path)
    # why: the commit replaces everything since the base, so a removal the resolver committed itself counts too.
    base_blobs = blobs_at(repo_dir, base, run_cmd)
    untouched_blobs = {path: blob for path, blob in base_blobs.items() if path not in remaining}
    survives = partial(_survives_unchanged, repo_dir, base, untouched_blobs, run_cmd)
    moves: list[str] = []
    for source in remaining:
        before = _blob_lines(repo_dir, base_blobs.get(source), run_cmd)
        if before is not None:
            targets = _targets_of_lost_moves(source, before, remaining, discarded, survives)
            moves.extend(f"{source} -> {target}" for target in targets)
    return moves


def _shared_move_error(repo_dir: str, base: str, shared: Sequence[str], run_cmd: RunCmd) -> str | None:
    try:
        moves = _moves_lost_by_discard(repo_dir, base, shared, run_cmd)
    except GitReadError as exc:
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
