from __future__ import annotations

from collections.abc import Mapping
from typing import Any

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
