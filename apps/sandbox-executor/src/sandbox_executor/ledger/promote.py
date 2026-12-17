from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import TextIO

from sandbox_executor.ledger.fragments import iter_fragment_files, ledger_name_of
from sandbox_executor.ledger.lock import LedgerLock, _read_ledger_bytes, assert_ledger_prefix
from sandbox_executor.ledger.merged import parse_jsonl_rows, row_identity
from sandbox_executor.ledger.order import parse_created_at
from sandbox_executor.ledger.promote_insert import (
    assert_existing_rows_kept_in_order,
    canonical_lines,
    inserts_before_the_end,
    merge_promoted_lines,
    rewrite_with_insertions,
)
from sandbox_executor.ledger.promote_threshold import (
    canonical_ledger_paths,
    pending_root_intents,
    promote_every_from_env,
)

_Row = dict[str, object]
_PLACE_ATTEMPTS = 3


class PromotionRaceError(RuntimeError):
    pass


@dataclass(frozen=True)
class FragmentSnapshot:
    path: str
    data: bytes


@dataclass(frozen=True)
class LedgerPromotion:
    ledger_name: str
    canonical_path: str
    lines: tuple[str, ...]
    promoted: tuple[FragmentSnapshot, ...]
    held: tuple[str, ...]


@dataclass(frozen=True)
class PromotionPlan:
    ledgers: tuple[LedgerPromotion, ...]


@dataclass(frozen=True)
class PromotionResult:
    root_intents: int
    every: int
    forced: bool
    threshold_met: bool
    appended: dict[str, int] = field(default_factory=dict)
    deleted: tuple[str, ...] = ()
    held: tuple[str, ...] = ()


def _parse_fragment(data: bytes) -> list[tuple[str, _Row]] | None:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    parsed: list[tuple[str, _Row]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            return None
        if not isinstance(row, dict):
            return None
        parsed.append((line, row))
    return parsed


def _ordered_lines(kept: list[tuple[datetime | None, str]]) -> tuple[str, ...]:
    timed = sorted((instant, index, line) for index, (instant, line) in enumerate(kept) if instant is not None)
    untimed = [line for instant, line in kept if instant is None]
    return tuple(line for _instant, _index, line in timed) + tuple(untimed)


def _byte_rows(data: bytes) -> set[bytes]:
    return {row for row in data.split(b"\n") if row.strip()}


def _fresh_rows(ledger_name: str, parsed: list[tuple[str, _Row]], seen: set[str]) -> list[tuple[str, _Row]]:
    claimed: set[str] = set()
    fresh: list[tuple[str, _Row]] = []
    for line, row in parsed:
        identity = row_identity(ledger_name, row)
        if identity not in seen and identity not in claimed:
            claimed.add(identity)
            fresh.append((line, row))
    return fresh


def _every_row_present(data: bytes, present: set[bytes]) -> bool:
    return _byte_rows(data) <= present


def _promotable_rows(
    ledger_name: str, data: bytes, seen: set[str], present: set[bytes]
) -> list[tuple[str, _Row]] | None:
    parsed = _parse_fragment(data)
    if parsed is None:
        return None
    fresh = _fresh_rows(ledger_name, parsed, seen)
    fresh_bytes = {line.encode("utf-8") for line, _row in fresh}
    # why: an identity-only dedupe drops rows with other bytes; deleting their fragment would lose them for good
    if not _every_row_present(data, present | fresh_bytes):
        return None
    return fresh


def plan_ledger(canonical_path: str) -> LedgerPromotion:
    ledger_name = ledger_name_of(canonical_path) or ""
    canonical_data = _read_ledger_bytes(canonical_path)
    seen = {
        row_identity(ledger_name, row) for row in parse_jsonl_rows(canonical_data.decode("utf-8", errors="replace"))
    }
    present = _byte_rows(canonical_data)
    kept: list[tuple[datetime | None, str]] = []
    promoted: list[FragmentSnapshot] = []
    held: list[str] = []
    for path in iter_fragment_files(canonical_path):
        data = _read_ledger_bytes(path)
        fresh = _promotable_rows(ledger_name, data, seen, present)
        if fresh is None:
            held.append(path)
            continue
        promoted.append(FragmentSnapshot(path, data))
        seen.update(row_identity(ledger_name, row) for _line, row in fresh)
        present.update(line.encode("utf-8") for line, _row in fresh)
        kept.extend((parse_created_at(row.get("created_at")), line) for line, row in fresh)
    return LedgerPromotion(ledger_name, canonical_path, _ordered_lines(kept), tuple(promoted), tuple(held))


def _check_snapshots(ledger: LedgerPromotion) -> None:
    for snapshot in ledger.promoted:
        if _read_ledger_bytes(snapshot.path) != snapshot.data:
            raise PromotionRaceError(
                f"Pending {ledger.ledger_name} fragment {snapshot.path} changed during promotion; nothing appended"
            )


def _descriptor_matches_path(handle: TextIO, canonical_path: str) -> bool:
    try:
        return os.fstat(handle.fileno()).st_ino == os.stat(canonical_path).st_ino
    except OSError:
        return False


def _place_promoted_lines(canonical_path: str, lines: tuple[str, ...]) -> None:
    for _attempt in range(_PLACE_ATTEMPTS):
        with LedgerLock(canonical_path) as f:
            # why: a concurrent replace can detach the flocked inode, so appends to a stale descriptor would be lost
            if not _descriptor_matches_path(f, canonical_path):
                continue
            before = _read_ledger_bytes(canonical_path)
            canonical = canonical_lines(before)
            merged = merge_promoted_lines(canonical, lines)
            if not inserts_before_the_end(merged, canonical):
                if before and not before.endswith(b"\n"):
                    f.write("\n")
                f.write("".join(line + "\n" for line in lines))
                f.flush()
                assert_ledger_prefix(canonical_path, before)
            else:
                assert_existing_rows_kept_in_order(merged, canonical)
                rewrite_with_insertions(canonical_path, canonical, merged)
            return
    raise PromotionRaceError(f"Ledger {canonical_path} was replaced repeatedly while promotion held its lock")


def _remove_fragment(path: str) -> None:
    os.remove(path)
    stem_dir = os.path.dirname(path)
    for directory in (stem_dir, os.path.dirname(stem_dir)):
        with contextlib.suppress(OSError):
            os.rmdir(directory)


def apply_promotion(plan: PromotionPlan) -> tuple[dict[str, int], tuple[str, ...]]:
    appended: dict[str, int] = {}
    deleted: list[str] = []
    for ledger in plan.ledgers:
        _check_snapshots(ledger)
    for ledger in plan.ledgers:
        if not ledger.promoted:
            continue
        if ledger.lines:
            _place_promoted_lines(ledger.canonical_path, ledger.lines)
        appended[ledger.ledger_name] = len(ledger.lines)
        for snapshot in ledger.promoted:
            _remove_fragment(snapshot.path)
            deleted.append(snapshot.path)
    return appended, tuple(deleted)


def promote(
    repo_root: str,
    *,
    force: bool = False,
    every: int | None = None,
    environ: Mapping[str, str] = os.environ,
) -> PromotionResult:
    threshold = every if every is not None else promote_every_from_env(environ)
    root_intents = len(pending_root_intents(repo_root))
    threshold_met = root_intents >= threshold
    if not (force or threshold_met):
        return PromotionResult(root_intents, threshold, force, threshold_met)
    plan = PromotionPlan(tuple(plan_ledger(path) for path in canonical_ledger_paths(repo_root)))
    appended, deleted = apply_promotion(plan)
    held = tuple(
        os.path.relpath(path, repo_root).replace(os.sep, "/") for ledger in plan.ledgers for path in ledger.held
    )
    rel_deleted = tuple(os.path.relpath(path, repo_root).replace(os.sep, "/") for path in deleted)
    return PromotionResult(root_intents, threshold, force, threshold_met, appended, rel_deleted, held)
