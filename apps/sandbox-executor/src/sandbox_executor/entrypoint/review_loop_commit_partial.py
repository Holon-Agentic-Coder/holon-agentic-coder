from __future__ import annotations

import dataclasses
import keyword
import re
import sys
from collections.abc import Callable, Collection, Iterable, Sequence
from functools import partial
from itertools import pairwise
from pathlib import Path
from typing import NamedTuple

from sandbox_executor.entrypoint.review_loop_commit_status import (
    GitReadError,
    LineChange,
    RunCmd,
    commits_since,
    committed_paths_since,
    discard_uncommitted_changes,
    has_uncommitted_edit,
    is_imported_from,
    is_ledger_path,
    line_change,
    non_blank_lines,
    texts_at,
    unshared_changes,
    worktree_text,
)
from sandbox_executor.entrypoint.review_loop_prompt import FindingDisposition
from sandbox_executor.touch_set import normalise_touch_path

PARTIAL_ISOLATION_REASON_PREFIX = "mixed applied and open"
_IMPORT_LINE = re.compile(r"(?:import|from(?=\s+\S+\s+import\b))\s+(\w*)")
_EXPORT_LIST_LINE = re.compile(r"__all__\b|[\"'#]")
_MARKED_EXPORTS = re.compile(
    r"^[ \t]*from[^\n(]*\([ \t]*#[^\n]*F401[^)]*|^[^\n]*F401[^\n]*|^__all__[^\n=]*=\s*[\[(][^\])]*", re.MULTILINE
)
_BINDING = re.compile(r"(?:(?:async\s+)?def|class)\s+(\w+)|[\"']?([\w@$][\w.@$/-]*)[\"']?\s*[:=](?!=)")
_FUNCTION_HEADER = re.compile(r"(?:async\s+)?(?:def|function)\s|[\w-]+\(\)\s*\{|if\s+__name__\b")
_MIN_RUN_WEIGHT = 4
_MIN_RESEMBLANCE = 0.6
_WORDS_WITHOUT_CONTENT = frozenset(keyword.kwlist) | {
    *("self", "cls", "property", "staticmethod", "classmethod", "__init__", "__name__", "__main__"),
    *("null", "true", "false"),
}


class _PlacedLine(NamedTuple):
    text: str
    indent: int
    name: str
    scope: tuple[str, ...]
    in_function: bool


def _shared_applied_open_paths(dispositions: Sequence[FindingDisposition]) -> tuple[str, ...]:
    applied = {
        normalise_touch_path(d.path) for d in dispositions if d.disposition == "applied" and d.path and d.path.strip()
    }
    opened = {
        normalise_touch_path(d.path) for d in dispositions if d.disposition == "open" and d.path and d.path.strip()
    }
    return tuple(sorted(applied & opened))


def _stripped(lines: Iterable[str]) -> set[str]:
    return {line.strip() for line in lines}


def _words(lines: Iterable[str]) -> set[str]:
    # why: undecodable bytes count as words, so a binary file is never taken for one without content.
    return {word for line in lines for word in re.findall("[\\w\N{REPLACEMENT CHARACTER}]+", line)}


def _carries_content(line: str) -> bool:
    words = _words([line])
    names = {word for word in words if not word.isdigit()}
    only_syntax = bool(names) and names <= _WORDS_WITHOUT_CONTENT
    return bool(words) and not only_syntax and not _IMPORT_LINE.match(line.strip())


def _content_lines(lines: Iterable[str]) -> list[str]:
    return [line for line in lines if _carries_content(line)]


def _resemblance(source: Sequence[str], other: Sequence[str]) -> float:
    # why: imports tell two files apart only when the source holds nothing else.
    source_content = _content_lines(source)
    first = _words(source_content or source) - _WORDS_WITHOUT_CONTENT
    second = _words(_content_lines(other) if source_content else other) - _WORDS_WITHOUT_CONTENT
    return len(first & second) / max(len(first), len(second), 1)


def _telling_lines(lines: Sequence[str]) -> list[str]:
    imports = [line for line in lines if (match := _IMPORT_LINE.match(line.strip())) and match[1] != "__future__"]
    return _content_lines(lines) or imports


def _gained_all(change: LineChange, wanted: set[str]) -> bool:
    return wanted <= _stripped(change.after or ()) and not wanted.isdisjoint(change.gained)


def _is_renamed(source: Sequence[str], target: LineChange, kept: Sequence[LineChange]) -> bool:
    telling = _telling_lines(source)
    if not telling:
        target_is_copy, *kept_are_copies = [
            change.before is None and change.after == source for change in (target, *kept)
        ]
        return target_is_copy and not any(kept_are_copies)
    wanted = _stripped(telling)
    if _gained_all(target, wanted):
        return not any(_gained_all(change, wanted) for change in kept)
    # why: without a common line only a rewritten one-line file can be told from an unrelated deletion.
    comparable = target.before is None and (len(wanted) == 1 or not wanted.isdisjoint(target.gained))
    return comparable and _resembles_most(telling, target, kept)


def _resembles_most(telling: Sequence[str], target: LineChange, kept: Sequence[LineChange]) -> bool:
    kept_lines = set().union(*(change.gained for change in kept))
    lost = [line for line in telling if line.strip() not in kept_lines]
    score = _resemblance(lost, target.after or ())
    return score >= _MIN_RESEMBLANCE and all(_resemblance(lost, change.after or ()) < score for change in kept)


def _placed_lines(lines: Iterable[str]) -> list[_PlacedLine]:
    placed: list[_PlacedLine] = []
    enclosing: list[_PlacedLine] = []
    for line in lines:
        text = line.strip()
        indent = len(line) - len(line.lstrip())
        # why: after the end of a long signature, of a string or of a comment the block above goes on.
        closes = text.startswith((")", "]", "}", "#", '"""'))
        while enclosing and enclosing[-1].indent >= indent + closes:
            enclosing.pop()
        binding = _BINDING.match(text)
        name = (binding[1] or binding[2]) if binding else ""
        scope = tuple(header.name or header.text for header in enclosing)
        in_function = any(_FUNCTION_HEADER.match(header.text) for header in enclosing)
        placed.append(_PlacedLine(text, indent, name, scope, in_function))
        if not closes:
            enclosing.append(placed[-1])
    return placed


def _counts_alone(line: _PlacedLine, still_bound: Collection[tuple[str, ...]]) -> bool:
    # why: one statement of a function body, a decorator, a comment or a line about its own module is equal by chance.
    if line.in_function or line.text[0] in "@#" or "__name__" in line.text:
        return False
    return not line.name or (*line.scope, line.name) not in still_bound


def _moved_runs(before: Sequence[str], moved: set[str], target: Sequence[str]) -> list[list[_PlacedLine]]:
    neighbours = set(pairwise(line.strip() for line in _content_lines(target)))
    runs: list[list[_PlacedLine]] = []
    previous = ""
    for line in _placed_lines(before):
        if not _carries_content(line.text):
            continue
        if line.text not in moved:
            previous = ""
            continue
        if (previous, line.text) in neighbours:
            runs[-1].append(line)
        else:
            runs.append([line])
        previous = line.text
    return runs


def _is_moved_block(run: Sequence[_PlacedLine], still_bound: Collection[tuple[str, ...]]) -> bool:
    names = {word for word in _words(line.text for line in run) - _WORDS_WITHOUT_CONTENT if not word.isdigit()}
    is_long = len(run) > 1 and len(run) + len(names) >= _MIN_RUN_WEIGHT
    return is_long or any(_counts_alone(line, still_bound) for line in run)


def _holds_moved_block(source: LineChange, moved: set[str], target: Sequence[str]) -> bool:
    still_bound = {(*line.scope, line.name) for line in _placed_lines(source.after or ()) if line.name}
    return any(_is_moved_block(run, still_bound) for run in _moved_runs(source.before or (), moved, target))


def _holds_moved_reexport(
    source: str, before_text: str, moved: set[str], is_reexported: Callable[[str, str], bool]
) -> bool:
    marked = _words(_MARKED_EXPORTS.findall(before_text))
    content = _content_lines(non_blank_lines(before_text))
    exports_all = Path(source).name == "__init__.py" or all(_EXPORT_LIST_LINE.match(line.strip()) for line in content)
    for line in moved:
        module = _IMPORT_LINE.match(line)
        if not module or module[1] == "__future__":
            continue
        names = line.partition("#")[0].split()
        # why: any other removed import is an unused one, which leaves nothing behind that could be lost.
        if (exports_all and module[1] not in sys.stdlib_module_names) or names[-1] in marked:
            return True
        if names[-3:-1] == [names[-1], "as"] or is_reexported(source, names[-1]):
            return True
    return False


def _moves_lost_by_discard(repo_dir: str, base: str, shared: Sequence[str], run_cmd: RunCmd) -> list[str]:
    after = texts_at(repo_dir, "HEAD", shared, run_cmd)
    worktree = {path: worktree_text(repo_dir, path) for path in shared}
    edited = [path for path, text in worktree.items() if text is not None and text != after[path]]
    if not edited:
        return []
    discarded = {path: line_change(after[path], worktree[path]) for path in edited}
    after |= {path: worktree_text(repo_dir, path) for path in unshared_changes(repo_dir, base, shared, run_cmd)}
    # why: the commit replaces everything since the base, so a removal the resolver committed itself counts too.
    before = texts_at(repo_dir, base, after, run_cmd)
    changes = {path: line_change(before[path], after[path]) for path in after}
    is_reexported = partial(is_imported_from, repo_dir, base, run_cmd)

    def is_lost_move(source: str, target: str) -> bool:
        change, discard = changes[source], discarded[target]
        kept = [other for path, other in changes.items() if path != source]
        moved = (change.lost & discard.gained).difference(*(other.gained for other in kept))
        if change.before is not None and change.after is None and _is_renamed(change.before, discard, kept):
            return True
        return _holds_moved_block(change, moved, discard.after or ()) or _holds_moved_reexport(
            source, before[source] or "", moved, is_reexported
        )

    pairs = ((source, target) for source in changes for target in discarded if source != target)
    return [f"{source} -> {target}" for source, target in pairs if is_lost_move(source, target)]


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
    committed = committed_paths_since(repo_dir, pre_resolver_head, run_cmd)
    inseparable = [path for path in shared if path not in committed and has_uncommitted_edit(repo_dir, path, run_cmd)]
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
