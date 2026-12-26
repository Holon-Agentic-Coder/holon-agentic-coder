from __future__ import annotations

import posixpath
import re
from collections.abc import Mapping, Sequence
from typing import Any

COMMAND_TOOLS = frozenset({"Bash", "shell", "run_command", "execute_command", "command_execution"})
LAUNCHERS = ("env", "xargs", "timeout", "nice", "nohup", "sudo", "uvx", "uv run", "uv tool run", "python -m")
_RECORDED_COMMAND_KINDS = frozenset({"test_run", "shell"})
_WORD_LAUNCHERS = tuple(tuple(launcher.split()) for launcher in LAUNCHERS if not launcher.startswith("python"))
_PYTHONS = frozenset({"python", "python3"})
_SHELL_KEYWORDS = frozenset({"if", "then", "else", "elif", "while", "until", "do", "!", "{", "time"})
_ASSIGNMENT_RE = re.compile(r"[A-Za-z_]\w*=.*", re.S)
_DURATION_RE = re.compile(r"\d+(?:\.\d+)?[smhd]?")
_VALUE_OPTIONS = frozenset(
    {"-u", "-g", "-C", "-s", "-k", "-n", "-I", "-d", "-P", "-L", "-a", "--with", "--directory", "--project", "--from"}
)


def is_command_call(call: Mapping[str, Any]) -> bool:
    command = call.get("command")
    if isinstance(command, str) and command.strip():
        return True
    if "tool" not in call:
        # why: a call saved before the tool name was recorded is judged by the kind it was recorded with.
        return call.get("kind") in _RECORDED_COMMAND_KINDS
    tool = call["tool"]
    return not isinstance(tool, str) or not tool or tool in COMMAND_TOOLS


def program_index(words: Sequence[str]) -> int | None:
    at, launched = 0, False
    while at < len(words):
        step = _launcher_step(words, at, launched)
        if step is None:
            return at
        at, launched = step
    return None


def _launcher_step(words: Sequence[str], at: int, launched: bool) -> tuple[int, bool] | None:
    word = words[at]
    if not launched and word in _SHELL_KEYWORDS:
        return at + 1, launched
    if _ASSIGNMENT_RE.fullmatch(word) or (launched and _DURATION_RE.fullmatch(word)):
        return at + 1, launched
    if launched and word.startswith("-"):
        return at + 1 + (word in _VALUE_OPTIONS), launched
    launcher = next((len(parts) for parts in _WORD_LAUNCHERS if tuple(words[at : at + len(parts)]) == parts), 0)
    if launcher:
        return at + launcher, True
    if posixpath.basename(word) in _PYTHONS and words[at + 1 : at + 2] == ["-m"]:
        return at + 2, False
    return None
