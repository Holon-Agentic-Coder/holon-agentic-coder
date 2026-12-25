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

_STANDARD_INPUT_OPTIONS = frozenset({"--stdin", "--batch", "--batch-check", "--batch-command"})
_OPTIONS_NAMING_A_FILE = frozenset({"-F", "--file", "--pathspec-from-file"})
_STANDARD_INPUT_AS_FILE = "-"
_ATTACHED_STANDARD_INPUT_FILE = "-F-"
_END_OF_OPTIONS = "--"

_REWRITTEN_OUTPUT_OPTIONS = {
    "archive": ("-o", "--output"),
    "diff": ("--output",),
    "diff-tree": ("--output",),
    "log": ("--output",),
    "show": ("--output",),
}
_ATTACHED_ARCHIVE_OUTPUT = "-o"
_OUTPUT_OPTION_PREFIX = "--output"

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


def _options_before_paths(arguments: Sequence[str]) -> list[str]:
    options = list(arguments)
    return options[: options.index(_END_OF_OPTIONS)] if _END_OF_OPTIONS in options else options


def reads_standard_input(arguments: Sequence[str]) -> bool:
    options = _options_before_paths(arguments)
    for position, token in enumerate(options):
        option, assigned, value = token.partition("=")
        if option in _STANDARD_INPUT_OPTIONS or token == _ATTACHED_STANDARD_INPUT_FILE:
            return True
        named_file = value if assigned else "".join(options[position + 1 : position + 2])
        if option in _OPTIONS_NAMING_A_FILE and named_file == _STANDARD_INPUT_AS_FILE:
            return True
    return False


def _told_output_files(subcommand: str, arguments: Sequence[str]) -> list[str] | None:
    rewritten_options = _REWRITTEN_OUTPUT_OPTIONS.get(subcommand, ())
    told_files: list[str] = []
    tokens = iter(_options_before_paths(arguments))
    for token in tokens:
        option, assigned, value = token.partition("=")
        if token in rewritten_options:
            told_files.append(next(tokens, ""))
        elif assigned and option in rewritten_options:
            told_files.append(value)
        elif token.startswith(_OUTPUT_OPTION_PREFIX):
            return None
        elif _ATTACHED_ARCHIVE_OUTPUT in rewritten_options and token.startswith(_ATTACHED_ARCHIVE_OUTPUT):
            told_files.append(token.removeprefix(_ATTACHED_ARCHIVE_OUTPUT))
    return told_files


def reader_rewrites_at_most_one_told_file(subcommand: str, arguments: Sequence[str]) -> bool:
    told_files = _told_output_files(subcommand, arguments)
    return told_files is not None and len(told_files) <= 1


def subprocess_probe(cwd: str | None, env: Mapping[str, str] | None, timeout: float | None = None) -> GitProbe:
    def read(command: list[str]) -> subprocess.CompletedProcess[str] | None:
        try:
            return subprocess.run(
                command, cwd=cwd, env=env, capture_output=True, text=True, check=False, timeout=timeout
            )
        # why: a zero-terminated listing holds raw path bytes; a path that is not text makes the read unusable
        except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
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
        except (OSError, subprocess.SubprocessError, RuntimeError, UnicodeDecodeError):
            return None

    return GitProbe(read, cwd)


def read_answer(
    read: GitRead, global_options: list[str], arguments: Sequence[str]
) -> subprocess.CompletedProcess[str] | None:
    result = read(["git", *global_options, *arguments])
    if result is None or not isinstance(getattr(result, "stdout", None), str):
        return None
    return result


def read_listing(read: GitRead, global_options: list[str], arguments: Sequence[str]) -> str | None:
    result = read_answer(read, global_options, arguments)
    return result.stdout if result is not None and result.returncode == 0 else None


def read_head(read: GitRead, global_options: list[str]) -> str | None:
    result = read_answer(read, global_options, _HEAD_READ)
    if result is None:
        return None
    if result.returncode == 0:
        return result.stdout.strip()
    return "" if result.returncode == 1 and not result.stdout.strip() else None


def _proof_value(probe: GitProbe, global_options: list[str], read_arguments: tuple[str, ...]) -> str | None:
    if read_arguments == _HEAD_READ:
        return read_head(probe.read, global_options)
    return read_listing(probe.read, global_options, read_arguments)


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
