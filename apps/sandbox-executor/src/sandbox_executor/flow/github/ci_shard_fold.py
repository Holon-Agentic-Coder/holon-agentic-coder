from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.flow.github.ci_failure_detail import (
    _ROLLUP_SHARD_PREFIXES,
    _UNFAILED_CONCLUSIONS,
    _is_shard_of,
    parse_run_id,
)

_Check = dict[str, Any]
_PairKey = tuple[str, str, int]

_RED_SHARD_LINKS = "red_shard_links"
_STILL_RUNNING = ""
_COMPLETED = "completed"
_QUEUED = "queued"
_FAILURE = "failure"
_CANCELLED_CONCLUSIONS = frozenset({"cancelled", "stale"})
_PENDING_STATES = frozenset({_QUEUED, "in_progress", "waiting", "requested", "pending", "expected"})
_BUCKET_CONCLUSIONS = {"pass": "success", "skipping": "skipped", "fail": _FAILURE, "cancel": "cancelled"}


def _conclusion_of(check: Mapping[str, Any]) -> str:
    if "status" in check:
        return str(check.get("conclusion") or _FAILURE) if check["status"] == _COMPLETED else _STILL_RUNNING
    state = str(check.get("state") or "").lower()
    if state in ("", _COMPLETED):
        return _BUCKET_CONCLUSIONS.get(str(check.get("bucket") or "").lower(), _STILL_RUNNING)
    return _STILL_RUNNING if state in _PENDING_STATES else state


def _is_red(check: Mapping[str, Any]) -> bool:
    return _conclusion_of(check) not in {_STILL_RUNNING, *_UNFAILED_CONCLUSIONS}


def _pair_key(check: Mapping[str, Any]) -> _PairKey | None:
    name = str(check.get("name") or "")
    for rollup_name in _ROLLUP_SHARD_PREFIXES:
        if name == rollup_name or _is_shard_of(rollup_name, name):
            run_id = check.get("run_id") or parse_run_id(check.get("link"))
            return rollup_name, str(run_id or ""), int(check.get("check_suite_id") or 0)
    return None


def _severity(check: Mapping[str, Any]) -> int:
    conclusion = _conclusion_of(check)
    if conclusion == _FAILURE:
        return 0
    return 2 if conclusion in _CANCELLED_CONCLUSIONS else 1


def _is_queued(check: Mapping[str, Any]) -> bool:
    return _QUEUED in (check.get("status"), str(check.get("state") or "").lower())


def _under_rollup_name(shard: _Check, rollup_name: str) -> _Check:
    named = {**shard, "name": rollup_name}
    if "bucket" in shard and _is_red(shard):
        # why: gh puts a job that never started and a stale job in its pending bucket, although both have ended
        named["bucket"] = "cancel" if _conclusion_of(shard) in _CANCELLED_CONCLUSIONS else "fail"
    return named


def _one_red_check(red_shards: Sequence[_Check], rollup_name: str) -> _Check:
    by_severity = sorted(red_shards, key=lambda shard: (_severity(shard), shard["name"]))
    one_check = _under_rollup_name(by_severity[0], rollup_name)
    links = [shard["link"] for shard in by_severity if shard.get("link")]
    return {**one_check, _RED_SHARD_LINKS: links} if len(links) > 1 else one_check


def _fold_pair(rollup_name: str, pair: Mapping[int, _Check]) -> tuple[_Check, set[int]] | None:
    rollup = {at for at, check in pair.items() if check["name"] == rollup_name}
    red = {at for at, check in pair.items() if at not in rollup and _is_red(check)}
    running = {at for at, check in pair.items() if at not in rollup and _conclusion_of(check) == _STILL_RUNNING}
    # why: a roll-up reports only after every shard has ended, so a running shard next to a reported one is a rerun
    is_rerun = any(_conclusion_of(pair[at]) != _STILL_RUNNING for at in rollup)
    if running and (is_rerun or not red):
        shown = min(running, key=lambda at: (_is_queued(pair[at]), pair[at]["name"]))
        return _under_rollup_name(pair[shown], rollup_name), running | red | rollup
    if red:
        return _one_red_check([pair[at] for at in red], rollup_name), red | rollup
    return None


def _fold_shard_checks(checks: Sequence[_Check]) -> list[_Check]:
    pairs: dict[_PairKey, dict[int, _Check]] = {}
    for at, check in enumerate(checks):
        if (key := _pair_key(check)) is not None:
            pairs.setdefault(key, {})[at] = check
    shown_at = dict(enumerate(checks))
    for (rollup_name, _run_id, _suite_id), pair in pairs.items():
        if (folded := _fold_pair(rollup_name, pair)) is not None:
            one_check, replaced = folded
            for at in replaced:
                del shown_at[at]
            shown_at[min(replaced)] = one_check
    return [shown_at[at] for at in sorted(shown_at)]
