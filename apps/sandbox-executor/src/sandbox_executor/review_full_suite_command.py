from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field

from sandbox_executor import review_test_selection
from sandbox_executor.review_command_words import CANNOT_BE_JUDGED, command_word_refusal, written_targets
from sandbox_executor.review_test_selection import ADDOPTS, addopts_arguments, selects_tests

FULL_SUITE = "ran the full test suite"
UNCHECKED = CANNOT_BE_JUDGED
PLAIN_FLAGS = review_test_selection.PLAIN_FLAGS
PLAIN_VALUE_FLAGS = review_test_selection.PLAIN_VALUE_FLAGS
PLAIN_FORM = "[uv run [--frozen]] pytest <test files (test_*.py or *_test.py) or their :: node ids> [plain flags]"
READ_ONLY_PROGRAMS = frozenset(
    {"grep", "rg", "cat", "head", "tail", "wc", "ls", "echo", "printf", "cd", "pwd", "mkdir", "set", "true"}
)
READ_ONLY_GIT = frozenset({"log", "show", "diff", "grep", "status", "blame"})
READ_ONLY_PREFIXES = (("env", "-i"), ("xargs", "-0"), ("env",), ("xargs",))
TEST_RUNNERS = ("pytest", "jest", "vitest", "unit" + "test", "tox", "nox", "py.test")
TEST_MENTION = re.compile(rf"\b(?:{'|'.join(map(re.escape, TEST_RUNNERS))})\b")
_TOKEN_RE = re.compile(
    r"[ \t\r]+|\\\n|#[^\n]*|(?P<redirect>\d*(?:<<<|<<-?|&>>?|>>|>\||>&|<&|<>|[<>]))"
    r"|(?P<operator>&&|\|\||;;|[;&|()\n])"
    r"""|(?P<word>(?:[^\s;&|()<>'"\\`$]|\\.|'[^']*'|"(?:\\.|[^"\\])*"|`[^`]*`|\$\([^)]*\)|\$)+)"""
)
_QUOTED_RE = re.compile(r"""'([^']*)'|"((?:\\.|[^"\\])*)"|\\(.)""", re.S)
_QUOTED_CONTENT = r"\1\2\3"
_HEREDOC_RE = re.compile(r"(?<!<)<<-?\s*(['\"]?)([A-Za-z_][\w.-]*)\1")
_EXPANSION_RE = re.compile(r"[$`]")
_SUBSTITUTION_RE = re.compile(r"\$\((?!\()([^)]*)\)|`([^`]*)`")
_SINGLE_QUOTED_RE = re.compile(r"'[^']*'")
_SHELLS = frozenset({"sh", "bash", "zsh"})
_DIRECTORY_FLAGS = {"make": ("-C", "--directory"), "task": ("-d", "--dir")}
_PACKAGE_MANAGERS = frozenset({"npm", "pnpm", "yarn", "bun"})


@dataclass
class _Segment:
    raw: list[str] = field(default_factory=list)
    words: list[str] = field(default_factory=list)
    piped_in: bool = False
    piped_out: bool = False
    writes: bool = False
    bodies: list[str] = field(default_factory=list)
    substitutions: list[str] = field(default_factory=list)
    targets: list[str] = field(default_factory=list)


# why: the files a command writes are added to written, so a later segment or call that runs one is refused.
def command_refusal(command: str, written: set[str] | None = None) -> str | None:
    written = set() if written is None else written
    segments = _segments(*_split_heredoc_bodies(command))
    if segments is None:
        return f"{CANNOT_BE_JUDGED} (the command could not be split into segments)"
    read_only = _read_only_flags(segments)
    plain = [_plain_form(each, setting) for each, setting in zip(segments, _exported_addopts(segments), strict=True)]
    passes = [flag or not each.raw or form for flag, each, form in zip(read_only, segments, plain, strict=True)]
    for at, segment in enumerate(segments):
        others_pass = all(passes[:at] + passes[at + 1 :])
        if reason := (
            _segment_refusal(segment, read_only[at], plain[at], written)
            or _addopts_refusal(segment, plain[at + 1 :])
            or _script_refusal(segment, others_pass, written)
        ):
            return reason
        written.update(segment.targets, written_targets(segment.words))
    return None


def _script_refusal(segment: _Segment, others_pass: bool, written: set[str]) -> str | None:
    writer = segment.words[:1] == ["tee"] or (segment.words == ["cat"] and segment.writes)
    dropped = writer and not segment.piped_out and others_pass
    scripts = [*([] if dropped else segment.bodies), *segment.substitutions]
    return next(filter(None, (command_refusal(script, written) for script in scripts)), None)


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
    pending, segments = iter(bodies), [_Segment()]
    for kind, text in (tokens := ((match.lastgroup, match[0]) for match in matches if match.lastgroup)):
        segment = segments[-1]
        if kind == "operator":
            segment.piped_out = text == "|"
            segments.append(_Segment(piped_in=segment.piped_out))
        elif kind == "word":
            segment.raw.append(text)
            segment.words.append(_QUOTED_RE.sub(_QUOTED_CONTENT, text))
            segment.substitutions.extend(a or b for a, b in _SUBSTITUTION_RE.findall(_SINGLE_QUOTED_RE.sub("", text)))
        elif not _redirect(segment, text.lstrip("0123456789"), next(tokens, ("", "")), pending):
            return None
    return None if swallowed and next(pending, None) is not None else segments


def _redirect(segment: _Segment, operator: str, target: tuple[str, str], pending: Iterator[str]) -> bool:
    heredoc = operator in ("<<", "<<-")
    body = next(pending, None) if heredoc else _QUOTED_RE.sub(_QUOTED_CONTENT, target[1]) if operator == "<<<" else None
    segment.bodies.extend([] if body is None else [body])
    writes = ">" in operator and not operator.endswith("&")
    segment.writes |= writes
    segment.targets.extend([_QUOTED_RE.sub(_QUOTED_CONTENT, target[1])] if writes else [])
    return target[0] == "word" and not (heredoc and body is None)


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
    if words[0] == "set":
        return not _sets_positional_parameters(words[1:])
    return words[0] in READ_ONLY_PROGRAMS or (words[0] == "git" and words[1:2] != [] and words[1] in READ_ONLY_GIT)


def _sets_positional_parameters(arguments: list[str]) -> bool:
    previous = ["", *arguments]
    return any(
        word == "--" or (not word.startswith(("-", "+")) and before not in ("-o", "+o"))
        for before, word in zip(previous, arguments, strict=False)
    )


def _segment_refusal(segment: _Segment, read_only: bool, plain: bool, written: set[str]) -> str | None:
    words = segment.words
    if read_only or not words:
        return None
    program = words[0].rsplit("/", 1)[-1]
    script = " ".join(segment.raw[1:]) if program == "eval" else _inline_script(segment, program)
    script_text = "" if script is None else _QUOTED_RE.sub(_QUOTED_CONTENT, script)
    if script is not None and (not script_text.strip() or _EXPANSION_RE.search(script)):
        return f"{CANNOT_BE_JUDGED} (a -c or eval script is missing or built from an expansion)"
    if script is not None and (program == "eval" or program in _SHELLS):
        return command_refusal(script_text, written)
    if _reads_script_from_pipe(segment, program):
        return f"{CANNOT_BE_JUDGED} (a shell or python reads its script from a pipe)"
    if _mentions_test_run(words) and not plain:
        return FULL_SUITE
    return command_word_refusal(segment.raw, words, written)


def _reads_script_from_pipe(segment: _Segment, program: str) -> bool:
    operand = next((word for word in segment.words[1:] if word == "-" or not word.startswith("-")), "-")
    return segment.piped_in and (program in _SHELLS or program.startswith("python")) and operand == "-"


def _inline_script(segment: _Segment, program: str) -> str | None:
    for at, word in enumerate(segment.words[1:], start=1):
        if word == "-c" or (program in _SHELLS and re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", word)):
            return next((raw for raw in segment.raw[at + 1 :] if not raw.startswith(("-", "+"))), "")
    return None


def _mentions_test_run(words: list[str]) -> bool:
    parts = " ".join(words).split()
    return any(_names_a_test_run(part.rsplit("/", 1)[-1], parts[at + 1 :]) for at, part in enumerate(parts))


def _names_a_test_run(program: str, rest: list[str]) -> bool:
    directories = {at + 1 for at, word in enumerate(rest) if word in _DIRECTORY_FLAGS.get(program, ())}
    targets = [word for at, word in enumerate(rest) if at not in directories] if program in _DIRECTORY_FLAGS else []
    scripts = [word for word in rest if word not in ("run", "run-script")][:1] if program in _PACKAGE_MANAGERS else []
    return TEST_MENTION.search(program) is not None or any(word.startswith("test") for word in targets + scripts)


def _exported_addopts(segments: list[_Segment]) -> list[str | None]:
    settings, current = [], None
    for segment in segments:
        settings.append(current)
        current = _addopts_setting(segment) or current
    return settings


def _addopts_setting(segment: _Segment) -> str | None:
    start = int(segment.words[:1] == ["export"])
    pairs = list(zip(segment.raw[start:], segment.words[start:], strict=True))
    if not pairs or not all(word.partition("=")[0].isidentifier() and "=" in word for _, word in pairs):
        return None
    return next((raw for raw, word in reversed(pairs) if word.startswith(f"{ADDOPTS}=")), None)


def _addopts_refusal(segment: _Segment, later_plain: list[bool]) -> str | None:
    if _addopts_setting(segment) is None or any(later_plain):
        return None
    return f"{CANNOT_BE_JUDGED} ({ADDOPTS} is set for a command outside this one)"


def _plain_form(segment: _Segment, exported: str | None) -> bool:
    settings, words = _addopts_prefix(segment, [exported] if exported else [])
    args = words[2 + (words[2:3] == ["--frozen"]) :] if words[:2] == ["uv", "run"] else words
    if args[:1] != ["pytest"] or any(map(_EXPANSION_RE.search, [*segment.raw, *settings])):
        return False
    addopts = addopts_arguments(_QUOTED_RE.sub(_QUOTED_CONTENT, settings[-1])) if settings else []
    return addopts is not None and selects_tests([*addopts, *args[1:]])


def _addopts_prefix(segment: _Segment, settings: list[str]) -> tuple[list[str], list[str]]:
    words = segment.words
    start = int(words[:1] == ["env"] and words[1:2] != [] and words[1].startswith(f"{ADDOPTS}="))
    while start < len(words) and words[start].startswith(f"{ADDOPTS}="):
        settings, start = [*settings, segment.raw[start]], start + 1
    return settings, words[start:]
