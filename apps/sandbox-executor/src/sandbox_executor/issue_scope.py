from __future__ import annotations

import re
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from sandbox_executor.git_repository import run_git

GLOB_CHARACTERS = frozenset("*?[]{}")
_PATH_TOKEN_RE = re.compile(r"[A-Za-z0-9_./-]*[A-Za-z0-9_-]\.[A-Za-z0-9_-]+")
_WRAPPINGS = ("`", "\"'", "[]")
_TRAILING_PUNCTUATION = ".,:;!?"


@dataclass(frozen=True)
class InferredFile:
    path: str
    reason: str


def _strip_wrapping(token: str) -> str:
    stripped = token
    while True:
        before = stripped
        for wrapper in _WRAPPINGS:
            stripped = stripped.strip(wrapper)
        stripped = stripped.rstrip(_TRAILING_PUNCTUATION)
        stripped = stripped.removeprefix("./")
        if stripped == before:
            return stripped


def _is_candidate(token: str) -> bool:
    return bool(token) and not token.endswith("/") and not GLOB_CHARACTERS & set(token)


def _candidate_tokens(body: str) -> Iterator[str]:
    for line in body.splitlines():
        for token in _PATH_TOKEN_RE.findall(line):
            candidate = _strip_wrapping(token)
            if _is_candidate(candidate):
                yield candidate


def _basename_index(paths: Collection[str]) -> dict[str, list[str]]:
    index: dict[str, list[str]] = {}
    for path in paths:
        index.setdefault(PurePosixPath(path).name, []).append(path)
    return index


def _named_as(token: str) -> str:
    return f"named in the issue text as {token}"


def _uniquely_named_as(token: str) -> str:
    return f"named in the issue text as {token}, the only tracked file with that name"


def _match_tracked(token: str, tracked: Collection[str], by_basename: dict[str, list[str]]) -> InferredFile | None:
    if token in tracked:
        return InferredFile(token, _named_as(token))
    suffix = "/" + token
    matches = [path for path in by_basename.get(PurePosixPath(token).name, []) if path.endswith(suffix)]
    if len(matches) == 1:
        return InferredFile(matches[0], _uniquely_named_as(token))
    return None


def infer_scope(body: str, tracked_paths: Collection[str]) -> list[InferredFile]:
    tracked = set(tracked_paths)
    by_basename = _basename_index(tracked)
    inferred: list[InferredFile] = []
    seen: set[str] = set()
    for token in _candidate_tokens(body):
        match = _match_tracked(token, tracked, by_basename)
        if match is None or match.path in seen:
            continue
        seen.add(match.path)
        inferred.append(match)
    return inferred


def scope_fields(files: Sequence[InferredFile]) -> dict[str, Any]:
    if not files:
        return {}
    return {"scope": [file.path for file in files], "scope_reasons": {file.path: file.reason for file in files}}


def tracked_paths(worktree: str | None) -> list[str]:
    if worktree is None or not Path(worktree).is_dir():
        return []
    result = run_git(["ls-files", "-z"], cwd=worktree, check=False)
    return [path for path in result.stdout.split("\0") if path]
