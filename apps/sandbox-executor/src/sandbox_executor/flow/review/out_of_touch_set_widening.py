from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeGuard

from sandbox_executor.calibration_evaluated_sha import is_ledger_only_commit
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.ledger_commit import (
    _first_parent_commits,
    _push_ledger_only_tip_error,
    _verified_rev,
)
from sandbox_executor.out_of_touch_set_evidence import OutOfTouchSetRequest, _is_repository_relative
from sandbox_executor.touch_set import normalise_touch_path

_BLOCK_KIND_KEY = "kind"
_OUT_OF_TOUCH_SET_BLOCK_KIND = "out-of-touch-set"


def _mark_out_of_touch_set_block(record: dict[str, Any]) -> dict[str, Any]:
    record[_BLOCK_KIND_KEY] = _OUT_OF_TOUCH_SET_BLOCK_KIND
    return record


def _recorded_path_tokens(record: Mapping[str, Any]) -> tuple[str, ...]:
    recorded = record.get("paths")
    if not isinstance(recorded, list):
        return ()
    return tuple(token.strip() for token in recorded if isinstance(token, str) and token.strip())


def _is_out_of_touch_set_block(record: Mapping[str, Any]) -> bool:
    if _BLOCK_KIND_KEY in record:
        return record[_BLOCK_KIND_KEY] == _OUT_OF_TOUCH_SET_BLOCK_KIND
    # why: a record checkpointed before the kind mark existed is recognised by the paths only this block writes.
    return bool(_recorded_path_tokens(record))


def _is_block_to_decide_again(record: Any, repo_dir: str, head_sha: str) -> TypeGuard[Mapping[str, Any]]:
    if not isinstance(record, Mapping) or not _is_out_of_touch_set_block(record):
        return False
    recorded_head = record.get("head_sha")
    if not isinstance(recorded_head, str) or not recorded_head or not head_sha:
        return False
    if recorded_head == head_sha:
        return True
    # why: an intent amendment row or a deferred ledger commit moves the head without changing the reviewed diff.
    ledger_moves = _first_parent_commits(repo_dir, recorded_head, head_sha)
    return bool(ledger_moves) and all(is_ledger_only_commit(repo_dir, sha) for sha in ledger_moves)


# why: the correction row lands on the origin head, so a local tip ahead of origin would diverge from it.
def _unpublished_local_tip_refusal(context: FlowContext, branch: str) -> str | None:
    error = _push_ledger_only_tip_error(context, branch)
    if error is None:
        return None
    return f"the local execution branch is ahead of origin and its ledger commits could not be pushed: {error}"


def _unsynced_local_tip_refusal(repo_dir: str, branch: str, pushed_head: str) -> str | None:
    local_head = _verified_rev(repo_dir, f"refs/heads/{branch}")
    if not local_head or local_head == pushed_head:
        return None
    return "the plans correction row was pushed but the local execution branch could not be fast-forwarded to it"


def _recorded_finding_ids(record: Mapping[str, Any]) -> tuple[str, ...]:
    recorded = record.get("finding_ids")
    if not isinstance(recorded, list):
        return ()
    return tuple(dict.fromkeys(str(finding_id) for finding_id in recorded if finding_id))


def _request_from_block(record: Mapping[str, Any]) -> OutOfTouchSetRequest:
    finding_ids = _recorded_finding_ids(record)
    first_finding = finding_ids[0] if finding_ids else ""
    paths: dict[str, None] = {}
    rejected: dict[str, None] = {}
    for token in _recorded_path_tokens(record):
        if _is_repository_relative(token):
            paths.setdefault(normalise_touch_path(token), None)
        else:
            rejected.setdefault(token, None)
    reasons = tuple((path, first_finding) for path in paths)
    return OutOfTouchSetRequest(tuple(paths), finding_ids, reasons, tuple(rejected))
