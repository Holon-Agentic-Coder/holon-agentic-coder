from __future__ import annotations

import posixpath
import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from sandbox_executor.review_command_words import program_index
from sandbox_executor.review_test_selection import ADDOPTS, addopts_arguments, narrows_tests

FULL_SUITE = "ran the full test suite"
PYTEST_SPELLINGS = frozenset({"pytest", "py.test"})
PYTEST_RUN = "pytest"
TEST_TASK_RUN = "test task"
TEST_TASKS = ("task test", "make test", "npm test", "pnpm test", "yarn test", "bun test")
READ_ONLY_PROGRAMS = frozenset(
    {"grep", "rg", "cat", "head", "tail", "wc", "ls", "echo", "printf", "cd", "pwd", "mkdir", "set", "true"}
    | {"find", "which", "stat", "file", "type"}
)
READ_ONLY_GIT = frozenset({"log", "show", "diff", "grep", "status", "blame"})
READ_ONLY_PREFIXES = (("env", "-i"), ("xargs", "-0"), ("env",), ("xargs",))
_TOKEN_RE = re.compile(
    r"[ \t\r]+|\\\n|#[^\n]*|(?P<redirect>\d*(?:<<<|<<-?|&>>?|>>|>\||>&|<&|<>|[<>]))"
    r"|(?P<operator>&&|\|\||;;|[;&|()\n])"
    r"""|(?P<word>(?:[^\s;&|()<>'"\\`$]|\\.|'[^']*'|"(?:\\[\s\S]|[^"\\])*"|`[^`]*`|\$\([^)]*\)|\$)+)"""
)
_QUOTED_RE = re.compile(r"""'([^']*)'|"((?:\\.|[^"\\])*)"|\\(.)""", re.S)
_DOUBLE_QUOTE_ESCAPE_RE = re.compile(r'\\(["\\$`\n])')
_UNREADABLE_TOKEN_RE = re.compile(
    r"[ \t\r]+|\\\n|#[^\n]*|(?P<operator>&&|\|\||;;|[;&|()\n])"
    r"""|(?P<word>(?:'[^']*'|"(?:\\[\s\S]|[^"\\])*"|\\.|[^\s;&|()\n'"\\]+|['"\\])+)"""
)
_STRIP_QUOTES = str.maketrans("", "", "'\"`")
_HEREDOC_RE = re.compile(r"(?<!<)<<-?\s*(['\"]?)([A-Za-z_][\w.-]*)\1")
_PYTEST_MODULE_RE = re.compile(r"-m\s*(?:pytest|py\.test)")
_SHELLS = frozenset({"sh", "bash", "zsh"})
_SHELL_SCRIPT_FLAG_RE = re.compile(r"-[A-Za-z]*c[A-Za-z]*")
_DIRECTORY_FLAGS = {"make": ("-C", "--directory"), "task": ("-d", "--dir")}
_PACKAGE_MANAGERS = frozenset({"npm", "pnpm", "yarn", "bun"})


@dataclass
class _Segment:
    raw: list[str] = field(default_factory=list)
    words: list[str] = field(default_factory=list)
    piped_out: bool = False


def kind_of_test_run(words: Sequence[str]) -> str | None:
    if pytest_arguments(words) is not None:
        return PYTEST_RUN
    return TEST_TASK_RUN if _is_test_task(words) else None


# why: a read-only command only mentions what it names, so only the other segments act; -c and eval scripts act too.
def acting_segments(command: str) -> list[list[str]]:
    segments = _segments(_without_heredoc_bodies(command))
    return [] if segments is None else _acting_from_segments(segments)


def _acting_from_segments(segments: list[_Segment]) -> list[list[str]]:
    acting: list[list[str]] = []
    for segment, read_only in zip(segments, _read_only_flags(segments), strict=True):
        if read_only or not segment.words:
            continue
        acting.append(segment.words)
        script = _inline_script(segment.words)
        if script:
            acting.extend(_inline_acting_segments(script))
    return acting


def _inline_acting_segments(script: str) -> list[list[str]]:
    segments = _segments(_without_heredoc_bodies(script))
    return _unreadable_script_segments(script) if segments is None else _acting_from_segments(segments)


def _unreadable_script_segments(script: str) -> list[list[str]]:
    parts: list[list[str]] = [[]]
    for token in _UNREADABLE_TOKEN_RE.finditer(_without_heredoc_bodies(script)):
        if token.lastgroup == "operator":
            parts.append([])
        elif token.lastgroup == "word":
            word = _QUOTED_RE.sub(_unquote_token, token[0]).translate(_STRIP_QUOTES)
            if word:
                parts[-1].append(word)
    found: list[list[str]] = []
    for words in parts:
        match = next((words[at:] for at in range(len(words)) if runs_full_suite(words[at:])), None)
        if match is not None:
            found.append(match)
    return found


def pytest_arguments(words: Sequence[str]) -> list[str] | None:
    at = program_index(words)
    if at is None:
        return None
    program, rest = posixpath.basename(words[at]), list(words[at + 1 :])
    if program.startswith("python") and rest[:1] != [] and _PYTEST_MODULE_RE.fullmatch(rest[0]):
        rest = rest[1:]
    elif program not in PYTEST_SPELLINGS:
        return None
    settings = [word for word in words[:at] if word.startswith(f"{ADDOPTS}=")]
    return [*(addopts_arguments(settings[-1]) if settings else []), *rest]


def runs_full_suite(words: Sequence[str]) -> bool:
    arguments = pytest_arguments(words)
    return _is_test_task(words) if arguments is None else not narrows_tests(arguments)


def _is_test_task(words: Sequence[str]) -> bool:
    at = program_index(words)
    if at is None:
        return False
    program, rest = posixpath.basename(words[at]), words[at + 1 :]
    directories = {at + 1 for at, word in enumerate(rest) if word in _DIRECTORY_FLAGS.get(program, ())}
    targets = [word for at, word in enumerate(rest) if at not in directories] if program in _DIRECTORY_FLAGS else []
    scripts = [word for word in rest if word not in ("run", "run-script")][:1] if program in _PACKAGE_MANAGERS else []
    return any(word.startswith("test") for word in targets + scripts)


def _inline_script(words: Sequence[str]) -> str | None:
    program = posixpath.basename(words[0])
    if program == "eval":
        return " ".join(words[1:])
    if program not in _SHELLS:
        return None
    flag = next((at for at, word in enumerate(words) if _SHELL_SCRIPT_FLAG_RE.fullmatch(word)), None)
    return None if flag is None else next((word for word in words[flag + 1 :] if not word.startswith("-")), None)


# why: a heredoc body is data unless something reads it as a script, and the guard sees any test that script runs.
def _without_heredoc_bodies(command: str) -> str:
    kept: list[str] = []
    delimiters: list[str] = []
    for line in command.splitlines():
        if delimiters:
            delimiters = delimiters[1:] if line.strip() == delimiters[0] else delimiters
            continue
        kept.append(line)
        delimiters = [match[2] for match in _HEREDOC_RE.finditer(line)]
    return "\n".join(kept)


def _unquote_double(match: re.Match[str]) -> str:
    return "" if match[1] == "\n" else match[1]


def _unquote_token(match: re.Match[str]) -> str:
    if match[1] is not None:
        return match[1]
    if match[2] is not None:
        return _DOUBLE_QUOTE_ESCAPE_RE.sub(_unquote_double, match[2])
    return match[3]


def _segments(script: str) -> list[_Segment] | None:
    matches = list(_TOKEN_RE.finditer(script))
    if sum(len(match[0]) for match in matches) != len(script):
        return None
    segments = [_Segment()]
    tokens = ((match.lastgroup, match[0]) for match in matches if match.lastgroup)
    for kind, text in tokens:
        if kind == "operator":
            segments[-1].piped_out = text == "|"
            segments.append(_Segment())
        elif kind == "word":
            segments[-1].raw.append(text)
            segments[-1].words.append(_QUOTED_RE.sub(_unquote_token, text))
        else:
            next(tokens, None)
    return segments


def _read_only_flags(segments: list[_Segment]) -> list[bool]:
    flags = [True]
    for segment in reversed(segments):
        flags.insert(0, _read_only(segment) and (flags[0] or not segment.piped_out))
    return flags[:-1]


def _read_only(segment: _Segment) -> bool:
    prefix = next((len(prefix) for prefix in READ_ONLY_PREFIXES if tuple(segment.words[: len(prefix)]) == prefix), 0)
    words = segment.words[prefix:]
    if not words or any("$(" in raw or "`" in raw for raw in segment.raw):
        return False
    if words[0] == "rg":
        return not any(word == "--pre" or word.startswith("--pre=") for word in words)
    return words[0] in READ_ONLY_PROGRAMS or (words[0] == "git" and words[1:2] != [] and words[1] in READ_ONLY_GIT)
