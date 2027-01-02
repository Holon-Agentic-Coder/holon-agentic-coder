from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import batched
from typing import Any

from sandbox_executor.flow.git_refs import (
    LOCAL_HEAD_REF_PREFIX,
    ORIGIN_REF_PREFIX,
    _branch_prefix_refspec,
    _fetch_refspecs_error,
)
from sandbox_executor.git import run_git
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.ledger.fragments import LEDGER_DIR_REL, pending_rel_dir
from sandbox_executor.plan_paths import bare_branch
from sandbox_executor.ref_names import INTENT_SUFFIX, execution_id_of

_SUB_INTENT_FIELD = "sub_intent"
_INTENTS_LEDGER = "intents.jsonl"
_REFS_PER_SEARCH = 500
_AMENDED_PARENT_HEADING = "\n\nAmended parent intent:"


class _SubIntentLookupError(RuntimeError):
    pass


@dataclass(frozen=True)
class _SubIntentRecord:
    branch: str
    slug: str
    acceptance: str


def _recorded_sub_intent(rows: Iterable[dict[str, Any]], branch: str) -> _SubIntentRecord | None:
    # why: a child branch also carries its ancestors' rows, and those describe the ancestors' own sub-intents
    own_rows = [row for row in rows if bare_branch(str(row.get("branch") or "")) == bare_branch(branch)]
    for row in reversed(own_rows):
        sub_intent = row.get(_SUB_INTENT_FIELD)
        if isinstance(sub_intent, dict) and sub_intent.get("slug"):
            return _SubIntentRecord(branch, str(sub_intent["slug"]), str(sub_intent.get("acceptance") or ""))
    return None


def _fetch_child_branches(repo_dir: str, plan_branch: str) -> None:
    plan = bare_branch(plan_branch)
    old_form_children = f"+{LOCAL_HEAD_REF_PREFIX}{plan}--*:{ORIGIN_REF_PREFIX}{plan}--*"
    error = _fetch_refspecs_error(repo_dir, [_branch_prefix_refspec(plan), old_form_children])
    if error is not None:
        raise _SubIntentLookupError(
            f"could not fetch the child branches of '{plan_branch}' from origin, so no sub-intent branch is named: "
            f"{error}"
        )


def _list_sub_intent_records(repo_dir: str, plan_branches: Iterable[str]) -> list[_SubIntentRecord]:
    records = (
        _recorded_sub_intent(read_merged_rows_at_ref(repo_dir, f"{ORIGIN_REF_PREFIX}{branch}", _INTENTS_LEDGER), branch)
        for branch in sorted(plan_branches)
    )
    return [record for record in records if record is not None]


def _known_plan_and_execution_refs(repo_dir: str) -> list[str]:
    listed = run_git(["for-each-ref", "--format=%(refname)", ORIGIN_REF_PREFIX], cwd=repo_dir, check=False)
    refs = listed.stdout.splitlines() if listed.returncode == 0 else []
    return [ref for ref in refs if ref.endswith(INTENT_SUFFIX) and execution_id_of(ref).startswith(("P-", "E-"))]


def _list_known_sub_intents(repo_dir: str) -> list[_SubIntentRecord]:
    ledgers = [f":(top){LEDGER_DIR_REL}/{_INTENTS_LEDGER}", f":(top){pending_rel_dir(_INTENTS_LEDGER)}"]
    matching: set[str] = set()
    # why: reading every ledger costs several git calls per branch, and few branches in a repository record a sub-intent
    for refs in batched(_known_plan_and_execution_refs(repo_dir), _REFS_PER_SEARCH, strict=False):
        search = ["grep", "-l", "-F", "-e", json.dumps(_SUB_INTENT_FIELD), *refs, "--", *ledgers]
        found = run_git(search, cwd=repo_dir, check=False).stdout.splitlines()
        matching |= {line.partition(":")[0].removeprefix(ORIGIN_REF_PREFIX) for line in found}
    return _list_sub_intent_records(repo_dir, matching)


def _item_sub_intent(item: dict[str, Any], index: int) -> dict[str, str]:
    slug = str(item.get("slug") or f"sub-intent-{index}")
    acceptance = str(item.get("goal") or item.get("description") or slug)
    return {"slug": slug, "acceptance": acceptance}


def _match_records_to_items(
    items: list[dict[str, Any]], records: list[_SubIntentRecord]
) -> dict[int, _SubIntentRecord]:
    unused = list(records)
    matched: dict[int, _SubIntentRecord] = {}
    # why: an exact match goes first, so two items that share a slug each keep the branch cut for their own goal
    for exact in (True, False):
        for index, item in enumerate(items, start=1):
            if index in matched:
                continue
            wanted = _item_sub_intent(item, index)
            candidates = [record for record in unused if record.slug == wanted["slug"]]
            if exact:
                wanted_goal = wanted["acceptance"].partition(_AMENDED_PARENT_HEADING)[0]
                candidates = [
                    record
                    for record in candidates
                    if record.acceptance.partition(_AMENDED_PARENT_HEADING)[0] == wanted_goal
                ]
            record = next(iter(candidates), None)
            if record is not None:
                matched[index] = record
                unused.remove(record)
    return matched
