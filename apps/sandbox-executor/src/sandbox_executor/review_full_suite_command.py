from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field

FULL_SUITE = "ran the full test suite"
UNCHECKED = "could not be checked"
PLAIN_FORM = "[uv run [--frozen]] pytest <test files (test_*.py or *_test.py) or their :: node ids> [plain flags]"
READ_ONLY_PROGRAMS = frozenset(
    {"grep", "rg", "cat", "head", "tail", "wc", "ls", "echo", "printf", "cd", "pwd", "mkdir", "set", "true"}
)
READ_ONLY_GIT = frozenset({"log", "show", "diff", "grep", "status", "blame"})
READ_ONLY_PREFIXES = (("env", "-i"), ("xargs", "-0"), ("env",), ("xargs",))
PLAIN_FLAGS = frozenset({"-q", "-v", "-vv", "-x", "-s", "--collect-only", "--co", "--help", "-h", "--version"})
PLAIN_VALUE_FLAGS = frozenset({"-k", "-m", "-n", "--dist", "--maxfail", "--tb"})
TEST_MENTION = re.compile(r"\b(?:pytest|jest|vitest|unittest|tox|nox)\b")

_RUNS_NO_TESTS = frozenset({"--collect-only", "--co", "--help", "-h", "--version"})
_TOKEN_RE = re.compile(
    r"[ \t\r]+|\\\n|#[^\n]*|(?P<redirect>\d*(?:<<<|<<-?|&>>?|>>|>\||>&|<&|<>|[<>]))"
    r"|(?P<operator>&&|\|\||;;|[;&|()\n])"
    r"""|(?P<word>(?:[^\s;&|()<>'"\\`$]|\\.|'[^']*'|"(?:\\.|[^"\\])*"|`[^`]*`|\$\([^)]*\)|\$)+)"""
)
_QUOTED_RE = re.compile(r"""'([^']*)'|"((?:\\.|[^"\\])*)"|\\(.)""", re.S)
_QUOTED_CONTENT = r"\1\2\3"
_HEREDOC_RE = re.compile(r"(?<!<)<<-?\s*(['\"]?)([A-Za-z_][\w.-]*)\1")
_EXPANSION_RE = re.compile(r"[$`]")
_SHELLS = frozenset({"sh", "bash", "zsh"})
_SHELL_SCRIPT_FLAG_RE = re.compile(r"^-[A-Za-z]*c[A-Za-z]*$")
_TEST_FILE_RE = re.compile(r"(?:[\w.-]+/)*(?:test_[\w-]*|[\w-]+_test)\.py(?:::\S+)?")
_DIRECTORY_FLAG = {"make": "-C", "task": "-d"}
_PACKAGE_MANAGERS = frozenset({"npm", "pnpm", "yarn", "bun"})


@dataclass
class _Segment:
    raw: list[str] = field(default_factory=list)
    words: list[str] = field(default_factory=list)
    piped_in: bool = False
    piped_out: bool = False
    writes: bool = False
    bodies: list[str] = field(default_factory=list)


def command_refusal(command: str) -> str | None:
    segments = _segments(*_split_heredoc_bodies(command))
    if segments is None:
        return f"{UNCHECKED} (the command could not be split into segments)"
    read_only = _read_only_flags(segments)
    passes = [flag or not each.raw or _plain_form(each) for flag, each in zip(read_only, segments, strict=True)]
    for at, segment in enumerate(segments):
        writer = segment.words[:1] == ["tee"] or (segment.words == ["cat"] and segment.writes)
        bodies = [] if writer and not segment.piped_out and all(passes[:at] + passes[at + 1 :]) else segment.bodies
        if reason := _segment_refusal(segment, read_only[at]) or next(filter(None, map(command_refusal, bodies)), None):
            return reason
    return None


# why: a heredoc body is data unless something reads it as a script, so it is kept apart from the command.
def _split_heredoc_bodies(command: str) -> tuple[str, list[str], bool]:
    kept, bodies, delimiters = [], [], []
    for line in (lines := command.splitlines()):
        if delimiters and line.strip() == delimiters[0]:
            delimiters.pop(0)
        elif delimiters:
            bodies[-len(delimiters)].append(line)
        else:
            kept.append(line)
            delimiters = [match[2] for match in _HEREDOC_RE.finditer(line)]
            bodies.extend([] for _ in delimiters)
    return "\n".join(kept), ["\n".join(body) for body in bodies], len(kept) < len(lines)


# why: a quoted <<WORD (grep "<<EOF" src) is no heredoc, but a swallowed line with no heredoc to own it is unsafe.
def _segments(script: str, bodies: list[str], swallowed: bool) -> list[_Segment] | None:
    matches = list(_TOKEN_RE.finditer(script))
    if sum(len(match[0]) for match in matches) != len(script):
        return None
    tokens = ((match.lastgroup, match[0]) for match in matches if match.lastgroup)
    pending, segments = iter(bodies), [_Segment()]
    for kind, text in tokens:
        segment = segments[-1]
        if kind == "operator":
            segment.piped_out = text == "|"
            segments.append(_Segment(piped_in=segment.piped_out))
        elif kind == "word":
            segment.raw.append(text)
            segment.words.append(_QUOTED_RE.sub(_QUOTED_CONTENT, text))
        elif not _redirect(segment, text.lstrip("0123456789"), next(tokens, ("", "")), pending):
            return None
    return None if swallowed and next(pending, None) is not None else segments


# why: a here-string is checked like a heredoc body, and a heredoc with no body left means the split went wrong.
def _redirect(segment: _Segment, operator: str, target: tuple[str, str], pending: Iterator[str]) -> bool:
    heredoc = operator in ("<<", "<<-")
    here_string = _QUOTED_RE.sub(_QUOTED_CONTENT, target[1]) if operator == "<<<" else None
    body = next(pending, None) if heredoc else here_string
    segment.bodies.extend([] if body is None else [body])
    segment.writes |= ">" in operator and not operator.endswith("&")
    return target[0] == "word" and not (heredoc and body is None)


def _read_only_flags(segments: list[_Segment]) -> list[bool]:
    flags = [True]
    for segment in reversed(segments):
        flags.insert(0, _read_only(segment) and (flags[0] or not segment.piped_out))
    return flags[:-1]


def _read_only(segment: _Segment) -> bool:
    words = segment.words
    prefix = next((len(prefix) for prefix in READ_ONLY_PREFIXES if tuple(words[: len(prefix)]) == prefix), 0)
    words = words[prefix:]
    if not words or any("$(" in raw or "`" in raw for raw in segment.raw):
        return False
    if words[0] == "rg":
        return not any(word == "--pre" or word.startswith("--pre=") for word in words)
    return words[0] in READ_ONLY_PROGRAMS or (words[0] == "git" and words[1:2] != [] and words[1] in READ_ONLY_GIT)


def _segment_refusal(segment: _Segment, read_only: bool) -> str | None:
    words = segment.words
    if read_only or not words:
        return None
    program = words[0].rsplit("/", 1)[-1]
    script = " ".join(segment.raw[1:]) if program == "eval" else _inline_script(segment, program)
    script_text = "" if script is None else _QUOTED_RE.sub(_QUOTED_CONTENT, script)
    if script is not None and (not script_text.strip() or _EXPANSION_RE.search(script)):
        return f"{UNCHECKED} (a -c or eval script is missing or built from an expansion)"
    if script is not None and (program == "eval" or program in _SHELLS):
        return command_refusal(script_text)
    operand = next((word for word in words[1:] if word == "-" or not word.startswith("-")), "-")
    if segment.piped_in and (program in _SHELLS or program.startswith("python")) and operand == "-":
        return f"{UNCHECKED} (a shell or python reads its script from a pipe)"
    parts = " ".join(words).split()
    mentions = any(_names_a_test_run(part.rsplit("/", 1)[-1], parts[at + 1 :]) for at, part in enumerate(parts))
    return FULL_SUITE if mentions and not _plain_form(segment) else None


def _inline_script(segment: _Segment, program: str) -> str | None:
    for at, word in enumerate(segment.words[1:], start=1):
        if word == "-c" or (program in _SHELLS and _SHELL_SCRIPT_FLAG_RE.match(word)):
            return next((raw for raw in segment.raw[at + 1 :] if not raw.startswith(("-", "+"))), "")
    return None


# why: a word after make -C or task -d is a directory, so make -C test lint names no test target.
def _names_a_test_run(program: str, rest: list[str]) -> bool:
    directories = {at + 1 for at, word in enumerate(rest) if word == _DIRECTORY_FLAG.get(program)}
    targets = [word for at, word in enumerate(rest) if at not in directories] if program in _DIRECTORY_FLAG else []
    scripts = [word for word in rest if word not in ("run", "run-script")][:1] if program in _PACKAGE_MANAGERS else []
    return TEST_MENTION.search(program) is not None or any(word.startswith("test") for word in targets + scripts)


def _plain_form(segment: _Segment) -> bool:
    words = segment.words
    args = words[2 + (words[2:3] == ["--frozen"]) :] if words[:2] == ["uv", "run"] else words
    if args[:1] != ["pytest"] or any(map(_EXPANSION_RE.search, segment.raw)):
        return False
    selects, operands = False, iter(args[1:])
    for arg in operands:
        flag, inline, value = arg.partition("=")
        if flag in PLAIN_VALUE_FLAGS:
            value = value if inline else next(operands, "")
            selects |= flag in ("-k", "-m") and _selects(value)
        elif arg in PLAIN_FLAGS or _TEST_FILE_RE.fullmatch(arg):
            selects |= arg not in PLAIN_FLAGS or arg in _RUNS_NO_TESTS
        else:
            return False
    return selects


# why: an empty, bracketed or exclusion-only expression keeps nearly every test, so only a positive term selects.
def _selects(expression: str) -> bool:
    alternatives = re.split(r"\s+or\s+", expression.strip())
    positive = all(any(term.split()[:1] != ["not"] for term in re.split(r"\s+and\s+", alt)) for alt in alternatives)
    return bool(expression.strip()) and not {"(", ")"} & set(expression) and positive
