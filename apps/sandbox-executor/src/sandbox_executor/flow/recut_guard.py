from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from sandbox_executor.config_env_keys import MAINTAINER_AUTH_ENV_VAR
from sandbox_executor.intent_payload_rules import scope_path
from sandbox_executor.touch_set import TouchSetEntry, entry_matches, normalise_touch_path

_ROOT_INTENT_BRANCH_RE = re.compile(r"^(I-[^/]+)/_$")
_CALIBRATED_BRANCH_RE = re.compile(r"^(I-[^/]+)/(?:.+/)?calibrated$")
_ISSUE_NUMBER_RE = re.compile(r"^#?(\d+)$")
_ROOT_BRANCH_SUFFIX = "/_"
_NO_PARENT_VALUES = ("", "NONE")
_AMEND_AND_RESUME = (
    "Amend the intent and resume the unfinished flow from its checkpoint: "
    "holon flow <intent file> --checkpoint <checkpoint> --amend-intent."
)
_SEVERAL_UNFINISHED = (
    " A re-cut supersedes one intent, so every other unfinished intent named here must be resumed or finished first."
)


@dataclass(frozen=True)
class OriginIntentRefs:
    root_intent_ids: tuple[str, ...]
    calibrated_intent_ids: frozenset[str]


def origin_intent_refs(branch_names: Iterable[str]) -> OriginIntentRefs:
    root_ids: list[str] = []
    calibrated_ids: set[str] = set()
    for name in (raw.strip() for raw in branch_names):
        if root := _ROOT_INTENT_BRANCH_RE.match(name):
            root_ids.append(root.group(1))
        elif calibrated := _CALIBRATED_BRANCH_RE.match(name):
            calibrated_ids.add(calibrated.group(1))
    return OriginIntentRefs(tuple(dict.fromkeys(root_ids)), frozenset(calibrated_ids))


def _row_intent_id(row: Mapping[str, Any]) -> str:
    branch = row.get("branch")
    return branch.strip().removesuffix(_ROOT_BRANCH_SUFFIX) if isinstance(branch, str) else ""


def unfinished_intent_ids(
    refs: OriginIntentRefs, own_intent_id: str, target_ledger_rows: Iterable[Mapping[str, Any]]
) -> list[str]:
    finished = {_row_intent_id(row) for row in target_ledger_rows} | refs.calibrated_intent_ids | {own_intent_id}
    return [intent_id for intent_id in refs.root_intent_ids if intent_id not in finished]


def newest_intent_row(rows: Iterable[Mapping[str, Any]], intent_id: str) -> dict[str, Any] | None:
    own_rows = [row for row in rows if _row_intent_id(row) == intent_id]
    return dict(own_rows[-1]) if own_rows else None


def has_parent_intent(intent: Mapping[str, Any]) -> bool:
    parent = intent.get("parent_intent_id")
    return parent is not None and str(parent).strip() not in _NO_PARENT_VALUES


def _issue_number(work_item: Any) -> int | None:
    if isinstance(work_item, bool):
        return None
    if isinstance(work_item, int):
        return work_item if work_item > 0 else None
    numbered = _ISSUE_NUMBER_RE.match(work_item.strip()) if isinstance(work_item, str) else None
    return int(numbered.group(1)) if numbered else None


def _scope_paths(intent: Mapping[str, Any]) -> list[str]:
    raw_scope = intent.get("scope")
    if not isinstance(raw_scope, list):
        return []
    cleaned = (normalise_touch_path(scope_path(raw)) for raw in raw_scope if isinstance(raw, str))
    return list(dict.fromkeys(path for path in cleaned if path))


def _is_shared(path: str, other: str) -> bool:
    matching = path == other or entry_matches(TouchSetEntry(path), other)
    return matching or entry_matches(TouchSetEntry(other), path)


def _shared_scope_paths(payload: Mapping[str, Any], earlier_row: Mapping[str, Any]) -> list[str]:
    earlier_paths = _scope_paths(earlier_row)
    return [path for path in _scope_paths(payload) if any(_is_shared(path, other) for other in earlier_paths)]


def _superseded_intent_id(recut: Any) -> str:
    if not isinstance(recut, Mapping):
        return ""
    reason, superseded = recut.get("reason"), recut.get("supersedes_intent")
    if not isinstance(reason, str) or not reason.strip() or not isinstance(superseded, str):
        return ""
    return superseded.strip().removesuffix(_ROOT_BRANCH_SUFFIX)


def _is_deliberate_recut(recut: Any, sharing_intent_ids: list[str]) -> bool:
    return len(sharing_intent_ids) == 1 and _superseded_intent_id(recut) == sharing_intent_ids[0]


# why: a superseded intent is never merged or calibrated, so without this it would block every later re-cut.
def unsuperseded_intent_rows(
    earlier_rows: Mapping[str, Mapping[str, Any]], target_ledger_rows: Iterable[Mapping[str, Any]]
) -> dict[str, dict[str, Any]]:
    superseded = {
        (_superseded_intent_id(row.get("recut")), _issue_number(row.get("work_item")))
        for row in (*target_ledger_rows, *earlier_rows.values())
    }
    return {
        intent_id: dict(row)
        for intent_id, row in earlier_rows.items()
        if (intent_id, _issue_number(row.get("work_item"))) not in superseded
    }


def _refusal_text(work_item: int, sharing: Mapping[str, list[str]], deliberate: bool) -> str:
    unfinished = "; ".join(
        f"intent '{intent_id}' shares the scope path(s) {', '.join(shared)}" for intent_id, shared in sharing.items()
    )
    recut_object = f'{{"supersedes_intent": "{next(iter(sharing))}", "reason": "<why the earlier intent was wrong>"}}'
    several = _SEVERAL_UNFINISHED if len(sharing) > 1 else ""
    unauthorised = (
        " The intent file's 'recut' object names the unfinished intent, but the override needs the maintainer "
        f"authorisation token: set {MAINTAINER_AUTH_ENV_VAR} to the first line of the maintainer token file."
        if deliberate
        else ""
    )
    return (
        f"{_AMEND_AND_RESUME} A fresh intent for unfinished work is refused: an earlier intent is unfinished for the "
        f"same work item #{work_item}: {unfinished}. Resume the unfinished intent from its checkpoint (holon flow "
        "<intent file> --checkpoint <checkpoint>, with --amend-intent when its scope must change) instead of cutting "
        "a new intent. A deliberate override must carry a 'recut' object in the intent file: "
        f"{recut_object}, and it also needs the maintainer authorisation token.{several}{unauthorised}"
    )


def recut_refusal(
    payload: Mapping[str, Any], earlier_rows: Mapping[str, Mapping[str, Any]], *, maintainer_authorised: bool = False
) -> str | None:
    work_item = _issue_number(payload.get("work_item"))
    if work_item is None:
        return None
    sharing = {
        intent_id: shared
        for intent_id, row in earlier_rows.items()
        if _issue_number(row.get("work_item")) == work_item
        and not has_parent_intent(row)
        and (shared := _shared_scope_paths(payload, row))
    }
    if not sharing:
        return None
    deliberate = _is_deliberate_recut(payload.get("recut"), list(sharing))
    if deliberate and maintainer_authorised:
        return None
    return _refusal_text(work_item, sharing, deliberate)
