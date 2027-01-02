from __future__ import annotations

import os
import shlex
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow.child_progress import _PARENT_AMENDMENT_KEY
from sandbox_executor.flow.git_refs import (
    GIT_REMOTE_TIMEOUT_SECONDS,
    LOCAL_HEAD_REF_PREFIX,
    ORIGIN_REMOTE,
)
from sandbox_executor.flow.review.approval_fingerprint import (
    _AMENDED_STATUS,
    _INTENT_LEDGER,
    _is_own_row,
    _own_amendment_branches,
)
from sandbox_executor.flow.stages.split_amendment import _SPLIT_AMENDMENT_KEY, _decomposition_payload
from sandbox_executor.git import run_git
from sandbox_executor.intent_refresh import SCOPE_EXPANSION_FIELD, with_engine_recorded_expansions
from sandbox_executor.ledger.fragments import LEDGER_DIR_REL, pending_rel_dir
from sandbox_executor.ledger.lock import LedgerRewriteError
from sandbox_executor.ledger.merged import merge_rows, parse_jsonl_rows, plans_row_revision
from sandbox_executor.redaction import redact_agent_secrets

CHECKPOINT_AMENDMENT_REVISION_KEY = "amendment_revision"
_CANONICAL_LEDGER = f"{LEDGER_DIR_REL}/{_INTENT_LEDGER}"
_PENDING_LEDGER_DIR = pending_rel_dir(_INTENT_LEDGER)
_INTENT_LEDGER_PATHS = (_CANONICAL_LEDGER, _PENDING_LEDGER_DIR)
_IGNORED_ROW_KEYS = frozenset({"amended_at", "created_at", "ledger_revision", "scope_widening"})
_GIT_ERRORS = (OSError, subprocess.SubprocessError, TimeoutError, UnicodeDecodeError, ValueError, LedgerRewriteError)


def amendment_revision_token(row: Mapping[str, Any]) -> str:
    return f"{row.get('amended_at')}@{row.get('ledger_revision')}"


def _resolve_repo_dir(args: Any, context: Any) -> str:
    explicit = getattr(args, "target_worktree", None)
    if isinstance(explicit, str) and explicit and explicit != ".":
        return explicit
    stored = getattr(context, "target_worktree", None)
    if isinstance(stored, str) and stored:
        return stored
    return explicit if isinstance(explicit, str) and explicit else "."


def _origin_url(repo_dir: str) -> str | None:
    if not os.path.isdir(repo_dir):
        return None
    try:
        proc = run_git(["remote", "get-url", ORIGIN_REMOTE], cwd=repo_dir, check=False)
    except _GIT_ERRORS:
        return None
    url = str(proc.stdout or "").strip()
    return url if proc.returncode == 0 and url else None


def _resolve_origin_source(repo_dir: str, origin_url: str) -> str:
    if "://" in origin_url or os.path.isabs(origin_url):
        return origin_url
    candidate = os.path.join(repo_dir, origin_url)
    return os.path.abspath(candidate) if os.path.exists(candidate) else origin_url


def _format_git_failure(proc: Any, fallback: str) -> str:
    detail = str(proc.stderr or proc.stdout or "").strip()
    return redact_agent_secrets(detail) if detail else fallback


def _origin_branch_tip(repo_dir: str, intent_branch: str) -> tuple[str | None, str | None]:
    ref_name = f"{LOCAL_HEAD_REF_PREFIX}{intent_branch}"
    try:
        proc = run_git(
            ["ls-remote", ORIGIN_REMOTE, ref_name],
            cwd=repo_dir,
            check=False,
            timeout=GIT_REMOTE_TIMEOUT_SECONDS,
        )
    except _GIT_ERRORS as exc:
        return None, redact_agent_secrets(str(exc)) or type(exc).__name__
    if proc.returncode != 0:
        return None, _format_git_failure(proc, f"git ls-remote exited with status {proc.returncode}")
    for line in str(proc.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == ref_name:
            return parts[0], None
    return None, None


def _commit_present_locally(repo_dir: str, commit_sha: str) -> bool:
    try:
        proc = run_git(["cat-file", "-e", f"{commit_sha}^{{commit}}"], cwd=repo_dir, check=False)
    except _GIT_ERRORS:
        return False
    return proc.returncode == 0


def _list_ledger_paths(git_dir: str, ref: str) -> tuple[list[str] | None, str | None]:
    try:
        proc = run_git(["ls-tree", "-r", "--name-only", ref, "--", *_INTENT_LEDGER_PATHS], cwd=git_dir, check=False)
    except _GIT_ERRORS as exc:
        return None, redact_agent_secrets(str(exc)) or type(exc).__name__
    if proc.returncode != 0:
        return None, _format_git_failure(proc, f"git ls-tree exited with status {proc.returncode}")
    paths = [line.strip() for line in str(proc.stdout or "").splitlines() if line.strip()]
    return paths, None


def _read_ref_rows(git_dir: str, ref: str, path: str) -> tuple[list[dict[str, Any]] | None, str | None]:
    try:
        proc = run_git(["show", f"{ref}:{path}"], cwd=git_dir, check=False)
    except _GIT_ERRORS as exc:
        return None, redact_agent_secrets(str(exc)) or type(exc).__name__
    if proc.returncode != 0:
        return None, _format_git_failure(proc, f"git show {path} exited with status {proc.returncode}")
    bad_lines: list[str] = []

    def record_bad_line(line_no: int, exc: Exception) -> None:
        bad_lines.append(f"{path}:{line_no}: {exc}")

    rows = parse_jsonl_rows(str(proc.stdout or ""), on_bad_line=record_bad_line)
    if bad_lines:
        return None, f"corrupt JSONL in {bad_lines[0]}"
    return rows, None


def _read_strict_rows_from_repo(git_dir: str, ref: str) -> tuple[list[dict[str, Any]] | None, str | None]:
    paths, list_error = _list_ledger_paths(git_dir, ref)
    if list_error is not None or paths is None:
        return None, list_error
    canonical_rows: list[dict[str, Any]] = []
    if _CANONICAL_LEDGER in paths:
        loaded, read_error = _read_ref_rows(git_dir, ref, _CANONICAL_LEDGER)
        if read_error is not None or loaded is None:
            return None, read_error
        canonical_rows = loaded
    fragment_prefix = f"{_PENDING_LEDGER_DIR}/"
    fragment_paths = sorted(path for path in paths if path.startswith(fragment_prefix) and path.endswith(".jsonl"))
    fragment_row_lists: list[list[dict[str, Any]]] = []
    for path in fragment_paths:
        loaded, read_error = _read_ref_rows(git_dir, ref, path)
        if read_error is not None or loaded is None:
            return None, read_error
        fragment_row_lists.append(loaded)
    if not fragment_row_lists:
        return canonical_rows, None
    return merge_rows(_INTENT_LEDGER, canonical_rows, fragment_row_lists), None


def _read_strict_intent_rows(
    repo_dir: str, origin_url: str, intent_branch: str, tip: str
) -> tuple[list[dict[str, Any]] | None, str | None]:
    if _commit_present_locally(repo_dir, tip):
        return _read_strict_rows_from_repo(repo_dir, tip)
    # why: fetching into an isolated bare repo inspects origin-only commits without mutating repo_dir or its .git
    with tempfile.TemporaryDirectory(prefix="holon-origin-check-") as temp_dir:
        try:
            init_proc = run_git(["init", "-q", "--bare", temp_dir], cwd=temp_dir, check=False)
            if init_proc.returncode != 0:
                return None, _format_git_failure(init_proc, "git init failed for isolated origin inspection")
            source = _resolve_origin_source(repo_dir, origin_url)
            fetch_proc = run_git(
                ["fetch", "-q", "--no-tags", source, f"{LOCAL_HEAD_REF_PREFIX}{intent_branch}"],
                cwd=temp_dir,
                check=False,
                timeout=GIT_REMOTE_TIMEOUT_SECONDS,
            )
        except _GIT_ERRORS as exc:
            return None, redact_agent_secrets(str(exc)) or type(exc).__name__
        if fetch_proc.returncode != 0:
            return None, _format_git_failure(fetch_proc, f"git fetch exited with status {fetch_proc.returncode}")
        return _read_strict_rows_from_repo(temp_dir, "FETCH_HEAD")


def _newest_own_amendment_row(context: Any, rows: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    branches = _own_amendment_branches(context)
    own = [
        (plans_row_revision(row), index)
        for index, row in enumerate(rows)
        if row.get("status") == _AMENDED_STATUS and _is_own_row(row, branches)
    ]
    return rows[max(own)[1]] if own else None


def _field_matches(key: str, row_value: Any, checkpoint_value: Any) -> bool:
    if key == SCOPE_EXPANSION_FIELD:
        return with_engine_recorded_expansions(row_value, checkpoint_value) == checkpoint_value
    return checkpoint_value == row_value


def _checkpoint_matches_amendment(
    context: Any, newest: Mapping[str, Any], runtime_metadata_keys: frozenset[str]
) -> bool:
    ckpt_intent = context.intent_data if isinstance(context.intent_data, Mapping) else {}
    if CHECKPOINT_AMENDMENT_REVISION_KEY in ckpt_intent:
        return ckpt_intent.get(CHECKPOINT_AMENDMENT_REVISION_KEY) == amendment_revision_token(newest)
    ignored = runtime_metadata_keys | _IGNORED_ROW_KEYS
    for key, row_value in newest.items():
        if key in ignored:
            continue
        if key not in ckpt_intent or not _field_matches(key, row_value, ckpt_intent.get(key)):
            return False
    if _SPLIT_AMENDMENT_KEY in newest:
        payload = _decomposition_payload(context)
        if payload is not None and _PARENT_AMENDMENT_KEY not in payload:
            return False
    return True


def _recovery_command(args: Any, checkpoint_path: str) -> str:
    intent_file = getattr(args, "intent_file", None)
    intent_arg = intent_file if isinstance(intent_file, str) and intent_file.strip() else "<intent_file>"
    parts = ["holon", "flow", intent_arg, "--checkpoint", checkpoint_path, "--amend-intent"]
    target_worktree = getattr(args, "target_worktree", None)
    if isinstance(target_worktree, str) and target_worktree and target_worktree != ".":
        parts.extend(["--target-worktree", target_worktree])
    return shlex.join(parts)


def refuse_stale_amendment_checkpoint(
    args: Any, context: Any, checkpoint_path: str, runtime_metadata_keys: frozenset[str]
) -> None:
    if getattr(args, "amend_intent", False):
        return
    intent_branch = getattr(context, "intent_branch", None)
    if not isinstance(intent_branch, str) or not intent_branch.strip():
        return
    repo_dir = _resolve_repo_dir(args, context)
    origin_url = _origin_url(repo_dir)
    if origin_url is None:
        return
    recovery = _recovery_command(args, checkpoint_path)
    tip, tip_error = _origin_branch_tip(repo_dir, intent_branch)
    if tip_error is not None:
        raise CliRefusal(
            f"Error: could not read the newest amendment row on 'origin/{intent_branch}': {tip_error}. "
            f"No file or branch was modified and no stage ran. Run `{recovery}` to complete an in-progress amendment."
        )
    if tip is None:
        return
    rows, read_error = _read_strict_intent_rows(repo_dir, origin_url, intent_branch, tip)
    if read_error is not None or rows is None:
        raise CliRefusal(
            f"Error: could not read the newest amendment row on 'origin/{intent_branch}': {read_error}. "
            f"No file or branch was modified and no stage ran. Run `{recovery}` to complete an in-progress amendment."
        )
    newest = _newest_own_amendment_row(context, rows)
    if newest is None:
        return
    if not _checkpoint_matches_amendment(context, newest, runtime_metadata_keys):
        revision = amendment_revision_token(newest)
        raise CliRefusal(
            f"Error: checkpoint '{checkpoint_path}' is older than the newest amendment row ({revision}) on "
            f"'origin/{intent_branch}'. No file or branch was modified and no stage ran. "
            f"Run `{recovery}` to complete the amendment."
        )
