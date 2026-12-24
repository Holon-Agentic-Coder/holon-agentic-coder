from __future__ import annotations

import re
import shlex
from collections.abc import Callable, Iterator
from itertools import accumulate, pairwise
from pathlib import Path

FULL_SUITE = "ran the full test suite"

_SEPARATOR_CHARS = frozenset("();|&\n")
_PUNCTUATION_CHARS = "();<>|&\n"
_REDIRECT_RE = re.compile(r"^[&]?[<>]+[&]?$")
_ASSIGNMENT_OR_DURATION_RE = re.compile(r"^(?:[A-Za-z_]\w*=|\d+(\.\d+)?[smhd]?$)")
# why: -- ends the options, and -n2 or --dir=x carries its own value, so neither takes the next word as its value.
_VALUE_OPTION_RE = re.compile(r"^-(?!-$)(?![A-Za-z]\d)[^=]*$")
_PYTHON_RE = re.compile(r"^python[\d.]*$")
_HEREDOC_RE = re.compile(r"(?<!<)<<-?\s*(['\"]?)([A-Za-z_][\w.-]*)\1")
_EXPRESSION_TOKEN_RE = re.compile(r"[()]|[^\s()]+")
_EXPANSION_RE = re.compile(r"[$`]")
_PYTHON_TEST_RUNNER_RE = re.compile(r"\bpytest\b")
_ROLE_PROGRAMS = {
    "wrapper": frozenset({"env", "nohup", "nice", "sudo", "xargs", "stdbuf", "timeout", "time", "command", "exec"})
    | {"find"},
    "shell_wrapper": frozenset({"watch", "parallel"}),
    "shell": frozenset({"sh", "bash", "zsh"}),
    "launcher": frozenset({"uv", "uvx", "npx", "bunx", "poetry", "pdm", "hatch", "pipx", "coverage"}),
    "target_runner": frozenset({"make", "task"}),
    "test_program": frozenset({"pytest", "jest", "vitest"}),
    "package_manager": frozenset({"npm", "pnpm", "yarn", "bun"}),
    "python": frozenset(),
}
_SCRIPT_LAUNCHERS = frozenset({"poetry", "pdm", "hatch"})
# why: a value after a boolean flag is the wrapped program (xargs -0 grep), while unknown flags still take a value.
_WRAPPER_BOOLEAN_FLAGS = {
    **dict.fromkeys(_SCRIPT_LAUNCHERS, frozenset({"-v", "--verbose", "-q", "--quiet", "-n", "-s", "-l", "--list"})),
    "watch": frozenset({"-d", "--differences", "-c", "--color", "-t", "--no-title", "-b", "-e", "-g", "-p", "-x"}),
    "parallel": frozenset({"-k", "--keep-order", "-v", "-u", "--ungroup", "--tag", "-0", "--null", "-m", "--pipe"}),
    "env": frozenset({"-", "-i", "--ignore-environment", "-0", "--null", "-v", "--debug"}),
    "xargs": frozenset({"-0", "--null", "-r", "--no-run-if-empty", "-t", "--verbose", "-p", "-x", "-o", "--open-tty"}),
    "timeout": frozenset({"--preserve-status", "--foreground", "-v", "--verbose"}),
    "sudo": frozenset({"-E", "--preserve-env", "-H", "-n", "--non-interactive", "-S", "-b", "-i", "-s", "-k", "-A"}),
    "time": frozenset({"-p", "-v", "--verbose", "--portability", "-a", "--append", "-q", "--quiet"}),
    "command": frozenset({"-p", "-v", "-V"}),
    "exec": frozenset({"-c", "-l"}),
}
_Verdict = Callable[[list[str], str | None], str | None]
_ROLES = {program: role for role, programs in _ROLE_PROGRAMS.items() for program in programs}
_RUN_LAUNCHERS = frozenset({"uv", "pipx", "coverage"}) | _SCRIPT_LAUNCHERS
# why: a reserved word (if, do, {, !) opens a compound command; only program lookup skips a function or coproc NAME.
_RESERVED_WORDS = frozenset({"if", "then", "elif", "else", "do", "while", "until", "!", "{", "function", "coproc"})
_FIND_EXEC = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
_INFO_FLAGS = frozenset({"-h", "--help", "-V", "-VV", "--version"})
_SHELL_LONG_OPTIONS = "--rcfile= --init-file= --norc --noprofile --login --posix --verbose --noediting --restricted"
# why: a shell or python script is a -c or -m value, else the first operand; -s, - or no operand reads stdin.
_STDIN_OPTIONS = {
    "shell": ("c", "oO", "abefhkmnptuvxBCHPTilrDE", frozenset(_SHELL_LONG_OPTIONS.split())),
    "python": ("cm", "WX", "bBdEhiIOPqsSuvRx", frozenset({"--check-hash-based-pycs="})),
}
_TEST_SCRIPTS = frozenset({"test", "t", "tst"})
_TARGET_RUNNER_VALUE_FLAGS = {
    "make": frozenset({"-C", "--directory", "-f", "--file", "--makefile", "-I", "--include-dir", "-o", "-W"}),
    "task": frozenset({"-d", "--dir", "-t", "--taskfile", "-o", "--output"}),
}
_NARROWS = _INFO_FLAGS | {"--co", "--collect-only", "--fixtures", "--markers", "--setup-plan", "--filter"}
_DEPTH = {"(": 1, ")": -1}
_VALUE_FLAGS = frozenset(
    {"--deselect", "--ignore", "--ignore-glob", "-c", "-p", "-o", "--rootdir", "--confcutdir", "--basetemp"}
)
_TEST_FILE_SUFFIXES = (".py", ".ts", ".tsx", ".js", ".jsx")


# why: a runner named as an argument (grep pytest) runs nothing, so only a segment's program is judged.
def command_refusal(command: str) -> str | None:
    script, bodies, swallowed = _split_heredoc_bodies(command)
    lexer = shlex.shlex(script, posix=True, punctuation_chars=_PUNCTUATION_CHARS)
    lexer.whitespace, lexer.whitespace_split, lexer.commenters = " \t\r", True, ""
    try:
        tokens = list(lexer)
    except ValueError:
        return _unchecked("the command could not be tokenised")
    # why: a quoted <<WORD (grep "<<EOF" src) is no heredoc; a real << or any swallowed line makes a mismatch unsafe.
    if bodies and tokens.count("<<") != len(bodies) and ("<<" in tokens or swallowed):
        return _unchecked("a heredoc could not be matched to its body")
    segments = _segments(tokens, iter(bodies))
    return next((reason for words, stdin in segments if (reason := _program_verdict(words, stdin)) is not None), None)


# why: a heredoc body is data unless a shell or python reads it as its script, so it is kept apart from the command.
def _split_heredoc_bodies(command: str) -> tuple[str, list[str], bool]:
    kept: list[str] = []
    bodies: list[list[str]] = []
    delimiters: list[str] = []
    for line in (lines := command.splitlines()):
        if delimiters:
            if line.strip() == delimiters[0]:
                delimiters.pop(0)
            else:
                bodies[-len(delimiters)].append(line)
            continue
        kept.append(line)
        delimiters = [match[2] for match in _HEREDOC_RE.finditer(line)]
        bodies.extend([] for _ in delimiters)
    return "\n".join(kept), ["\n".join(body) for body in bodies], len(kept) < len(lines)


# why: each segment carries its heredoc or here-string text as stdin; a pipe or file leaves stdin unknown (None).
def _segments(tokens: list[str], bodies: Iterator[str]) -> Iterator[tuple[list[str], str | None]]:
    segment: list[str] = []
    stdin: str | None = None
    words = iter(tokens)
    for token in words:
        if token and set(token) <= _SEPARATOR_CHARS:
            yield segment, stdin
            segment, stdin = [], None
        elif _REDIRECT_RE.match(token):
            word = next(words, None)
            stdin = next(bodies, None) if token == "<<" else word if token == "<<<" else stdin
        else:
            segment.append(token)
    yield segment, stdin


def _unchecked(why: str) -> str:
    return f"could not be checked ({why})"


def _role(token: str) -> str | None:
    return "python" if _PYTHON_RE.match(name := Path(token).name) else _ROLES.get(name)


def _program_verdict(tokens: list[str], stdin: str | None) -> str | None:
    at = _next_program(tokens, 0)
    role = None if at is None else _role(tokens[at])
    return None if role is None else _ROLE_VERDICTS[role](tokens[at:], stdin)


# why: a wrapped program built from an expansion (uv run $CMD) cannot be judged, so it is refused.
def _wrapped_verdict(tokens: list[str], at: int | None, stdin: str | None) -> str | None:
    if at is None or _EXPANSION_RE.search(tokens[at]):
        return None if at is None else _unchecked("the wrapped program expands a variable or a command")
    return _program_verdict(tokens[at:], stdin)


# why: an option takes a value unless the wrapper's boolean-flag table lists it, so no unknown option hides a program.
def _next_program(tokens: list[str], start: int, boolean_flags: frozenset[str] = frozenset()) -> int | None:
    for at in range(start, len(tokens)):
        previous, following = tokens[at - 1] if at > start else "", tokens[at + 1 : at + 2]
        named = previous == "function" or (previous == "coproc" and bool(following) and following[0] in _RESERVED_WORDS)
        if _role(tokens[at]) is not None or not (named or _skippable(tokens[at], previous, boolean_flags)):
            return at
    return None


def _skippable(token: str, previous: str, boolean_flags: frozenset[str] = frozenset()) -> bool:
    option_value = previous not in boolean_flags and bool(_VALUE_OPTION_RE.match(previous))
    words = token.startswith("-") or option_value or token in _RESERVED_WORDS
    return words or bool(_ASSIGNMENT_OR_DURATION_RE.match(token))


def _wrapper_verdict(tokens: list[str], stdin: str | None) -> str | None:
    name = Path(tokens[0]).name
    start = next((i + 1 for i, arg in enumerate(tokens) if arg in _FIND_EXEC), len(tokens)) if name == "find" else 1
    at = _next_program(tokens, start, _WRAPPER_BOOLEAN_FLAGS.get(name, frozenset()))
    probe = name == "command" and {"-v", "-V"}.intersection(tokens[1:at])
    return None if probe else _wrapped_verdict(tokens, at, stdin)


# why: watch and parallel run words in a shell and parallel ::: runs each one; stdin, :::: or option values fail closed.
def _shell_wrapper_verdict(tokens: list[str], stdin: str | None) -> str | None:
    at = _next_program(tokens, 1, _WRAPPER_BOOLEAN_FLAGS[name := Path(tokens[0]).name])
    if at is None or tokens[at] in ("::::", "::::+") or any(" " in token for token in tokens[1:at]):
        return _unchecked(f"{name} reads its commands from stdin, a file or an option value")
    scripts = tokens[at + 1 :] if tokens[at] in (":::", ":::+") else [" ".join(tokens[at:])]
    return next(filter(None, map(_script_verdict, scripts)), None)


def _launcher_verdict(tokens: list[str], stdin: str | None) -> str | None:
    name = Path(tokens[0]).name
    if name == "npx" and (script := _npx_inline_script(tokens)) is not None:
        return _script_verdict(script)
    start = _uv_run_end(tokens) if name in _RUN_LAUNCHERS else 1
    at = None if start is None else _next_program(tokens, start)
    if name in _SCRIPT_LAUNCHERS and (script_at := _test_script_at(tokens, start or 1, name)) is not None:
        return _test_program_verdict(tokens[script_at:], stdin)
    return _wrapped_verdict(tokens, at, stdin)


# why: python options cluster (-Im pytest, -mpytest, -cSCRIPT), so a -c or -m letter is read inside a cluster too.
def _python_verdict(tokens: list[str], stdin: str | None) -> str | None:
    at = 1
    while at < len(tokens) and tokens[at].startswith("-") and tokens[at] not in ("-", "--"):
        settles_stdin, takes_value = _option_kind(cluster := tokens[at], "python")
        at += 1 + takes_value
        if settles_stdin is False and (switch := re.match(r"-[^cm]*([cm])(.*)", cluster)):
            rest = [switch[2], *tokens[at:]] if switch[2] else tokens[at:]
            if switch[1] == "c":
                return _script_verdict(next(iter(rest), ""), python=True)
            return _wrapped_verdict(rest, 0 if rest else None, stdin)
    return _script_verdict(stdin, python=True) if _reads_stdin(tokens[1:], "python") else None


# why: the script slot (after run, else the first operand) names a script, or any test word if no slot is found.
def _test_script_at(tokens: list[str], start: int, name: str) -> int | None:
    slot_at = _next_program(tokens, start, _WRAPPER_BOOLEAN_FLAGS[name])
    candidates = range(start, len(tokens)) if slot_at is None else [slot_at]
    return next((i for i in candidates if _TEST_SCRIPTS.intersection(tokens[i].split(":"))), None)


# why: a version or help probe runs no script, and an unknown option or a missing script operand reads stdin.
def _reads_stdin(args: list[str], program: str) -> bool:
    operands = iter(args)
    for arg in operands:
        if arg in _INFO_FLAGS or arg == "--" or not arg.startswith(("-", "+")) or arg == "-":
            return arg not in _INFO_FLAGS and (next(operands, "-") if arg == "--" else arg) == "-"
        settles_stdin, takes_value = _option_kind(arg, program)
        if settles_stdin is not None:
            return settles_stdin
        next(operands, None) if takes_value else None
    return True


# why: an option settles whether stdin is read (True/False) or leaves it open (None), and may take the next word.
def _option_kind(arg: str, program: str) -> tuple[bool | None, bool]:
    script, value, boolean, long_options = _STDIN_OPTIONS[program]
    name, inline, _ = arg.partition("=")
    if arg.startswith("--"):
        known = {name, f"{name}="} & long_options
        return (None if known else True, f"{name}=" in known and not inline)
    for at, letter in enumerate(arg[1:], start=1):
        if letter in script or letter not in value + boolean:
            return (letter not in script, False)
        if letter in value:
            return (None, at == len(arg) - 1)
    return (None, False)


# why: global options (uv --directory x run) may precede run, and uv tool run is uvx spelled out.
def _uv_run_end(tokens: list[str]) -> int | None:
    for at in range(1, len(tokens)):
        if tokens[at] == "run" or tokens[at : at + 2] == ["tool", "run"]:
            return at + 1 + (tokens[at] == "tool")
        if not _skippable(tokens[at], tokens[at - 1]):
            return None
    return None


def _npx_inline_script(tokens: list[str]) -> str | None:
    for at in range(1, len(tokens)):
        flag, inline, value = tokens[at].partition("=")
        if flag in ("-c", "--call"):
            return value if inline else next(iter(tokens[at + 1 :]), "")
        if _role(tokens[at]) is not None:
            return None
    return None


# why: a shell with no -c script or script file reads its script from stdin, so a heredoc is checked and a pipe refused.
def _shell_verdict(tokens: list[str], stdin: str | None) -> str | None:
    if (script := _shell_inline_script(tokens)) is None and _reads_stdin(tokens[1:], "shell"):
        return _script_verdict(stdin)
    return None if script is None else _script_verdict(script)


# why: short flags cluster, so bash -lc and sh -ec carry the inline-script flag too.
def _shell_inline_script(tokens: list[str]) -> str | None:
    for at, token in enumerate(tokens[1:], start=1):
        if token.startswith("-") and not token.startswith("--") and "c" in token[1:]:
            return next((word for word in tokens[at + 1 :] if not word.startswith(("-", "+"))), "")
    return None


# why: a python -c script is Python, not shell, so one that names a test runner is refused rather than parsed.
def _script_verdict(script: str | None, *, python: bool = False) -> str | None:
    if script is None:
        return _unchecked(f"{'python' if python else 'the shell'} reads its script from stdin")
    if not script.strip():
        return _unchecked("the -c script is missing")
    if python:
        return _unchecked("the -c script runs a test runner") if _PYTHON_TEST_RUNNER_RE.search(script) else None
    if _EXPANSION_RE.search(script):
        return _unchecked("the -c script expands a variable or a command")
    return command_refusal(script)


# why: only a directory or file option value (make -C test lint) is not a target; any other test word fails closed.
def _target_runner_verdict(tokens: list[str], stdin: str | None) -> str | None:
    value_flags = _TARGET_RUNNER_VALUE_FLAGS[Path(tokens[0]).name]
    if any(token == "test" and tokens[at - 1] not in value_flags for at, token in enumerate(tokens[1:], start=1)):
        return FULL_SUITE
    targets = (token for at, token in enumerate(tokens[1:], start=1) if not _skippable(token, tokens[at - 1]))
    return _unchecked("the target expands a variable or a command") if any(map(_EXPANSION_RE.search, targets)) else None


# why: npm test and npm run test run the whole test script, and npm exec jest or yarn jest run the runner itself.
def _package_manager_verdict(tokens: list[str], stdin: str | None) -> str | None:
    at = _next_program(tokens, 1)
    if at is not None and tokens[at] in ("exec", "dlx", "x"):
        return _wrapped_verdict(tokens, _next_program(tokens, at + 1), stdin)
    if at is not None and _role(tokens[at]) is not None:
        return _wrapped_verdict(tokens, at, stdin)
    if at is not None and tokens[at] in ("run", "run-script"):
        at = _next_program(tokens, at + 1)
    if at is None or _EXPANSION_RE.search(tokens[at]):
        return None if at is None else _unchecked("the script name expands a variable or a command")
    return _test_program_verdict(tokens[at:], stdin) if tokens[at] in _TEST_SCRIPTS else None


def _test_program_verdict(tokens: list[str], stdin: str | None) -> str | None:
    if any(map(_EXPANSION_RE.search, tokens[1:])):
        return _unchecked("the test target expands a variable or a command")
    return FULL_SUITE if _unnarrowed(tokens[1:]) else None


# why: only a test file, a node id or a selection flag narrows; an exclusion or a directory still runs a suite.
def _unnarrowed(args: list[str]) -> bool:
    operands = iter(args)
    for arg in operands:
        if arg.split("=", 1)[0] in _NARROWS:
            return False
        if arg.startswith(("-k", "-m")):
            expression = arg[2:].removeprefix("=") or next(operands, "")
            if not _excludes_only(_EXPRESSION_TOKEN_RE.findall(expression)):
                return False
        elif arg in _VALUE_FLAGS:
            next(operands, None)
        elif not arg.startswith("-") and ("::" in arg.strip(":") or arg.endswith(_TEST_FILE_SUFFIXES)):
            return False
    return True


# why: an empty expression selects everything, and an or with an exclusion branch keeps nearly every test.
def _excludes_only(terms: list[str]) -> bool:
    while len(terms) > 1 and terms[0] == "(" and 0 not in list(accumulate(_DEPTH.get(term, 0) for term in terms))[:-1]:
        terms = terms[1:-1]
    if len(alternatives := _split_top_level(terms, "or")) > 1:
        return any(map(_excludes_only, alternatives))
    if len(conjuncts := _split_top_level(terms, "and")) > 1:
        return all(map(_excludes_only, conjuncts))
    return not terms or terms[0] == "not"


def _split_top_level(terms: list[str], operator: str) -> list[list[str]]:
    depths = accumulate(_DEPTH.get(term, 0) for term in terms)
    cuts = [at for at, (term, depth) in enumerate(zip(terms, depths, strict=True)) if depth == 0 and term == operator]
    return [terms[start + 1 : end] for start, end in pairwise([-1, *cuts, len(terms)])]


# why: a role added to _ROLE_PROGRAMS without a _<role>_verdict function fails at import, not at its first command.
_ROLE_VERDICTS: dict[str, _Verdict] = {role: globals()[f"_{role}_verdict"] for role in _ROLE_PROGRAMS}
