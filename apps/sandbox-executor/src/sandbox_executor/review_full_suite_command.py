from __future__ import annotations

import re
import shlex
from collections.abc import Callable, Iterator
from itertools import takewhile
from pathlib import Path

FULL_SUITE_RULE = (
    "A test run counts as the full test suite unless it names a test file or a `::` node id, or selects tests with a "
    "`-k` or `-m` expression that is not only exclusions (`not ...`). A run with no test path, a directory path, "
    "`--deselect`, `--lf` or an exclusion-only `-k` or `-m` expression still counts, and so does any wrapped form of "
    "it (`uv run`, `uvx`, `npx`, `python -m`, `make test`, `task test`, `bash -c`, `env`, `timeout`, `xargs` and the "
    "like). A command whose `-c` script or test target cannot be determined (built from a `$` expansion or a "
    "backtick) is refused."
)
FULL_SUITE = "ran the full test suite"

_SEPARATORS = frozenset({";", "&", "&&", "|", "||", "(", ")"})
_REDIRECT_RE = re.compile(r"^[&]?[<>]+[&]?$")
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_]\w*=")
_DURATION_RE = re.compile(r"^\d+(\.\d+)?[smhd]?$")
_PYTHON_RE = re.compile(r"^python[\d.]*$")
_AND_RE = re.compile(r"\band\b")
_OR_RE = re.compile(r"\bor\b")
_NOT_RE = re.compile(r"not\b")
_HEREDOC_RE = re.compile(r"(?<!<)<<-?\s*(['\"]?)(\w+)\1")
_EXPANSION_MARKS = ("$", "`")
_ROLE_PROGRAMS = {
    "wrapper": frozenset({"env", "nohup", "nice", "sudo", "xargs", "stdbuf", "timeout", "time", "command", "exec"}),
    "shell": frozenset({"sh", "bash", "zsh"}),
    "launcher": frozenset({"uv", "uvx", "npx"}),
    "target_runner": frozenset({"make", "task"}),
    "package_manager": frozenset({"npm", "pnpm", "yarn"}),
    "test_program": frozenset({"pytest", "jest", "vitest"}),
}
_ROLES = {program: role for role, programs in _ROLE_PROGRAMS.items() for program in programs}
_NPX_CALL_FLAGS = frozenset({"-c", "--call"})
_NON_RUN_FLAGS = frozenset(
    {"-h", "--help", "-V", "--version", "--co", "--collect-only", "--fixtures", "--markers", "--setup-plan"}
)
_NARROWING_FLAGS = frozenset({"--filter"})
_EXPRESSION_FLAGS = ("-k", "-m")
_VALUE_FLAGS = frozenset(
    {"--deselect", "--ignore", "--ignore-glob", "-c", "-p", "-o", "--rootdir", "--confcutdir", "--basetemp"}
)
_PROBE_FLAGS = frozenset({"-v", "-V"})
_TEST_FILE_SUFFIXES = (".py", ".ts", ".tsx", ".js", ".jsx")


# why: a runner named as an argument (grep pytest) runs nothing, so only a segment's program is judged.
def command_refusal(command: str) -> str | None:
    return next(
        (
            reason
            for line in _command_lines(command)
            for segment in _segments(line)
            if (reason := _segment_verdict(segment)) is not None
        ),
        None,
    )


# why: a heredoc body is data unless the line hands it to a shell (bash <<EOF, cat <<EOF | sh).
def _command_lines(command: str) -> Iterator[str]:
    lines = iter(command.splitlines())
    for line in lines:
        yield line
        for end in (match.group(2) for match in _HEREDOC_RE.finditer(line)):
            body = list(takewhile(lambda text, end=end: text.strip() != end, lines))
            if any(_role(word) == "shell" for word in line.split()):
                yield from body


def _segments(line: str) -> Iterator[list[str]]:
    lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        tokens = line.split()
    segment: list[str] = []
    words = iter(tokens)
    for token in words:
        if token in _SEPARATORS:
            yield segment
            segment = []
        elif _REDIRECT_RE.match(token):
            next(words, None)
        else:
            segment.append(token)
    yield segment


def _unchecked(why: str) -> str:
    return f"could not be checked ({why})"


def _role(token: str) -> str | None:
    name = Path(token).name
    return "launcher" if _PYTHON_RE.match(name) else _ROLES.get(name)


def _segment_verdict(tokens: list[str]) -> str | None:
    at = _next_program(tokens, 0)
    return None if at is None else _program_verdict(tokens[at:])


def _program_verdict(tokens: list[str]) -> str | None:
    role = _role(tokens[0])
    return None if role is None else _ROLE_VERDICTS[role](tokens)


# why: option values are skipped without per-tool tables, so an unknown option of a wrapper cannot hide its program.
def _next_program(tokens: list[str], start: int) -> int | None:
    for at in range(start, len(tokens)):
        if _role(tokens[at]) is not None:
            return at
        if not _skippable(tokens[at], tokens[at - 1] if at > start else ""):
            return None
    return None


def _skippable(token: str, previous: str) -> bool:
    option_value = previous.startswith("-") and "=" not in previous
    return token.startswith("-") or option_value or bool(_ASSIGNMENT_RE.match(token) or _DURATION_RE.match(token))


def _wrapper_verdict(tokens: list[str]) -> str | None:
    if Path(tokens[0]).name == "command" and tokens[1:2] and tokens[1] in _PROBE_FLAGS:
        return None
    at = _next_program(tokens, 1)
    return None if at is None else _program_verdict(tokens[at:])


def _launcher_verdict(tokens: list[str]) -> str | None:
    name = Path(tokens[0]).name
    if name == "npx" and (script := _npx_inline_script(tokens)) is not None:
        return _script_verdict(script)
    start = _uv_run_end(tokens) if name == "uv" else 1
    at = None if start is None else _next_program(tokens, start)
    if at is None or (_PYTHON_RE.match(name) and "-m" not in tokens[1:at]):
        return None
    return _program_verdict(tokens[at:])


# why: uv global options (uv --directory x run) may precede run, and uv tool run is uvx spelled out.
def _uv_run_end(tokens: list[str]) -> int | None:
    for at in range(1, len(tokens)):
        if tokens[at] == "run":
            return at + 1
        if tokens[at : at + 2] == ["tool", "run"]:
            return at + 2
        if not _skippable(tokens[at], tokens[at - 1]):
            return None
    return None


def _npx_inline_script(tokens: list[str]) -> str | None:
    for at in range(1, len(tokens)):
        flag, inline, value = tokens[at].partition("=")
        if flag in _NPX_CALL_FLAGS:
            return value if inline else next(iter(tokens[at + 1 :]), "")
        if _role(tokens[at]) is not None:
            return None
    return None


def _shell_verdict(tokens: list[str]) -> str | None:
    script = _shell_inline_script(tokens)
    return None if script is None else _script_verdict(script)


# why: short flags cluster, so bash -lc and sh -ec carry the inline-script flag too.
def _shell_inline_script(tokens: list[str]) -> str | None:
    for at in range(1, len(tokens)):
        token = tokens[at]
        if token.startswith("-") and not token.startswith("--") and "c" in token[1:]:
            return next((word for word in tokens[at + 1 :] if not word.startswith(("-", "+"))), "")
    return None


def _script_verdict(script: str) -> str | None:
    if not script.strip():
        return _unchecked("the -c script is missing")
    if any(mark in script for mark in _EXPANSION_MARKS):
        return _unchecked("the -c script expands a variable or a command")
    return command_refusal(script)


def _target_runner_verdict(tokens: list[str]) -> str | None:
    return FULL_SUITE if "test" in tokens[1:] else None


def _package_manager_verdict(tokens: list[str]) -> str | None:
    args = tokens[2:] if tokens[1:2] == ["run"] else tokens[1:]
    if args[:1] != ["test"]:
        return None
    return _test_program_verdict([*args[:1], *(arg for arg in args[1:] if arg != "--")])


def _test_program_verdict(tokens: list[str]) -> str | None:
    args = tokens[1:]
    if any(mark in arg for arg in args for mark in _EXPANSION_MARKS):
        return _unchecked("the test target expands a variable or a command")
    return FULL_SUITE if _unnarrowed(args) else None


# why: only a test file, a node id or a selection flag narrows; an exclusion or a directory still runs a suite.
def _unnarrowed(args: list[str]) -> bool:
    operands = iter(args)
    for arg in operands:
        flag = arg.split("=", 1)[0]
        if flag in _NON_RUN_FLAGS or flag in _NARROWING_FLAGS:
            return False
        if arg.startswith(_EXPRESSION_FLAGS):
            if not _exclusion_only(arg[2:].removeprefix("=") or next(operands, "")):
                return False
        elif arg in _VALUE_FLAGS:
            next(operands, None)
        elif not arg.startswith("-") and ("::" in arg or arg.endswith(_TEST_FILE_SUFFIXES)):
            return False
    return True


# why: an empty expression selects everything, and one or-branch of only exclusions selects almost everything.
def _exclusion_only(expression: str) -> bool:
    flat = expression.replace("(", " ").replace(")", " ")
    return not flat.strip() or any(
        all(_NOT_RE.match(term.strip()) for term in _AND_RE.split(branch)) for branch in _OR_RE.split(flat)
    )


_ROLE_VERDICTS: dict[str, Callable[[list[str]], str | None]] = {
    "wrapper": _wrapper_verdict,
    "shell": _shell_verdict,
    "launcher": _launcher_verdict,
    "target_runner": _target_runner_verdict,
    "package_manager": _package_manager_verdict,
    "test_program": _test_program_verdict,
}
