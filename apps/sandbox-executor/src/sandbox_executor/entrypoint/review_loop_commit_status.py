from __future__ import annotations

import contextlib
import os
import re
import subprocess
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any, NamedTuple

from sandbox_executor.failure_mode_leftovers import has_changes_besides_leftovers, is_failure_mode_leftover
from sandbox_executor.git_object_retry import is_unreadable_object_text
from sandbox_executor.module_budget_guard import (
    MODULE_BUDGET_CONFIG,
    module_budget_change_authorised,
    refusal_message,
)
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.touch_set import normalise_touch_path

RunCmd = Callable[..., subprocess.CompletedProcess[str]]
_ERROR_CONTEXT_MAX_CHARS = 2000
_LEDGER_DIR_PREFIX = "holon-knowledge/ledger/"


_FROM_IMPORT = re.compile(r"^([ \t]*from[ \t]+\S+[ \t]+import)\b[ \t]*(\([^)]*\)[^\n]*|[^\n]*)", re.MULTILINE)


class GitReadError(RuntimeError):
    pass


class LineChange(NamedTuple):
    before: tuple[str, ...] | None
    after: tuple[str, ...] | None
    gained: set[str]
    lost: set[str]


def is_ledger_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("./")
    return norm.startswith(_LEDGER_DIR_PREFIX) or norm == _LEDGER_DIR_PREFIX.rstrip("/")


def commits_since(repo_dir: str, base_sha: str | None, run_cmd: RunCmd) -> int:
    if not base_sha:
        return 0
    res = run_cmd(["git", "rev-list", "--count", f"{base_sha}..HEAD"], cwd=repo_dir, check=False)
    if res.returncode != 0:
        return -1
    raw = (res.stdout or "").strip()
    return int(raw) if raw.isdigit() else -1


def _restore_non_ledger_paths(
    repo_dir: str,
    tracked_in_head: Sequence[str],
    not_in_head: Sequence[str],
    run_cmd: RunCmd,
) -> str | None:
    if tracked_in_head:
        restore = run_cmd(
            ["git", "restore", "--source=HEAD", "--staged", "--worktree", "--", *tracked_in_head],
            cwd=repo_dir,
            check=False,
        )
        if restore.returncode != 0:
            return status_failure_detail(restore, "git restore failed")
    if not not_in_head:
        return None
    # why: without -f git refuses to unstage a new file that was edited again after it was staged.
    rm_cmd = ["git", "rm", "-q", "-f", "--cached", "--ignore-unmatch", "--", *not_in_head]
    rm_res = run_cmd(rm_cmd, cwd=repo_dir, check=False)
    if rm_res.returncode != 0:
        return status_failure_detail(rm_res, "git rm failed")
    for rel_path in not_in_head:
        if is_failure_mode_leftover(rel_path):
            continue
        with contextlib.suppress(FileNotFoundError, IsADirectoryError):
            os.remove(os.path.join(repo_dir, rel_path))
    return None


def _partition_head_tracked_paths(
    repo_dir: str,
    paths: Sequence[str],
    run_cmd: RunCmd,
) -> tuple[list[str], list[str], str | None]:
    tree_res = run_cmd(["git", "ls-tree", "-r", "--name-only", "-z", "HEAD"], cwd=repo_dir, check=False)
    if tree_res.returncode != 0:
        return [], [], status_failure_detail(tree_res, "git ls-tree failed")
    head_tracked = {p for p in (tree_res.stdout or "").split("\0") if p}
    tracked_in_head = [p for p in paths if p in head_tracked]
    not_in_head = [p for p in paths if p not in head_tracked]
    return tracked_in_head, not_in_head, None


def discard_uncommitted_changes(
    repo_dir: str, reset_target: str, run_cmd: RunCmd, paths: Sequence[str] = ()
) -> str | None:
    if reset_target and reset_target != "HEAD":
        reset = run_cmd(["git", "reset", "--soft", reset_target], cwd=repo_dir, check=False)
        if reset.returncode != 0:
            return status_failure_detail(reset, "git reset failed")
    status_cmd = ["git", "status", "--porcelain", "-z", "--untracked-files=all", *(("--", *paths) if paths else ())]
    status_res = run_cmd(status_cmd, cwd=repo_dir, check=False)
    if status_res.returncode != 0:
        return status_failure_detail(status_res, "git status failed")
    non_ledger = [p for p in parse_porcelain_z_paths(status_res.stdout or "") if not is_ledger_path(p)]
    if not non_ledger:
        return None
    tracked_in_head, not_in_head, err = _partition_head_tracked_paths(repo_dir, non_ledger, run_cmd)
    if err is not None:
        return err
    return _restore_non_ledger_paths(repo_dir, tracked_in_head, not_in_head, run_cmd)


def status_failure_detail(result: subprocess.CompletedProcess[str], fallback: str) -> str:
    raw = (result.stderr or result.stdout or "").strip() or fallback
    detail = redact_agent_secrets(raw)
    if len(detail) > _ERROR_CONTEXT_MAX_CHARS:
        return detail[: _ERROR_CONTEXT_MAX_CHARS - 3] + "..."
    return detail


def read_git(repo_dir: str, args: Sequence[str], run_cmd: RunCmd) -> str:
    res = run_cmd(["git", *args], cwd=repo_dir, check=False)
    if res.returncode != 0:
        raise GitReadError(status_failure_detail(res, f"git {args[0]} failed"))
    return res.stdout or ""


def _blobs_at(repo_dir: str, revision: str, run_cmd: RunCmd) -> dict[str, str]:
    listing = read_git(repo_dir, ["ls-tree", "-r", "-z", revision], run_cmd)
    entries = [entry.partition("\t") for entry in listing.split("\0") if entry]
    return {path: meta.split()[2] for meta, _tab, path in entries if meta.split()[1] == "blob"}


def _blob_text(repo_dir: str, blob: str | None, run_cmd: RunCmd) -> str | None:
    if blob is None:
        return None
    # why: the command runner decodes strictly, so a blob that is not UTF-8 is only readable through a file.
    unpacked = Path(repo_dir, read_git(repo_dir, ["unpack-file", blob], run_cmd).strip())
    try:
        return unpacked.read_text(encoding="utf-8", errors="replace")
    finally:
        unpacked.unlink()


def texts_at(repo_dir: str, revision: str, paths: Iterable[str], run_cmd: RunCmd) -> dict[str, str | None]:
    blobs = _blobs_at(repo_dir, revision, run_cmd)
    return {path: _blob_text(repo_dir, blobs.get(path), run_cmd) for path in paths}


def _texts_with_word(repo_dir: str, revision: str, word: str, run_cmd: RunCmd) -> list[str]:
    res = run_cmd(
        ["git", "grep", "--no-color", "-l", "-z", "-w", "-F", "-e", word, revision], cwd=repo_dir, check=False
    )
    if res.returncode > 1:
        raise GitReadError(status_failure_detail(res, "git grep failed"))
    paths = [entry.removeprefix(f"{revision}:") for entry in (res.stdout or "").split("\0")]
    return [text for text in texts_at(repo_dir, revision, paths, run_cmd).values() if text is not None]


def committed_paths_since(repo_dir: str, pre_resolver_head: str | None, run_cmd: RunCmd) -> set[str]:
    if not pre_resolver_head:
        return set()
    head_res = run_cmd(["git", "rev-parse", "--verify", "HEAD^{commit}"], cwd=repo_dir, check=False)
    head = (head_res.stdout or "").strip()
    if head_res.returncode != 0 or not head or head == pre_resolver_head:
        return set()
    diff_res = run_cmd(
        ["git", "diff", "--name-only", "--no-renames", "-z", pre_resolver_head, head],
        cwd=repo_dir,
        check=False,
    )
    if diff_res.returncode != 0:
        return set()
    return {normalise_touch_path(path) for path in (diff_res.stdout or "").split("\0") if path}


def has_uncommitted_edit(repo_dir: str, rel_path: str, run_cmd: RunCmd) -> bool:
    res = run_cmd(["git", "status", "--porcelain", "--", rel_path], cwd=repo_dir, check=False)
    return res.returncode == 0 and bool((res.stdout or "").strip())


def worktree_text(repo_dir: str, rel_path: str) -> str | None:
    path = Path(repo_dir, rel_path)
    if path.is_symlink():
        return str(path.readlink())
    return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else None


def unshared_changes(repo_dir: str, base: str, shared: Sequence[str], run_cmd: RunCmd) -> list[str]:
    tracked = read_git(repo_dir, ["diff", "--name-only", "--no-renames", "-z", base], run_cmd).split("\0")
    untracked = read_git(repo_dir, ["ls-files", "--others", "--exclude-standard", "-z"], run_cmd).split("\0")
    changed = {*tracked, *(path for path in untracked if not is_failure_mode_leftover(path))} - {"", *shared}
    # why: a ledger file never enters the commit, neither as a deletion nor as the place that keeps moved content.
    return sorted(path for path in changed if not is_ledger_path(path))


def _one_name_per_import(match: re.Match[str]) -> str:
    names = [name.strip() for name in re.sub(r"#[^\n]*", "", match[2]).strip("() \t\r\n").split(",")]
    return "\n".join(f"{match[1]} {name}" for name in names if name) or match[0]


def non_blank_lines(text: str) -> tuple[str, ...]:
    # why: a moved re-export is often regrouped, so each imported name is compared on its own.
    expanded = _FROM_IMPORT.sub(_one_name_per_import, text)
    # why: an entry of a list or of a JSON object gains or loses its comma when it moves to another position.
    lines = (line.rstrip().rstrip(",") for line in expanded.splitlines())
    return tuple(line for line in lines if line.strip())


def line_change(before_text: str | None, after_text: str | None) -> LineChange:
    before, after = (None if text is None else non_blank_lines(text) for text in (before_text, after_text))
    # why: a copy that was already there keeps nothing of a move, so equal lines are counted.
    old, new = (Counter(line.strip() for line in lines or ()) for lines in (before, after))
    return LineChange(before, after, set(new - old), set(old - new))


def is_imported_from(repo_dir: str, base: str, run_cmd: RunCmd, source: str, name: str) -> bool:
    module = Path(source).stem
    importer = re.compile(rf"from\s+[\w.]*\b{re.escape(module)}\s+import\s+{re.escape(name)}\b")
    texts = _texts_with_word(repo_dir, base, module, run_cmd)
    return any(importer.match(line.strip()) for text in texts for line in non_blank_lines(text))


def check_worktree_has_changes(repo_dir: str, pathspec: Sequence[str], run_cmd: RunCmd) -> tuple[bool, str | None]:
    status_cmd = ["git", "status", "--porcelain", "--untracked-files=all", *pathspec]
    res = run_cmd(status_cmd, cwd=repo_dir, check=False)
    if res.returncode != 0:
        return False, f"Resolver status failed: {status_failure_detail(res, 'git status failed')}"
    return has_changes_besides_leftovers(res.stdout), None


def parse_porcelain_z_paths(raw: str) -> list[str]:
    if not raw:
        return []
    tokens = raw.split("\0")
    paths: list[str] = []
    idx = 0
    while idx < len(tokens):
        token = tokens[idx]
        idx += 1
        if len(token) <= 3:
            continue
        status = token[:2]
        if status == "??" and is_failure_mode_leftover(token[3:]):
            continue
        paths.append(token[3:])
        if ("R" in status or "C" in status) and idx < len(tokens):
            if tokens[idx]:
                paths.append(tokens[idx])
            idx += 1
    return list(dict.fromkeys(paths))


def worktree_changed_paths_or_error(
    repo_dir: str, pathspec: Sequence[str], run_cmd: RunCmd
) -> tuple[list[str] | None, str | None]:
    cmd = ["git", "status", "--porcelain", "-z", "--untracked-files=all", *pathspec]
    status_proc = run_cmd(cmd, cwd=repo_dir, check=False)
    if status_proc.returncode != 0:
        return None, status_failure_detail(status_proc, "git status failed")
    return parse_porcelain_z_paths(status_proc.stdout or ""), None


def _restore_or_remove_budget_file(repo_dir: str, tracked_in_head: bool, run_cmd: RunCmd) -> str | None:
    if tracked_in_head:
        restore = ["git", "restore", "--source=HEAD", "--staged", "--worktree", "--", MODULE_BUDGET_CONFIG]
        res = run_cmd(restore, cwd=repo_dir, check=False)
        if res.returncode != 0:
            return f"Resolver budget restore failed: {status_failure_detail(res, 'git restore failed')}"
        return None
    rm_cmd = ["git", "rm", "-q", "--cached", "--ignore-unmatch", "--", MODULE_BUDGET_CONFIG]
    res = run_cmd(rm_cmd, cwd=repo_dir, check=False)
    if res.returncode != 0:
        return f"Resolver budget restore failed: {status_failure_detail(res, 'git rm failed')}"
    with contextlib.suppress(FileNotFoundError):
        os.remove(os.path.join(repo_dir, MODULE_BUDGET_CONFIG))
    return None


def restore_budget_config_checked(
    repo_dir: str,
    intent_data: dict[str, Any],
    run_cmd: RunCmd,
    log_stderr: Callable[[str], None],
) -> str | None:
    if module_budget_change_authorised(intent_data):
        return None
    status = run_cmd(["git", "status", "--porcelain", "--", MODULE_BUDGET_CONFIG], cwd=repo_dir, check=False)
    if status.returncode != 0:
        return f"Resolver status failed: {status_failure_detail(status, 'git status failed')}"
    if not (status.stdout or "").strip():
        return None
    tracked = run_cmd(["git", "cat-file", "-e", f"HEAD:{MODULE_BUDGET_CONFIG}"], cwd=repo_dir, check=False)
    if tracked.returncode != 0 and is_unreadable_object_text(tracked.stderr or ""):
        return f"Resolver budget check failed: {status_failure_detail(tracked, 'git cat-file failed')}"
    restore_err = _restore_or_remove_budget_file(repo_dir, tracked.returncode == 0, run_cmd)
    if restore_err is not None:
        return restore_err
    refusal = refusal_message()
    log_stderr(f"Resolver: {refusal}")
    return refusal
