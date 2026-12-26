from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from sandbox_executor.git_commit_options import CommitOptions, parse_commit_options
from sandbox_executor.git_index_entries import IndexEntry
from sandbox_executor.git_retry_record import RepositorySnapshot, index_entries
from sandbox_executor.git_retry_state import GitRead, SplitCommand, read_listing

_SPARSE_DIR_MODE = 0o040000
_GITLINK_MODE = 0o160000
_NS_PER_SECOND = 1_000_000_000


@dataclass(frozen=True)
class CommitPreRunContext:
    merge_heads: tuple[str, ...]
    pathspec_file_bytes: bytes | None
    work_tree_changes: dict[str, tuple[int, str] | None] | None


def _read_merge_heads(git_dir: str) -> tuple[str, ...]:
    try:
        with open(os.path.join(git_dir, "MERGE_HEAD"), encoding="utf-8", errors="surrogateescape") as file:
            return tuple(line.strip() for line in file if line.strip())
    except OSError:
        return ()


def _effective_cwd_and_work_tree(
    global_options: Sequence[str], cwd: str | None, way_up: str | None
) -> tuple[Path, Path | None]:
    base = Path(cwd or ".")
    explicit_work_tree: str | None = None
    index = 0
    while index < len(global_options):
        token = global_options[index]
        if token == "-C" and index + 1 < len(global_options):
            base = base / global_options[index + 1]
            index += 2
        elif token == "--work-tree" and index + 1 < len(global_options):
            explicit_work_tree = global_options[index + 1]
            index += 2
        else:
            if token.startswith("--work-tree="):
                explicit_work_tree = token.partition("=")[2]
            index += 1
    if explicit_work_tree is not None:
        return base, base / explicit_work_tree
    return base, None if way_up is None else base / (way_up or ".")


def _git_mode_for_stat(st_mode: int) -> int | None:
    if stat.S_ISLNK(st_mode):
        return 0o120000
    if stat.S_ISREG(st_mode):
        return 0o100755 if (st_mode & 0o111) else 0o100644
    return None


def _hash_blob(data: bytes, object_format: str) -> str:
    hasher = hashlib.sha256() if object_format == "sha256" else hashlib.sha1()
    hasher.update(f"blob {len(data)}\0".encode("ascii"))
    hasher.update(data)
    return hasher.hexdigest()


def _work_tree_entry_state(
    full_path: str, entry: IndexEntry, index_mtime_ns: int | None, object_format: str
) -> tuple[bool, tuple[int, str] | None]:
    try:
        st = os.lstat(full_path)
    except (FileNotFoundError, NotADirectoryError):
        return True, None
    mode = _git_mode_for_stat(st.st_mode)
    if mode is None:
        return False, None
    entry_mtime_ns = entry.mtime_s * _NS_PER_SECOND + entry.mtime_ns
    if (
        mode == entry.mode
        and st.st_size == entry.size
        and st.st_mtime_ns == entry_mtime_ns
        and index_mtime_ns is not None
        and st.st_mtime_ns < index_mtime_ns
    ):
        return False, None
    data = os.fsencode(os.readlink(full_path)) if stat.S_ISLNK(st.st_mode) else Path(full_path).read_bytes()
    oid = _hash_blob(data, object_format)
    return (False, None) if (mode, oid) == (entry.mode, entry.oid) else (True, (mode, oid))


def _read_work_tree_changes(
    root: Path | None, snapshot: RepositorySnapshot
) -> dict[str, tuple[int, str] | None] | None:
    entries = index_entries(snapshot.index)
    if root is None or entries is None or snapshot.index is None:
        return None
    changes: dict[str, tuple[int, str] | None] = {}
    root_str = str(root)
    try:
        for entry in entries:
            if entry.stage:
                return None
            if entry.is_intent_to_add or entry.mode in (_SPARSE_DIR_MODE, _GITLINK_MODE):
                continue
            changed, state = _work_tree_entry_state(
                os.path.join(root_str, entry.path),
                entry,
                snapshot.index.index_mtime_ns,
                snapshot.places.object_format,
            )
            if changed:
                changes[entry.path] = state
    except OSError:
        return None
    return changes


def read_commit_pre_run_context(
    split: SplitCommand, snapshot: RepositorySnapshot, cwd: str | None
) -> CommitPreRunContext:
    merge_heads = _read_merge_heads(snapshot.places.git_dir)
    options = parse_commit_options(split.arguments)
    base_cwd, work_root = _effective_cwd_and_work_tree(
        split.global_options, cwd, snapshot.places.way_up_to_the_work_tree
    )
    pathspec_file_bytes: bytes | None = None
    if options.pathspec_from_file is not None and options.pathspec_from_file != "-":
        try:
            pathspec_file_bytes = (base_cwd / options.pathspec_from_file).read_bytes()
        except OSError:
            pathspec_file_bytes = None
    needs_work_tree = options.all_tracked or bool(options.pathspecs) or options.pathspec_from_file is not None
    work_tree_changes = _read_work_tree_changes(work_root, snapshot) if needs_work_tree else None
    return CommitPreRunContext(merge_heads, pathspec_file_bytes, work_tree_changes)


def _parse_ls_tree(listing: str | None) -> dict[str, tuple[int, str]] | None:
    if listing is None:
        return None
    entries: dict[str, tuple[int, str]] = {}
    for record in listing.split("\0"):
        if not record:
            continue
        meta, tab, path = record.partition("\t")
        parts = meta.split(" ")
        if not tab or len(parts) != 3:
            return None
        try:
            entries[path] = (int(parts[0], 8), parts[2])
        except ValueError:
            return None
    return entries


def _expand_sparse_dirs(
    read: GitRead,
    global_options: list[str],
    before_head: str,
    before_tree: dict[str, tuple[int, str]],
    sparse_dirs: dict[str, str],
) -> dict[str, tuple[int, str]] | None:
    head_dir_trees: dict[str, tuple[int, str]] = {}
    if before_head:
        dir_names = [path.rstrip("/") for path in sorted(sparse_dirs)]
        parsed = _parse_ls_tree(
            read_listing(
                read, global_options, ("ls-tree", "--full-tree", "--full-name", "-d", "-z", before_head, "--", *dir_names)
            )
        )
        if parsed is None:
            return None
        head_dir_trees = parsed
    expanded: dict[str, tuple[int, str]] = {}
    for dir_path, tree_oid in sparse_dirs.items():
        head_entry = head_dir_trees.get(dir_path.rstrip("/"))
        if head_entry is not None and head_entry[1] == tree_oid:
            expanded.update((p, v) for p, v in before_tree.items() if p.startswith(dir_path))
            continue
        sub_tree = _parse_ls_tree(read_listing(read, global_options, ("ls-tree", "-r", "-z", tree_oid)))
        if sub_tree is None:
            return None
        expanded.update((f"{dir_path}{sub_path}", value) for sub_path, value in sub_tree.items())
    return expanded


def _before_index_map(
    read: GitRead, global_options: list[str], before: RepositorySnapshot, before_tree: dict[str, tuple[int, str]]
) -> dict[str, tuple[int, str]] | None:
    entries = index_entries(before.index)
    if entries is None:
        return None
    result: dict[str, tuple[int, str]] = {}
    sparse_dirs: dict[str, str] = {}
    for entry in entries:
        if entry.stage:
            return None
        if entry.is_intent_to_add:
            continue
        if entry.mode == _SPARSE_DIR_MODE and entry.path.endswith("/"):
            sparse_dirs[entry.path] = entry.oid
        else:
            result[entry.path] = (entry.mode, entry.oid)
    if sparse_dirs:
        expanded = _expand_sparse_dirs(read, global_options, before.head, before_tree, sparse_dirs)
        if expanded is None:
            return None
        result.update(expanded)
    return result


def _resolved_pathspecs(options: CommitOptions, context: CommitPreRunContext) -> list[str] | None:
    if options.pathspec_from_file is None:
        return list(options.pathspecs)
    if options.pathspec_from_file == "-" or context.pathspec_file_bytes is None:
        return None
    raw = context.pathspec_file_bytes
    chunks = raw.split(b"\0") if options.pathspec_file_nul else raw.splitlines()
    try:
        return [chunk.decode("utf-8") for chunk in chunks if chunk]
    except UnicodeDecodeError:
        return None


def _matched_paths(
    read: GitRead, global_options: list[str], pathspecs: Sequence[str], heads: tuple[str, str]
) -> set[str] | None:
    before_head, after_head = heads
    queries: list[Sequence[str]] = [
        ("ls-files", "--cached", "--full-name", "-z", "--", *pathspecs),
        ("ls-tree", "--full-name", "-r", "--name-only", "-z", after_head, "--", *pathspecs),
    ]
    if before_head:
        queries.append(("ls-tree", "--full-name", "-r", "--name-only", "-z", before_head, "--", *pathspecs))
    listings = [read_listing(read, global_options, query) for query in queries]
    if any(listing is None for listing in listings):
        return None
    return {path for listing in listings if listing for path in listing.split("\0") if path}


def _apply_work_tree_changes(
    base: dict[str, tuple[int, str]],
    work_tree_changes: dict[str, tuple[int, str] | None],
    allowed: set[str] | None = None,
) -> dict[str, tuple[int, str]]:
    expected = dict(base)
    for path, state in work_tree_changes.items():
        if (allowed is not None and path not in allowed) or (allowed is None and path not in expected):
            continue
        if state is None:
            expected.pop(path, None)
        else:
            expected[path] = state
    return expected


def _expected_tree_for_named(
    read: GitRead,
    global_options: list[str],
    options: CommitOptions,
    trees: tuple[dict[str, tuple[int, str]], dict[str, tuple[int, str]]],
    heads_and_context: tuple[tuple[str, str], CommitPreRunContext],
) -> tuple[dict[str, tuple[int, str]], set[str]] | None:
    before_tree, before_index = trees
    heads, context = heads_and_context
    if context.work_tree_changes is None:
        return None
    pathspecs = _resolved_pathspecs(options, context)
    if pathspecs is None:
        return None
    matched = _matched_paths(read, global_options, pathspecs, heads)
    if matched is None:
        return None
    if options.include_paths:
        expected = _apply_work_tree_changes(before_index, context.work_tree_changes, matched)
        return expected, {p for p in (set(expected) | set(before_tree)) if expected.get(p) != before_tree.get(p)}
    expected = dict(before_tree)
    for path in matched:
        state = context.work_tree_changes[path] if path in context.work_tree_changes else before_index.get(path)
        if state is None:
            expected.pop(path, None)
        else:
            expected[path] = state
    return expected, {p for p in matched if expected.get(p) != before_tree.get(p)}


def caller_content_matches_commit(
    read: GitRead,
    split: SplitCommand,
    options: CommitOptions,
    snapshots: tuple[RepositorySnapshot, RepositorySnapshot],
    context: CommitPreRunContext,
) -> bool:
    before, after = snapshots
    before_tree = (
        {}
        if not before.head
        else _parse_ls_tree(
            read_listing(read, split.global_options, ("ls-tree", "--full-tree", "--full-name", "-r", "-z", before.head))
        )
    )
    after_tree = _parse_ls_tree(
        read_listing(read, split.global_options, ("ls-tree", "--full-tree", "--full-name", "-r", "-z", after.head))
    )
    if before_tree is None or after_tree is None:
        return False
    before_index = _before_index_map(read, split.global_options, before, before_tree)
    if before_index is None:
        return False
    if options.pathspecs or options.pathspec_from_file is not None:
        named = _expected_tree_for_named(
            read, split.global_options, options, (before_tree, before_index), ((before.head, after.head), context)
        )
        if named is None:
            return False
        expected, changed = named
    elif options.all_tracked:
        if context.work_tree_changes is None:
            return False
        expected = _apply_work_tree_changes(before_index, context.work_tree_changes)
        changed = {p for p in (set(expected) | set(before_tree)) if expected.get(p) != before_tree.get(p)}
    else:
        expected = before_index
        changed = {p for p in (set(before_index) | set(before_tree)) if before_index.get(p) != before_tree.get(p)}
    if not changed:
        return options.allow_empty or options.amends or bool(context.merge_heads)
    return all(after_tree.get(path) == expected.get(path) for path in changed)
