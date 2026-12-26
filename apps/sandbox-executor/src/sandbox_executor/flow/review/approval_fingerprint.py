from __future__ import annotations

import hashlib
import json
import logging
import posixpath
import subprocess
from collections.abc import Collection, Mapping
from typing import Any

from sandbox_executor.flow.github.ci_final_head import BOOKKEEPING_PATH_PREFIXES
from sandbox_executor.git import run_git
from sandbox_executor.git_object_retry import run_completed_with_object_retry
from sandbox_executor.git_retry_state import subprocess_probe
from sandbox_executor.ledger.fragments import LEDGER_DIR_REL, pending_rel_dir
from sandbox_executor.ref_names import from_branch_ref

logger = logging.getLogger(__name__)

# why: the version prefix keeps a later reduction from matching an older one: a pf1 approval never matches pf2
FINGERPRINT_VERSION = "pf2"
FINGERPRINT_HEX_CHARS = 40
# why: mirrors scripts/ci_bookkeeping_gate.BOOKKEEPING_SUFFIXES; a parity test keeps the two equal
BOOKKEEPING_PATH_SUFFIXES = (".md", ".json", ".jsonl")
# why: *[!.]* needs a non-dot before the suffix, like splitext, so plans/.json stays reviewable
FINGERPRINT_EXCLUDED_PATHSPECS = tuple(
    f":(exclude,glob){prefix}**/*[!.]*{suffix}"
    for prefix in BOOKKEEPING_PATH_PREFIXES
    for suffix in BOOKKEEPING_PATH_SUFFIXES
)
APPROVAL_RECORD_KEYS = ("target_commit", "approval_fingerprint", "base_branch", "carried_from", "carried_to")
_INTENT_REVISION_KEY = "intent_revision"
_GIT_TIMEOUT_SECONDS = 60
_RAW_DIFF_FIELD_COUNT = 5
_INTENT_LEDGER = "intents.jsonl"
_INTENT_LEDGER_PATHS = (f"{LEDGER_DIR_REL}/{_INTENT_LEDGER}", pending_rel_dir(_INTENT_LEDGER))
_AMENDED_STATUS = "amended"


def reviewable_pathspecs() -> tuple[str, ...]:
    return ("--", ".", *FINGERPRINT_EXCLUDED_PATHSPECS)


def is_bookkeeping_path(path: str) -> bool:
    root, _, rest = path.partition("/")
    return f"{root}/" in BOOKKEEPING_PATH_PREFIXES and posixpath.splitext(rest)[1] in BOOKKEEPING_PATH_SUFFIXES


def _git_bytes(repo_dir: str, args: list[str], stdin: bytes | None = None) -> bytes | None:
    command = ["git", *args]

    def attempt(data: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            command,
            cwd=repo_dir,
            input=data,
            capture_output=True,
            check=False,
            timeout=_GIT_TIMEOUT_SECONDS,
        )

    proc = run_completed_with_object_retry(
        command,
        attempt,
        subprocess_probe(repo_dir, None, _GIT_TIMEOUT_SECONDS),
        stdin_text=stdin,
    )
    return proc.stdout if proc.returncode == 0 else None


def _raw_lines(raw: bytes) -> list[str]:
    fields = raw.split(b"\0")
    lines = []
    for index in range(0, len(fields) - 1, 2):
        meta, path = fields[index].decode("ascii", "replace"), fields[index + 1].decode("utf-8", "surrogateescape")
        parts = meta.lstrip(":").split()
        if len(parts) == _RAW_DIFF_FIELD_COUNT:
            _old_mode, new_mode, _old_blob, new_blob, status = parts
            lines.append(f"{status} {new_mode} {new_blob} {path}")
    return sorted(lines)


# why: patch-id context lines make non-overlapping edits to a shared file change it: a re-review, never a missed one
def pr_change_fingerprint(repo_dir: str, head: str, target_ref: str) -> str | None:
    base = run_git(["merge-base", head, target_ref], cwd=repo_dir, check=False)
    base_sha = str(base.stdout or "").strip()
    if base.returncode != 0 or not base_sha:
        return None
    span = [base_sha, head]
    raw = _git_bytes(repo_dir, ["diff", "--raw", "--no-abbrev", "-z", "--no-renames", *span, *reviewable_pathspecs()])
    lines = _raw_lines(raw or b"")
    if not lines:
        return None
    diff = _git_bytes(repo_dir, ["diff", "--full-index", "--binary", "--no-renames", *span, *reviewable_pathspecs()])
    patch_id = _git_bytes(repo_dir, ["patch-id", "--stable"], stdin=diff) if diff is not None else None
    if patch_id is None:
        return None
    patch_ids = sorted(line.split()[0] for line in patch_id.decode("ascii", "replace").splitlines() if line.strip())
    # why: mode-only, empty-file and binary changes carry no text hunk for patch-id, so the raw lines are hashed too
    material = "\n".join([FINGERPRINT_VERSION, *patch_ids, *lines]).encode("utf-8", "surrogateescape")
    return f"{FINGERPRINT_VERSION}:{hashlib.sha256(material).hexdigest()[:FINGERPRINT_HEX_CHARS]}"


def approval_fingerprint_of(repo_dir: str, head: str | None, base_branch: str | None) -> str | None:
    if not head or head == "HEAD" or not base_branch:
        return None
    try:
        return pr_change_fingerprint(repo_dir, head, f"refs/remotes/origin/{base_branch}")
    except Exception as exc:
        logger.debug("Could not fingerprint %s against %s: %s", head, base_branch, exc)
        return None


def _added_rows(diff: bytes) -> list[Any]:
    rows = []
    for line in diff.decode("utf-8", "replace").splitlines():
        if not line.startswith("+") or line.startswith("+++"):
            continue
        try:
            rows.append(json.loads(line[1:]))
        except json.JSONDecodeError:
            continue
    return rows


def _own_amendment_branches(context: Any) -> frozenset[str]:
    intent_data = getattr(context, "intent_data", None)
    recorded = intent_data.get("branch") if isinstance(intent_data, Mapping) else None
    names = (recorded, getattr(context, "intent_branch", None))
    return frozenset(from_branch_ref(name) for name in names if isinstance(name, str) and from_branch_ref(name))


def _is_own_row(row: Mapping[str, Any], branches: Collection[str] | None) -> bool:
    branch = row.get("branch")
    # why: a row without a branch cannot be shown to belong to another flow, so it withdraws the approval
    return not branches or not isinstance(branch, str) or from_branch_ref(branch) in branches


# why: an amendment row changes what the reviewers must hold the work to, so it never rides on an earlier approval
def _adds_amendment_row(
    repo_dir: str, approved: str, head: str, branches: Collection[str] | None = None
) -> bool | None:
    try:
        span = [approved, head, "--", *_INTENT_LEDGER_PATHS]
        diff = _git_bytes(repo_dir, ["diff", "--unified=0", "--no-renames", *span])
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("Could not diff the intent ledger %s..%s: %s", approved, head, exc)
        return None
    # why: None is "could not read", which is neither answer: an approval may name a commit this clone has not fetched
    if diff is None:
        return None
    # why: a base merge brings other flows' amended rows, which change nothing this approval was held to
    return any(
        isinstance(row, dict) and row.get("status") == _AMENDED_STATUS and _is_own_row(row, branches)
        for row in _added_rows(diff)
    )


def is_bookkeeping_only_move(repo_dir: str, approved: str, head: str, branches: Collection[str] | None = None) -> bool:
    if _adds_amendment_row(repo_dir, approved, head, branches) is not False:
        return False
    try:
        names = run_git(["diff", "--name-only", "--no-renames", approved, head], cwd=repo_dir, check=False)
    except (OSError, TimeoutError) as exc:
        logger.debug("Could not diff %s..%s: %s", approved, head, exc)
        return False
    paths = [line for line in str(names.stdout or "").splitlines() if line.strip()]
    return names.returncode == 0 and bool(paths) and all(is_bookkeeping_path(path) for path in paths)


def approval_record(consensus_data: Mapping[str, Any]) -> dict[str, Any]:
    record = {key: consensus_data.get(key) for key in APPROVAL_RECORD_KEYS}
    if consensus_data.get(_INTENT_REVISION_KEY):
        record[_INTENT_REVISION_KEY] = consensus_data[_INTENT_REVISION_KEY]
    return record


def fingerprints_match(first: str | None, second: str | None) -> bool:
    if not first or not second:
        return False
    return first == second
