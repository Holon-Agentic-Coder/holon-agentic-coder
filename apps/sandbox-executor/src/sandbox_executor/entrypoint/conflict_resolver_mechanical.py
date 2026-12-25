from __future__ import annotations

import contextlib
from collections.abc import Callable, Sequence
from pathlib import Path, PurePosixPath

from sandbox_executor.entrypoint.conflict_resolver_verify import run_cmd
from sandbox_executor.entrypoint.uv_lock import FROZEN_ENV_NAME, LOCK_FILE, frozen_env
from sandbox_executor.ledger.index_merge import LedgerGit, is_ledger_path, merged_ledger_bytes
from sandbox_executor.ledger.reconcile import ConflictResolutionError

MechanicalResolver = Callable[[str, str, str], bool]
ConflictSides = tuple[list[str], list[str], list[str] | None]

GIT_MARKERS = ("<<<<<<<", "=======", ">>>>>>>")
DIFF3_MARKER = "|||||||"
SECTION_TRANSITIONS = {"<<<<<<<": "ours", "=======": "theirs", ">>>>>>>": "both"}
MARKDOWN_DIRS = ("plans", "executions")


def _split_conflict_sides(content: str) -> tuple[list[str], list[str]] | None:
    lines = content.splitlines(keepends=True)
    # why: a setext rule in content mimics a second separator, so a doubled marker line must escalate
    marker_lines_are_unambiguous = all(sum(line.startswith(m) for line in lines) <= 1 for m in GIT_MARKERS)
    if any(line.startswith(DIFF3_MARKER) for line in lines) or not marker_lines_are_unambiguous:
        return None
    ours: list[str] = []
    theirs: list[str] = []
    section = "both"
    for line in lines:
        marker = next((m for m in SECTION_TRANSITIONS if line.startswith(m)), None)
        if marker is not None:
            section = SECTION_TRANSITIONS[marker]
            continue
        if section in ("both", "ours"):
            ours.append(line)
        if section in ("both", "theirs"):
            theirs.append(line)
    return (ours, theirs) if section == "both" else None


def _merge_base_lines(repo_dir: str, merge_base: str, rel_path: str) -> list[str] | None:
    if not merge_base:
        return None
    # why: -c safe.directory trusts the mounted worktree without writing any git config
    result = run_cmd(["git", "-c", f"safe.directory={repo_dir}", "show", f"{merge_base}:{rel_path}"], cwd=repo_dir)
    if result.returncode != 0:
        return None
    return result.stdout.splitlines(keepends=True)


def _conflict_sides(repo_dir: str, rel_path: str, merge_base: str) -> ConflictSides | None:
    try:
        content = (Path(repo_dir) / rel_path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    sides = _split_conflict_sides(content)
    if sides is None:
        return None
    return sides[0], sides[1], _merge_base_lines(repo_dir, merge_base, rel_path)


def _is_pure_append(side: list[str], base: list[str]) -> bool:
    return side[: len(base)] == base


def _write_settled(repo_dir: str, rel_path: str, lines: list[str]) -> bool:
    text = "".join(lines)
    if any(line.startswith(GIT_MARKERS) for line in text.splitlines()):
        return False
    try:
        (Path(repo_dir) / rel_path).write_text(text, encoding="utf-8")
    except OSError:
        return False
    return True


def _markdown_settled_lines(ours: list[str], theirs: list[str], base: list[str] | None) -> list[str] | None:
    if ours == theirs:
        return ours
    if base is None:
        return None
    if ours == base:
        return theirs
    if theirs == base:
        return ours
    if _is_pure_append(ours, base) and _is_pure_append(theirs, base):
        return base + ours[len(base) :] + theirs[len(base) :]
    return None


def _resolve_markdown(repo_dir: str, rel_path: str, merge_base: str) -> bool:
    sides = _conflict_sides(repo_dir, rel_path, merge_base)
    if sides is None:
        return False
    ours, theirs, base = sides
    settled = _markdown_settled_lines(ours, theirs, base)
    if settled is None:
        return False
    return _write_settled(repo_dir, rel_path, settled)


def _lockfile_bytes(repo_dir: str) -> bytes:
    try:
        return (Path(repo_dir) / LOCK_FILE).read_bytes()
    except OSError:
        return b""


def _lockfile_is_settled(repo_dir: str) -> bool:
    text = _lockfile_bytes(repo_dir).decode("utf-8", errors="replace")
    return bool(text) and not any(line.startswith(GIT_MARKERS) for line in text.splitlines())


# why: UV_FROZEN forbids uv from rewriting uv.lock, which is the exact rewrite this resolver must perform
def _regeneration_env(repo_dir: str) -> dict[str, str]:
    env = frozen_env(cwd=repo_dir)
    env.pop(FROZEN_ENV_NAME, None)
    return env


def _run_uv_lock(repo_dir: str) -> bool:
    result = run_cmd(["uv", "lock"], cwd=repo_dir, env=_regeneration_env(repo_dir))
    return result.returncode == 0


def _resolve_lockfile(repo_dir: str, _conflicted_lockfile: str, _merge_base: str) -> bool:
    lock_path = Path(repo_dir) / LOCK_FILE
    if _run_uv_lock(repo_dir) and _lockfile_is_settled(repo_dir):
        return True
    original = _lockfile_bytes(repo_dir)
    # why: `uv lock` refuses to rewrite a marker-laden lockfile, so the conflicted file is removed before retrying
    with contextlib.suppress(OSError):
        lock_path.unlink()
    settled = _run_uv_lock(repo_dir) and _lockfile_is_settled(repo_dir)
    if not settled and original:
        with contextlib.suppress(OSError):
            lock_path.write_bytes(original)
    return settled


def _mechanical_resolver(posix_path: str) -> MechanicalResolver | None:
    if posix_path == LOCK_FILE:
        return _resolve_lockfile
    if posix_path.split("/")[0] in MARKDOWN_DIRS and posix_path.endswith(".md"):
        return _resolve_markdown
    return None


def _merged_ledgers(repo_dir: str, paths: Sequence[str]) -> dict[str, bytes]:
    # why: -c safe.directory trusts the mounted worktree without writing any git config
    git = LedgerGit(options=("-c", f"safe.directory={repo_dir}"))
    posix_paths = {path: PurePosixPath(path).as_posix() for path in paths}
    return {
        path: merged_ledger_bytes(repo_dir, posix_path, git)
        for path, posix_path in posix_paths.items()
        if is_ledger_path(posix_path)
    }


def _write_merged_ledger(repo_dir: str, path: str, merged: bytes) -> None:
    try:
        (Path(repo_dir) / path).write_bytes(merged)
    except OSError as exc:
        raise ConflictResolutionError(f"{path} refused: the merged ledger could not be written ({exc})") from exc


def resolve_mechanical_paths(repo_dir: str, paths: Sequence[str], merge_base: str) -> tuple[list[str], list[str]]:
    # why: every ledger is merged before any file of the request is written, and a refused one rises past the agent
    merged_ledgers = _merged_ledgers(repo_dir, paths)
    for path, merged in merged_ledgers.items():
        _write_merged_ledger(repo_dir, path, merged)
    settled: list[str] = []
    remaining: list[str] = []
    for path in paths:
        resolver = _mechanical_resolver(PurePosixPath(path).as_posix())
        if path in merged_ledgers or (resolver is not None and resolver(repo_dir, path, merge_base)):
            settled.append(path)
        else:
            remaining.append(path)
    return settled, remaining
