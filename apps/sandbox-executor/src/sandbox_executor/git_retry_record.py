from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field

from sandbox_executor.git_hook_reach import executable_hooks
from sandbox_executor.git_index_entries import (
    IndexEntry,
    decoded_index_entries,
    shared_index_oid,
    staged_entries,
)
from sandbox_executor.git_retry_state import GitRead, read_answer, read_listing

# why: one git process answers every place and HEAD; git answers the redirecting variables here, so a record read
# why: under another environment names another place. --show-toplevel is left out: it dies without a work tree
REPOSITORY_PLACES_READ = (
    "rev-parse",
    "--is-bare-repository",
    "--is-inside-work-tree",
    "--show-ref-format",
    "--show-object-format",
    "--git-path",
    "hooks",
    "--path-format=absolute",
    "--git-path",
    "hooks",
    "--absolute-git-dir",
    "--git-common-dir",
    "--git-path",
    "index",
    "--git-path",
    "objects",
    "--show-cdup",
    "--verify",
    "-q",
    "HEAD",
)
WORK_TREE_ROOT_READ = ("rev-parse", "--show-toplevel")
# why: without a pathspec only the working directory is listed, and :/ lists nothing under literal pathspecs
WORK_TREE_LISTING_UNDER = (
    "ls-files",
    "--modified",
    "--deleted",
    "--others",
    "--exclude-standard",
    "--full-name",
    "-z",
    "--",
)

_FLAGS = {"true": True, "false": False}
_REFTABLE = "reftable"
_FILES = "files"
# why: a git older than 2.44 stores refs only as files and echoes the option, which it does not know
_REF_FORMAT_ANSWERS = {_FILES: _FILES, _REFTABLE: _REFTABLE, "--show-ref-format": _FILES}
_OBJECT_ID_BYTES = {"sha1": 20, "sha256": 32}
_FIXED_LINES = 10
_UNBORN_HEAD_EXIT = 1
_OBJECT_ID = re.compile(r"[0-9a-f]+")
SYMBOLIC_REF_PREFIX = "ref: "
_REF_NAMESPACE = "refs/"
_PACKED_REFS = "packed-refs"
_REF_STORAGE = (_PACKED_REFS, "refs", _REFTABLE)
_REFTABLE_LIST = os.path.join(_REFTABLE, "tables.list")
_CONFIGURATION_FILES = ("config", "config.worktree")
_SHARED_INDEX_PREFIX = "sharedindex."


@dataclass(frozen=True)
class RepositoryPlaces:
    is_bare: bool
    ref_format: str
    object_format: str
    git_dir: str
    common_dir: str
    index_path: str
    object_directory: str
    way_up_to_the_work_tree: str | None


@dataclass(frozen=True)
class IndexState:
    content: bytes | None
    shared_index: str
    object_id_bytes: int
    shared_index_content: bytes | None = field(default=None, compare=False)
    index_mtime_ns: int | None = field(default=None, compare=False)


@dataclass(frozen=True)
class WorkTreeEntry:
    path: str
    size: int | None
    modified_nanoseconds: int | None


@dataclass(frozen=True)
class RepositorySnapshot:
    places: RepositoryPlaces
    head: str
    head_file: str
    refs: str
    configuration: str
    index: IndexState | None
    work_tree: tuple[WorkTreeEntry, ...]
    executable_hooks: frozenset[str]


@dataclass(frozen=True)
class _PlacesAnswer:
    places: RepositoryPlaces
    head: str
    hooks_directories: tuple[str, ...]


def _lines_and_head(answer: subprocess.CompletedProcess[str] | None) -> tuple[list[str], str] | None:
    if answer is None or answer.returncode not in (0, _UNBORN_HEAD_EXIT):
        return None
    lines = answer.stdout.split("\n")
    if lines.pop() != "":
        return None
    head = lines.pop() if answer.returncode == 0 and lines else ""
    if (answer.returncode == 0) != bool(_OBJECT_ID.fullmatch(head)):
        return None
    return (lines, head) if len(lines) in (_FIXED_LINES, _FIXED_LINES + 1) else None


def _places(lines: list[str]) -> RepositoryPlaces | None:
    is_bare = _FLAGS.get(lines[0])
    ref_format, object_format = _REF_FORMAT_ANSWERS.get(lines[2]), lines[3]
    git_dir, common_dir, index_path, object_directory = lines[6:_FIXED_LINES]
    if is_bare is None or ref_format is None or object_format not in _OBJECT_ID_BYTES:
        return None
    if not all(os.path.isabs(place) for place in (git_dir, common_dir, index_path, object_directory)):
        return None
    way_up = lines[_FIXED_LINES] if len(lines) > _FIXED_LINES else None
    return RepositoryPlaces(
        is_bare, ref_format, object_format, git_dir, common_dir, index_path, object_directory, way_up
    )


def _hooks_directories(lines: list[str], way_up: str | None) -> tuple[str, ...] | None:
    is_inside_work_tree = _FLAGS.get(lines[1])
    told_hooks_path, hooks_directory = lines[4:6]
    if is_inside_work_tree is None or not os.path.isabs(hooks_directory):
        return None
    if is_inside_work_tree or way_up is None:
        return (hooks_directory,)
    # why: outside the work tree a command that needs it moves to its top before a relative core.hooksPath is
    # why: looked up, while rev-parse and fetch stay where they were started, so both places can hold the hook
    beside_the_work_tree = os.path.join(way_up, told_hooks_path)
    return (hooks_directory, beside_the_work_tree) if os.path.isabs(beside_the_work_tree) else None


def _places_answer(answer: subprocess.CompletedProcess[str] | None) -> _PlacesAnswer | None:
    told = _lines_and_head(answer)
    if told is None:
        return None
    lines, head = told
    places = _places(lines)
    if places is None or len(head) not in (0, 2 * _OBJECT_ID_BYTES[places.object_format]):
        return None
    hooks_directories = _hooks_directories(lines, places.way_up_to_the_work_tree)
    return None if hooks_directories is None else _PlacesAnswer(places, head, hooks_directories)


def _text_or_nothing(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="surrogateescape") as file:
            return file.read()
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return None


def _ref_as_stored(places: RepositoryPlaces, ref_name: str) -> str | None:
    if not ref_name.startswith(_REF_NAMESPACE) or ".." in ref_name.split("/"):
        return None
    for directory in (places.git_dir, places.common_dir):
        loose = _text_or_nothing(os.path.join(directory, ref_name))
        if loose is not None:
            return loose.strip()
    packed = _text_or_nothing(os.path.join(places.common_dir, _PACKED_REFS)) or ""
    for line in packed.splitlines():
        object_id, _, name = line.partition(" ")
        if name == ref_name:
            return object_id
    return ""


# why: a runner may run git on another filesystem; the files read here must be the ones git answered from
def _head_file_agrees(places: RepositoryPlaces, head_file: str, head: str) -> bool:
    if places.ref_format == _REFTABLE:
        return os.path.isfile(os.path.join(places.common_dir, _REFTABLE_LIST))
    pointed_at = head_file.strip()
    if not pointed_at.startswith(SYMBOLIC_REF_PREFIX):
        return bool(head) and pointed_at == head
    return _ref_as_stored(places, pointed_at.removeprefix(SYMBOLIC_REF_PREFIX).strip()) == head


def _file_states(path: str, name: str, followed: frozenset[str] = frozenset()) -> Iterator[tuple[str, str]]:
    try:
        status = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return
    if stat.S_ISLNK(status.st_mode):
        yield name, f"link to {os.readlink(path)}"
        # why: git reads and writes through the link, so what moved behind it shows only in what it points at;
        # why: a link back to a place already followed would never end
        pointed_at = os.path.realpath(path)
        if pointed_at not in followed:
            yield from _file_states(pointed_at, name, followed | {pointed_at})
    elif stat.S_ISDIR(status.st_mode):
        for child in sorted(os.listdir(path)):
            yield from _file_states(os.path.join(path, child), f"{name}/{child}", followed)
    elif stat.S_ISREG(status.st_mode):
        with open(path, "rb") as file:
            yield name, hashlib.sha256(file.read()).hexdigest()
    else:
        yield name, "no regular file"


def _digest(directories: Sequence[str], names: Sequence[str]) -> str:
    states = [
        (position, state)
        for position, directory in enumerate(directories)
        for name in names
        for state in _file_states(os.path.join(directory, name), name)
    ]
    return hashlib.sha256(repr(states).encode("utf-8", "surrogateescape")).hexdigest()


def _read_shared_index_content(beside_the_index: str, content: bytes | None, object_id_bytes: int) -> bytes | None:
    if content is None:
        return None
    oid = shared_index_oid(content, object_id_bytes)
    if oid is None:
        return None
    try:
        with open(os.path.join(beside_the_index, f"{_SHARED_INDEX_PREFIX}{oid}"), "rb") as file:
            return file.read()
    except (FileNotFoundError, NotADirectoryError):
        return None


def _index_state(places: RepositoryPlaces) -> IndexState:
    index_mtime_ns: int | None = None
    try:
        with open(places.index_path, "rb") as file:
            content: bytes | None = file.read()
            index_mtime_ns = os.fstat(file.fileno()).st_mtime_ns
    except (FileNotFoundError, NotADirectoryError):
        content = None
    beside_the_index = os.path.dirname(places.index_path)
    try:
        shared = sorted(name for name in os.listdir(beside_the_index) if name.startswith(_SHARED_INDEX_PREFIX))
    except (FileNotFoundError, NotADirectoryError):
        shared = []
    shared_index = _digest([beside_the_index], shared) if shared else ""
    object_id_bytes = _OBJECT_ID_BYTES[places.object_format]
    shared_content = _read_shared_index_content(beside_the_index, content, object_id_bytes)
    return IndexState(content, shared_index, object_id_bytes, shared_content, index_mtime_ns)


def _entries(index: IndexState) -> tuple[bytes, ...] | None:
    if index.shared_index:
        return None
    return () if index.content is None else staged_entries(index.content, index.object_id_bytes)


def index_entries(index: IndexState | None) -> list[IndexEntry] | None:
    if index is None:
        return None
    if index.content is None:
        return []
    return decoded_index_entries(index.content, index.object_id_bytes, index.shared_index_content)


def index_is_unchanged(before: IndexState | None, after: IndexState | None) -> bool:
    if before == after:
        return True
    if before is None or after is None:
        return False
    # why: git rewrites the index file with refreshed file times also when a failed command staged nothing
    entries_before = _entries(before)
    return entries_before is not None and entries_before == _entries(after)


def _work_tree_entry(root: str, path: str) -> WorkTreeEntry:
    try:
        status = os.lstat(os.path.join(root, path))
    except (FileNotFoundError, NotADirectoryError):
        return WorkTreeEntry(path, None, None)
    return WorkTreeEntry(path, status.st_size, status.st_mtime_ns)


def _work_tree(read: GitRead, global_options: list[str], places: RepositoryPlaces) -> tuple[WorkTreeEntry, ...] | None:
    if places.way_up_to_the_work_tree is None:
        return None
    root = (read_listing(read, global_options, WORK_TREE_ROOT_READ) or "").removesuffix("\n")
    if not os.path.isabs(root) or not os.path.isdir(root):
        return None
    listing = read_listing(read, global_options, (*WORK_TREE_LISTING_UNDER, root))
    if listing is None:
        return None
    listed_paths = sorted(set(filter(None, listing.split("\0"))))
    return tuple(_work_tree_entry(root, path) for path in listed_paths)


def _with_file_reads(answered: _PlacesAnswer, work_tree: tuple[WorkTreeEntry, ...]) -> RepositorySnapshot | None:
    places = answered.places
    head_file = _text_or_nothing(os.path.join(places.git_dir, "HEAD"))
    if head_file is None or not _head_file_agrees(places, head_file, answered.head):
        return None
    storage = list(dict.fromkeys((places.common_dir, places.git_dir)))
    return RepositorySnapshot(
        places,
        answered.head,
        head_file,
        refs=_digest(storage, _REF_STORAGE),
        configuration=_digest(storage, _CONFIGURATION_FILES),
        index=None if places.is_bare else _index_state(places),
        work_tree=work_tree,
        executable_hooks=executable_hooks(answered.hooks_directories),
    )


def read_record(read: GitRead, global_options: list[str], lists_the_work_tree: bool) -> RepositorySnapshot | None:
    answered = _places_answer(read_answer(read, global_options, REPOSITORY_PLACES_READ))
    if answered is None:
        return None
    try:
        work_tree = _work_tree(read, global_options, answered.places) if lists_the_work_tree else ()
        return None if work_tree is None else _with_file_reads(answered, work_tree)
    except OSError:
        return None
