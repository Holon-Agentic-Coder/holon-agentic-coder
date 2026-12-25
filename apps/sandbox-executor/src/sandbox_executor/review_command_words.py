from __future__ import annotations

import itertools
import posixpath
import re
from collections.abc import Collection, Mapping, Sequence
from typing import Any

CANNOT_BE_JUDGED = "cannot be judged"
COMMAND_TOOLS = frozenset({"Bash", "shell", "run_command", "execute_command", "command_execution"})
LAUNCHERS = ("env", "xargs", "timeout", "nice", "nohup", "sudo", "uv run", "python -m")
SCRIPT_RUNNERS = frozenset({"sh", "bash", "zsh", "source", ".", "python", "python3"})
_RECORDED_COMMAND_KINDS = frozenset({"test_run", "shell"})
_LAUNCHER_PROGRAMS = frozenset(launcher for launcher in LAUNCHERS if " " not in launcher)
_PYTHONS = frozenset({"python", "python3"})
_ASSIGNMENT_RE = re.compile(r"[A-Za-z_]\w*=.*", re.S)
_DURATION_RE = re.compile(r"\d+(?:\.\d+)?[smhd]?")
_VALUE_OPTIONS = frozenset(
    {"-u", "-g", "-C", "-s", "-k", "-n", "-I", "-d", "-P", "-L", "-a", "--with", "--directory", "--project"}
)
_NOT_LITERAL_RE = re.compile(r"[$`*?]|\[[^\]]*\]")
_SCRIPT_OPTION_VALUES = frozenset({"-o", "+o", "-W", "-X"})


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
    if _ASSIGNMENT_RE.fullmatch(word) or (launched and _DURATION_RE.fullmatch(word)):
        return at + 1, launched
    if launched and word.startswith("-"):
        return at + 1 + (word in _VALUE_OPTIONS), launched
    if word in _LAUNCHER_PROGRAMS or tuple(words[at : at + 2]) == ("uv", "run"):
        return at + 1 + (word == "uv"), True
    if posixpath.basename(word) in _PYTHONS and words[at + 1 : at + 2] == ["-m"]:
        return at + 2, False
    return None


def command_word_refusal(raw: Sequence[str], words: Sequence[str], written: Collection[str]) -> str | None:
    at = program_index(words)
    if at is None:
        return None
    if _NOT_LITERAL_RE.search(raw[at]):
        return f"{CANNOT_BE_JUDGED} (the program word is not written literally)"
    if _runs_written_script(words[at:], written):
        return f"{CANNOT_BE_JUDGED} (it runs a script this review wrote or edited)"
    return None


def _runs_written_script(words: Sequence[str], written: Collection[str]) -> bool:
    if is_written(words[0], written):
        return True
    if posixpath.basename(words[0]) not in SCRIPT_RUNNERS or "-c" in words:
        return False
    operands = (
        word
        for previous, word in itertools.pairwise(words)
        if not word.startswith(("-", "+")) and previous not in _SCRIPT_OPTION_VALUES
    )
    return is_written(next(operands, ""), written)


def is_written(path: str, written: Collection[str]) -> bool:
    target = posixpath.normpath(path) if path and path != "-" else ""
    normalised = {posixpath.normpath(each) for each in written}
    return bool(target) and any(
        each == target or each.endswith(f"/{target}") or target.endswith(f"/{each}") for each in normalised
    )


def written_targets(words: Sequence[str]) -> list[str]:
    at = program_index(words)
    if at is None:
        return []
    program, operands = words[at], [word for word in words[at + 1 :] if not word.startswith("-")]
    if program == "tee":
        return operands
    if program in ("cp", "mv") and len(operands) > 1:
        return [operands[-1], *(posixpath.join(operands[-1], posixpath.basename(src)) for src in operands[:-1])]
    return []
