from __future__ import annotations

import enum
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci_reverify import _same_commit
from sandbox_executor.flow.review.approval_fingerprint import (
    _AMENDED_STATUS,
    _INTENT_LEDGER,
    _INTENT_LEDGER_PATHS,
    _INTENT_REVISION_KEY,
    FINGERPRINT_VERSION,
    _adds_amendment_row,
    _is_own_row,
    _own_amendment_branches,
    approval_fingerprint_of,
    fingerprints_match,
    is_bookkeeping_only_move,
)
from sandbox_executor.git import run_git
from sandbox_executor.ledger.merged import plans_row_revision, read_merged_rows_at_ref
from sandbox_executor.review_intent_section import (
    INTENT_TEXT_REVISION_PREFIX,
    intent_section_revision,
    render_intent_section,
)

_SAME_HEAD = "same_head"
_SAME_FINGERPRINT = "same_fingerprint"
_BOOKKEEPING = "bookkeeping_only"
_CHANGED = "changed"
_UNKNOWN_CHANGE = "unknown"
_AMENDED = "amended"
_UNKNOWN_REVISION = "unknown_intent_revision"
_REVIEWED_HEAD_KEY = "reviewed_head"
_FINGERPRINT_KEY = "fingerprint"
_BASE_BRANCH_KEY = "base_branch"
_PASS_INTENT_REVISION_KEY = "pass_intent_revision"
_REUSED_INTENT_REVISION_KEY = "reused_intent_revision"
_FingerprintReader = Callable[[str, str | None, str | None], str | None]


class _Ledger(enum.Enum):
    UNREADABLE = "unreadable"


@dataclass(frozen=True)
class _ApprovalStanding:
    counts: bool
    how: str
    recorded: str | None = None
    current: str | None = None


def _is_inside_a_checkout(repo_dir: str) -> bool:
    folder = Path(repo_dir).resolve()
    for parent in (folder, *folder.parents):
        if (parent / ".git").exists() or ((parent / "HEAD").is_file() and (parent / "objects").is_dir()):
            return True
    return False


def _read_ledger_rows_at_ref(repo_dir: str, head: str) -> list[dict[str, Any]] | _Ledger:
    unread: list[list[str]] = []

    def recording_git(args: list[str], **options: Any) -> Any:
        unread.append(args)
        result = run_git(args, **options)
        if result.returncode == 0:
            unread.pop()
        return result

    listed = ["ls-tree", "-r", "--name-only", head, "--", *_INTENT_LEDGER_PATHS]
    try:
        listing = recording_git(listed, cwd=repo_dir, check=False)
    except OSError:
        unread.append(listed)
    if unread:
        return _Ledger.UNREADABLE
    rows = read_merged_rows_at_ref(repo_dir, head, _INTENT_LEDGER, git=recording_git)
    canonical = _INTENT_LEDGER_PATHS[0]
    # why: a head whose tree holds only pending fragments has no canonical ledger to show, which is not a failed read
    absent = [] if canonical in str(listing.stdout or "").splitlines() else [["show", f"{head}:{canonical}"]]
    if unread != absent:
        return _Ledger.UNREADABLE
    return rows


def _newest_amendment_revision(context: FlowContext, repo_dir: str, head: str) -> str | _Ledger | None:
    # why: a directory outside every checkout holds no ledger and no diff either, so only an equal head counts there
    if not _is_inside_a_checkout(repo_dir):
        return None
    rows = _read_ledger_rows_at_ref(repo_dir, head)
    if rows is _Ledger.UNREADABLE:
        return _Ledger.UNREADABLE
    branches = _own_amendment_branches(context)
    amended = [
        (plans_row_revision(row), index)
        for index, row in enumerate(rows)
        if row.get("status") == _AMENDED_STATUS and _is_own_row(row, branches)
    ]
    if not amended:
        return None
    newest = rows[max(amended)[1]]
    return f"{newest.get('amended_at')}@{newest.get('ledger_revision')}"


def _newest_own_intent_row(
    context: FlowContext, rows: Sequence[Mapping[str, Any]]
) -> Mapping[str, Any] | None:
    branches = _own_amendment_branches(context)
    own = [(plans_row_revision(row), index) for index, row in enumerate(rows) if _is_own_row(row, branches)]
    return rows[max(own)[1]] if own else None


def _head_intent_text_revision(context: FlowContext, repo_dir: str, head: str) -> str | _Ledger | None:
    if not _is_inside_a_checkout(repo_dir):
        return None
    rows = _read_ledger_rows_at_ref(repo_dir, head)
    if rows is _Ledger.UNREADABLE:
        return _Ledger.UNREADABLE
    own_row = _newest_own_intent_row(context, rows)
    if own_row is None:
        return None if _newest_amendment_revision(context, repo_dir, head) is None else _Ledger.UNREADABLE
    return intent_section_revision(render_intent_section(own_row, repo_dir))


def _seen_intent_revision(context: FlowContext, repo_dir: str, head: str) -> dict[str, str]:
    revision = _newest_amendment_revision(context, repo_dir, head) if head else None
    return {_INTENT_REVISION_KEY: revision} if isinstance(revision, str) else {}


def _prompt_intent_revision(
    context: FlowContext, repo_dir: str, head: str, captured: str | None
) -> dict[str, str]:
    if not head:
        return {}
    if _newest_amendment_revision(context, repo_dir, head) is None:
        return {}
    revision = captured or intent_section_revision(render_intent_section(context.intent_data, repo_dir))
    return {_INTENT_REVISION_KEY: revision}


def _text_revision_withdrawal(
    context: FlowContext, repo_dir: str, head: str, reviewed: str, stored: str
) -> str | None:
    current = _head_intent_text_revision(context, repo_dir, head)
    if current is _Ledger.UNREADABLE:
        return _UNKNOWN_REVISION
    if current is None:
        return None
    if current != stored:
        return _AMENDED
    if reviewed and not _same_commit(reviewed, head):
        added = _adds_amendment_row(repo_dir, reviewed, head, _own_amendment_branches(context))
        if added is None:
            return _UNKNOWN_REVISION
        if added:
            return _AMENDED
    return None


def _revision_withdrawal(context: FlowContext, repo_dir: str, head: str, record: Mapping[str, Any]) -> str | None:
    stored = record.get(_INTENT_REVISION_KEY)
    reviewed = str(record.get(_REVIEWED_HEAD_KEY) or "")
    if isinstance(stored, str) and stored.startswith(INTENT_TEXT_REVISION_PREFIX):
        return _text_revision_withdrawal(context, repo_dir, head, reviewed, stored)
    if stored:
        newest = _newest_amendment_revision(context, repo_dir, head)
        if newest == stored:
            return None
        return _AMENDED if isinstance(newest, str) else _UNKNOWN_REVISION
    if _same_commit(reviewed, head):
        return None
    added = _adds_amendment_row(repo_dir, reviewed, head, _own_amendment_branches(context)) if reviewed else None
    if added is None:
        # why: rows since an unreadable reviewed head cannot be listed, but a head with no amendment row has none
        return None if _newest_amendment_revision(context, repo_dir, head) is None else _UNKNOWN_REVISION
    return _AMENDED if added else None


def _diff_standing(
    context: FlowContext, repo_dir: str, head: str, record: Mapping[str, Any], fingerprint_of: _FingerprintReader
) -> _ApprovalStanding:
    reviewed = str(record.get(_REVIEWED_HEAD_KEY) or "")
    if _same_commit(reviewed, head):
        return _ApprovalStanding(True, _SAME_HEAD)
    if reviewed and is_bookkeeping_only_move(repo_dir, reviewed, head, _own_amendment_branches(context)):
        return _ApprovalStanding(True, _BOOKKEEPING)
    recorded = str(record.get(_FINGERPRINT_KEY) or "").strip() or None
    base = str(record.get(_BASE_BRANCH_KEY) or context.intent_data.get("target_branch") or "main")
    current = fingerprint_of(repo_dir, head, base) if (recorded or "").startswith(f"{FINGERPRINT_VERSION}:") else None
    if not current:
        return _ApprovalStanding(False, _UNKNOWN_CHANGE, recorded)
    how = _SAME_FINGERPRINT if fingerprints_match(recorded, current) else _CHANGED
    return _ApprovalStanding(how == _SAME_FINGERPRINT, how, recorded, current)


# why: the intent revision is judged first, so an equal diff never keeps an approval given under an earlier intent
def _approval_counts(
    context: FlowContext,
    repo_dir: str,
    head: str | None,
    record: Mapping[str, Any],
    fingerprint_of: _FingerprintReader = approval_fingerprint_of,
) -> _ApprovalStanding:
    if not head:
        return _ApprovalStanding(False, _UNKNOWN_CHANGE, str(record.get(_FINGERPRINT_KEY) or "").strip() or None)
    withdrawn = _revision_withdrawal(context, repo_dir, head, record)
    if withdrawn is not None:
        return _ApprovalStanding(False, withdrawn)
    return _diff_standing(context, repo_dir, head, record, fingerprint_of)
