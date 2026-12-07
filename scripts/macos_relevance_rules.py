# why: standard library only and Python 3.9 syntax, so the gate runs on the runner's own python3.
from __future__ import annotations

import fnmatch
import posixpath
import re
from collections.abc import Callable
from dataclasses import dataclass

from scripts.macos_relevance_git import ChangedFile
from scripts.macos_relevance_patterns import CONTENT_PATTERNS

CONTENT_CAP = 1024 * 1024
SENSITIVE_FILE_NAMES = frozenset(
    {"pyproject.toml", "uv.lock", "Makefile", "holon", "conftest.py", "Dockerfile", "docker-bake.hcl"}
)
SENSITIVE_SUFFIXES = (".sh", ".bash", ".zsh", ".Dockerfile")
SENSITIVE_NAME_PREFIXES = ("Dockerfile.",)
SENSITIVE_PREFIXES = (
    ".github/",
    "apps/sandbox-executor/src/sandbox_executor/launcher/",
    "apps/sandbox-executor/src/sandbox_executor/entrypoint/",
    "apps/sandbox-executor/entrypoint/",
)
SENSITIVE_NAME_FRAGMENTS = ("keychain", "launcher", "credential")
GATE_PATH_PATTERNS = (
    "scripts/macos_relevance*.py",
    "scripts/ci_bookkeeping_gate.py",
    "scripts/ci_bookkeeping_api.py",
    "scripts/ci_bookkeeping_context.py",
    "scripts/ci_bookkeeping_chain.py",
    "scripts/ci_timing_gate.py",
    "apps/sandbox-executor/tests/test_macos_relevance*.py",
)
CONTENT_SUFFIX = ".py"
SHEBANG = re.compile(r"^#!.*\b(sh|bash|zsh)\b")
UNREADABLE_CONTENT = "unreadable-content"
BY_PATH, BY_CONTENT = "path", "content"
BlobReader = Callable[[str, str], "str | None"]


@dataclass(frozen=True)
class Verdict:
    change: ChangedFile
    sensitive: bool
    basis: str = ""
    side: str = ""
    reason: str = ""


def path_reason(path: str) -> str | None:
    name = posixpath.basename(path)
    checks = (
        (name in SENSITIVE_FILE_NAMES, f"file-name {name}"),
        (path.startswith(SENSITIVE_PREFIXES), "sensitive-directory"),
        (any(fnmatch.fnmatchcase(path, pattern) for pattern in GATE_PATH_PATTERNS), "relevance-gate"),
        (name.endswith(SENSITIVE_SUFFIXES) or name.startswith(SENSITIVE_NAME_PREFIXES), "shell-or-container"),
        (any(fragment in name.lower() for fragment in SENSITIVE_NAME_FRAGMENTS), "keychain-launcher-or-credential"),
    )
    return next((reason for matched, reason in checks if matched), None if path else "empty-path")


def shebang_reason(first_line: str) -> str | None:
    return "shell-shebang" if SHEBANG.match(first_line) else None


def strip_comment(line: str) -> str:
    quote = ""
    escaped = False
    for index, char in enumerate(line):
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if quote:
            quote = "" if char == quote else quote
            continue
        if char in "'\"":
            quote = char
            continue
        if char == "#":
            return line[:index]
    return line


def content_reason(text: str) -> str | None:
    for line in text.splitlines():
        code = strip_comment(line)
        for reason, pattern in CONTENT_PATTERNS:
            found = pattern.search(code)
            if found:
                return f"{reason} `{found.group(0).strip()}`"
    return None


def blob_reason(path: str, text: str | None) -> str | None:
    if text is None:
        # why: content that is too large, not UTF-8 or unreadable cannot be shown neutral, so it is sensitive.
        return UNREADABLE_CONTENT
    reason = shebang_reason(text.partition("\n")[0])
    if reason is None and path.endswith(CONTENT_SUFFIX):
        reason = content_reason(text)
    return reason


def is_content_judged(path: str) -> bool:
    name = posixpath.basename(path)
    # why: a file without an extension may carry a shell shebang.
    return name.endswith(CONTENT_SUFFIX) or "." not in name


def judge_change(change: ChangedFile, read_blob: BlobReader) -> Verdict:
    sides = change.sides()
    for side, path in sides:
        reason = path_reason(path)
        if reason is not None:
            return Verdict(change, True, BY_PATH, side, reason)
    for side, path in sides:
        if is_content_judged(path):
            reason = blob_reason(path, read_blob(side, path))
            if reason is not None:
                return Verdict(change, True, BY_CONTENT, side, reason)
    return Verdict(change, False)
