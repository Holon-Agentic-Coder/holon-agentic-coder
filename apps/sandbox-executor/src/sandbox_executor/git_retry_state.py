from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

GitRead = Callable[[list[str]], "subprocess.CompletedProcess[str] | None"]

_GLOBAL_OPTIONS_WITH_VALUE = frozenset({"-C", "-c", "--git-dir", "--work-tree"})
_GLOBAL_FLAGS = frozenset({"--no-pager", "--literal-pathspecs", "--no-optional-locks", "--bare"})
_GLOBAL_OPTION_ASSIGNMENTS = ("--git-dir=", "--work-tree=")

READ_ONLY_SUBCOMMANDS = frozenset(
    {
        "diff",
        "diff-tree",
        "log",
        "show",
        "status",
        "rev-parse",
        "rev-list",
        "cat-file",
        "ls-tree",
        "ls-files",
        "merge-base",
        "archive",
    }
)

_CLONE_VALUE_OPTIONS = frozenset(
    {
        "-b",
        "--branch",
        "-o",
        "--origin",
        "--depth",
        "--reference",
        "--reference-if-able",
        "-c",
        "--config",
        "--template",
        "--separate-git-dir",
        "--filter",
        "-j",
        "--jobs",
        "-u",
        "--upload-pack",
        "--shallow-since",
        "--shallow-exclude",
        "--server-option",
    }
)
_CLONE_FLAGS = frozenset(
    {
        "-q",
        "--quiet",
        "-v",
        "--verbose",
        "--progress",
        "-n",
        "--no-checkout",
        "--bare",
        "--mirror",
        "-l",
        "--local",
        "--no-local",
        "--no-hardlinks",
        "-s",
        "--shared",
        "--dissociate",
        "--single-branch",
        "--no-single-branch",
        "--no-tags",
        "--tags",
        "--recurse-submodules",
        "--shallow-submodules",
        "--no-shallow-submodules",
        "--remote-submodules",
        "--no-remote-submodules",
        "--sparse",
        "--also-filter-submodules",
        "--reject-shallow",
        "--no-reject-shallow",
    }
)

_UNREADABLE_PROOF = "the proof could not be read"
_HEAD_READ = ("rev-parse", "--verify", "-q", "HEAD")
_INDEX_LISTING = ("ls-files", "--stage")
_REF_LISTING = ("for-each-ref", "--format=%(objectname) %(refname)")
_WORK_TREE_LISTING = ("ls-files", "--modified", "--deleted", "--others", "--exclude-standard")
_PROOF_READS = {
    "commit": (_HEAD_READ,),
    "add": (_INDEX_LISTING,),
    "fetch": (_HEAD_READ, _REF_LISTING),
    "checkout": (_HEAD_READ, _INDEX_LISTING, _WORK_TREE_LISTING),
}
_CHANGED_REASONS = {
    "commit": "git commit moved HEAD without matching the index",
    "add": "git add changed the index",
    "fetch": "git fetch changed HEAD or a ref",
    "checkout": "git checkout --detach changed HEAD, the index or the work tree",
}
CLONE_DESTINATION_EXISTS = "the clone destination exists"
CLONE_DESTINATION_UNKNOWN = "the clone destination cannot be told from the arguments"


@dataclass(frozen=True)
class GitProbe:
    read: GitRead
    cwd: str | None


@dataclass(frozen=True)
class RetryProof:
    values: tuple[str, ...]
    refusal: str | None = None


@dataclass(frozen=True)
class SplitCommand:
    global_options: list[str]
    subcommand: str
    arguments: list[str]


def split_global_options(command: Sequence[str]) -> SplitCommand | None:
    if list(command[:1]) != ["git"]:
        return None
    index = 1
    while index < len(command):
        token = command[index]
        if token in _GLOBAL_OPTIONS_WITH_VALUE:
            index += 2
        elif token in _GLOBAL_FLAGS or token.startswith(_GLOBAL_OPTION_ASSIGNMENTS):
            index += 1
        elif token.startswith("-"):
            return None
        else:
            return SplitCommand(list(command[1:index]), token, list(command[index + 1 :]))
    return None


def subprocess_probe(cwd: str | None, env: Mapping[str, str] | None, timeout: float | None = None) -> GitProbe:
    def read(command: list[str]) -> subprocess.CompletedProcess[str] | None:
        try:
            return subprocess.run(
                command, cwd=cwd, env=env, capture_output=True, text=True, check=False, timeout=timeout
            )
        except (OSError, subprocess.SubprocessError):
            return None

    return GitProbe(read, cwd)


_GIT_FATAL_EXIT = 128
_REDIRECTING_GIT_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)


def quiet_probe(
    cwd: str | None, env: Mapping[str, str] | None, fallback: GitRead, timeout: float | None = None
) -> GitProbe:
    # why: the stage runners drop these before running git; a proof read with them would see another repo or index
    clean_env = {
        name: value
        for name, value in (os.environ if env is None else env).items()
        if name not in _REDIRECTING_GIT_ENV_VARS
    }
    direct = subprocess_probe(cwd, clean_env, timeout).read

    # why: a runner may echo each command it runs; proofs read beside every write must not add lines to that output
    def read(command: list[str]) -> subprocess.CompletedProcess[str] | None:
        result = direct(command)
        if result is not None and result.returncode < _GIT_FATAL_EXIT:
            return result
        try:
            return fallback(command)
        except (OSError, subprocess.SubprocessError, RuntimeError):
            return None

    return GitProbe(read, cwd)


def _read(probe: GitProbe, global_options: list[str], arguments: list[str]) -> subprocess.CompletedProcess[str] | None:
    result = probe.read(["git", *global_options, *arguments])
    if result is None or not isinstance(getattr(result, "stdout", None), str):
        return None
    return result


def _listing(probe: GitProbe, global_options: list[str], arguments: list[str]) -> str | None:
    result = _read(probe, global_options, arguments)
    return result.stdout if result is not None and result.returncode == 0 else None


def read_head(probe: GitProbe, global_options: list[str]) -> str | None:
    result = _read(probe, global_options, list(_HEAD_READ))
    if result is None:
        return None
    if result.returncode == 0:
        return result.stdout.strip()
    return "" if result.returncode == 1 and not result.stdout.strip() else None


def _proof_value(probe: GitProbe, global_options: list[str], read_arguments: tuple[str, ...]) -> str | None:
    if read_arguments == _HEAD_READ:
        return read_head(probe, global_options)
    return _listing(probe, global_options, list(read_arguments))


def _clone_proof(split: SplitCommand, probe: GitProbe) -> RetryProof:
    destination = clone_destination(split.arguments, probe.cwd, split.global_options)
    if destination is None:
        return RetryProof((), CLONE_DESTINATION_UNKNOWN)
    if destination.exists():
        return RetryProof((), CLONE_DESTINATION_EXISTS)
    return RetryProof(("absent",))


def _recorded_proof(split: SplitCommand, probe: GitProbe) -> RetryProof | None:
    if split.subcommand == "clone":
        return _clone_proof(split, probe)
    reads = _PROOF_READS.get(split.subcommand)
    if reads is None:
        return None
    values = [_proof_value(probe, split.global_options, read_arguments) for read_arguments in reads]
    if any(value is None for value in values):
        return None
    return RetryProof(tuple(value or "" for value in values))


def _clone_positionals(arguments: list[str]) -> list[str] | None:
    positionals: list[str] = []
    tokens = iter(arguments)
    for token in tokens:
        option = token.split("=", 1)[0]
        if token in _CLONE_VALUE_OPTIONS:
            next(tokens, None)
        elif option in _CLONE_VALUE_OPTIONS or option in _CLONE_FLAGS:
            continue
        elif token.startswith("-"):
            return None
        else:
            positionals.append(token)
    return positionals


def clone_destination(arguments: list[str], cwd: str | None, global_options: list[str]) -> Path | None:
    positionals = _clone_positionals(arguments)
    # why: with one positional git derives the directory name from the URL; guessing it could rerun into a left copy
    if positionals is None or len(positionals) != 2:
        return None
    base = Path(cwd or ".")
    for index, option in enumerate(global_options[:-1]):
        if option == "-C":
            base = base / global_options[index + 1]
    return base / positionals[1]


def record_before(command: Sequence[str], probe: GitProbe | None) -> RetryProof | None:
    split = split_global_options(command)
    if split is None:
        return None
    if split.subcommand in READ_ONLY_SUBCOMMANDS:
        return RetryProof(())
    if probe is None:
        return None
    return _recorded_proof(split, probe)


def retry_refusal(command: Sequence[str], before: RetryProof | None, probe: GitProbe | None) -> str | None:
    if before is None:
        return _UNREADABLE_PROOF
    if before.refusal is not None:
        return before.refusal
    after = record_before(command, probe)
    if after is None:
        return _UNREADABLE_PROOF
    if after.refusal is not None:
        return after.refusal
    if after.values == before.values:
        return None
    split = split_global_options(command)
    return _CHANGED_REASONS.get(split.subcommand if split else "", _UNREADABLE_PROOF)


def _has_expected_parent(probe: GitProbe, global_options: list[str], old_head: str) -> bool:
    parent = _read(probe, global_options, ["rev-parse", "--verify", "-q", "HEAD^1"])
    if parent is None:
        return False
    if old_head:
        return parent.returncode == 0 and parent.stdout.strip() == old_head
    parents = _listing(probe, global_options, ["rev-list", "--parents", "-n", "1", "HEAD"])
    return parent.returncode == 1 and parents is not None and len(parents.split()) == 1


def commit_landed(command: Sequence[str], before: RetryProof | None, probe: GitProbe | None) -> bool:
    split = split_global_options(command)
    if split is None or split.subcommand != "commit" or before is None or probe is None or len(before.values) != 1:
        return False
    old_head = before.values[0]
    new_head = read_head(probe, split.global_options)
    if not new_head or new_head == old_head:
        return False
    if not _has_expected_parent(probe, split.global_options, old_head):
        return False
    # why: the goal names diff-index --cached against the new HEAD as the proof that its tree is the index tree
    index_matches = _read(probe, split.global_options, ["diff-index", "--cached", "--quiet", "HEAD"])
    return index_matches is not None and index_matches.returncode == 0
