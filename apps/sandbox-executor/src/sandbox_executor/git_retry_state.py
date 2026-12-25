from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable, Iterator, Mapping, Sequence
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
_LONG_OPTIONS_NAMING_A_FILE = frozenset({"--file", "--pathspec-from-file"})
_STANDARD_INPUT_AS_FILE = "-"
# why: -F may end a cluster of short options and take the dash attached, as in -aF-, or as the next argument
_SHORT_OPTION_NAMING_A_FILE = re.compile(r"-[A-Za-z]*F(?P<attached_file>-?)")
# why: the letters after a commit option that takes a value are that value; -u and -S take theirs only attached
_COMMIT_FLAG_LETTERS = "[^-mFCctSu]*"
# why: an interactive mode asks on standard input; add -i is --interactive while commit -i is --include
_INTERACTIVE_OPTIONS = {
    "add": re.compile(r"--patch|--interactive|-[A-Za-z]*[pi][A-Za-z]*"),
    "commit": re.compile(rf"--patch|--interactive|-{_COMMIT_FLAG_LETTERS}p.*"),
}
# why: the argument after one of these is its value whatever it looks like, as in -m -p, -am -n or -m --
_COMMIT_OPTION_TAKING_THE_NEXT_ARGUMENT = re.compile(
    rf"-{_COMMIT_FLAG_LETTERS}[mFCct]|--(?:message|file|reuse-message|reedit-message|template|author|date|cleanup"
    r"|fixup|squash|trailer|pathspec-from-file)"
)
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

_HEAD_READ = ("rev-parse", "--verify", "-q", "HEAD")
CLONE_DESTINATION_EXISTS = "the clone destination exists"
CLONE_DESTINATION_UNKNOWN = "the clone destination cannot be told from the arguments"


@dataclass(frozen=True)
class GitProbe:
    read: GitRead
    cwd: str | None
    read_after_failure: GitRead | None = None

    def after_failure_reader(self) -> GitRead:
        return self.read_after_failure or self.read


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


def options_with_next_argument(subcommand: str, arguments: Sequence[str]) -> Iterator[tuple[str, str]]:
    position = 0
    while position < len(arguments) and arguments[position] != _END_OF_OPTIONS:
        option = arguments[position]
        yield option, "".join(arguments[position + 1 : position + 2])
        takes_the_next = subcommand == "commit" and _COMMIT_OPTION_TAKING_THE_NEXT_ARGUMENT.fullmatch(option)
        position += 2 if takes_the_next else 1


def _names_standard_input_as_file(token: str, next_token: str) -> bool:
    option, assigned, value = token.partition("=")
    if option in _LONG_OPTIONS_NAMING_A_FILE:
        return (value if assigned else next_token) == _STANDARD_INPUT_AS_FILE
    short_option = _SHORT_OPTION_NAMING_A_FILE.fullmatch(token)
    return short_option is not None and (short_option["attached_file"] or next_token) == _STANDARD_INPUT_AS_FILE


def reads_standard_input(subcommand: str, arguments: Sequence[str]) -> bool:
    interactive_option = _INTERACTIVE_OPTIONS.get(subcommand)
    for token, next_token in options_with_next_argument(subcommand, arguments):
        if token.partition("=")[0] in _STANDARD_INPUT_OPTIONS:
            return True
        if interactive_option is not None and interactive_option.fullmatch(token):
            return True
        if _names_standard_input_as_file(token, next_token):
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
            continue
        if assigned and option in rewritten_options:
            told_files.append(value)
            continue
        if token.startswith(_OUTPUT_OPTION_PREFIX):
            return None
        if _ATTACHED_ARCHIVE_OUTPUT in rewritten_options and token.startswith(_ATTACHED_ARCHIVE_OUTPUT):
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


def _agrees_as_handed(answer: subprocess.CompletedProcess[str], as_handed: GitRead | None, command: list[str]) -> bool:
    if as_handed is None:
        return True
    other = as_handed(command)
    return other is not None and (answer.returncode, answer.stdout) == (other.returncode, other.stdout)


def quiet_probe(
    cwd: str | None, env: Mapping[str, str] | None, fallback: GitRead, timeout: float | None = None
) -> GitProbe:
    def read_through_runner(command: list[str]) -> subprocess.CompletedProcess[str] | None:
        try:
            return fallback(command)
        except (OSError, subprocess.SubprocessError, RuntimeError, UnicodeDecodeError):
            return None

    # why: the stage runners drop these before running git; a proof read with them would see another repo or index
    handed_env = os.environ if env is None else env
    clean_env = {name: value for name, value in handed_env.items() if name not in _REDIRECTING_GIT_ENV_VARS}
    direct = subprocess_probe(cwd, clean_env, timeout).read
    # why: without a redirecting variable the handed environment answers as the clean one, so it is not read twice
    as_handed = subprocess_probe(cwd, env, timeout).read if len(clean_env) < len(handed_env) else None
    left_to_the_runner: list[list[str]] = []

    # why: a runner may echo each command it runs; proofs read beside every write must not add lines to that output
    def read(command: list[str]) -> subprocess.CompletedProcess[str] | None:
        result = None if left_to_the_runner else direct(command)
        if result is not None and result.returncode < _GIT_FATAL_EXIT and _agrees_as_handed(result, as_handed, command):
            return result
        # why: a runner may drop, keep or set these; the places are read first, and once the variables change an
        # why: answer only a read through the runner sees the repository its command saw
        left_to_the_runner.append(command)
        return read_through_runner(command)

    return GitProbe(read, cwd, read_through_runner)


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
