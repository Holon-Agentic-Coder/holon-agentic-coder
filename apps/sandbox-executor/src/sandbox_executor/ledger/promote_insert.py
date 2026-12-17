from __future__ import annotations

import contextlib
import json
import os
import tempfile
from collections.abc import Sequence
from datetime import datetime

from sandbox_executor.ledger.lock import LedgerRewriteError, _read_ledger_bytes
from sandbox_executor.ledger.order import interleave_by_instant, parse_created_at


def line_instant(line: str) -> datetime | None:
    try:
        row = json.loads(line)
    except ValueError:
        return None
    if not isinstance(row, dict):
        return None
    return parse_created_at(row.get("created_at"))


def canonical_lines(data: bytes) -> list[str]:
    return [line for line in data.decode("utf-8").splitlines() if line.strip()]


def merge_promoted_lines(canonical: Sequence[str], promoted: Sequence[str]) -> list[str]:
    timed: list[tuple[datetime, str]] = []
    untimed: list[str] = []
    for line in promoted:
        instant = line_instant(line)
        if instant is None:
            untimed.append(line)
        else:
            timed.append((instant, line))
    canonical_instants = [line_instant(line) for line in canonical]
    return interleave_by_instant(canonical, canonical_instants, timed) + untimed


def inserts_before_the_end(merged: Sequence[str], canonical: Sequence[str]) -> bool:
    if not canonical:
        return False
    pointer = 0
    for line in merged:
        if pointer == len(canonical):
            return False
        if line == canonical[pointer]:
            pointer += 1
        else:
            return True
    return pointer < len(canonical)


def _canonical_lines_kept_in_order(kept: Sequence[str], canonical: Sequence[str]) -> bool:
    pointer = 0
    for line in kept:
        if pointer < len(canonical) and line == canonical[pointer]:
            pointer += 1
    return pointer == len(canonical)


def assert_existing_rows_kept_in_order(merged: Sequence[str], canonical: Sequence[str]) -> None:
    if not _canonical_lines_kept_in_order(merged, canonical):
        raise LedgerRewriteError("Ledger promotion would drop, reorder or duplicate an existing canonical row")


def _write_merged_then_replace(path: str, merged: Sequence[str]) -> None:
    descriptor, temp_path = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as temp_file:
            temp_file.write("".join(line + "\n" for line in merged))
            temp_file.flush()
            os.fsync(temp_file.fileno())
        # why: mkstemp creates 0600 files, so copy the ledger's mode to avoid silently narrowing permissions on replace
        with contextlib.suppress(FileNotFoundError):
            os.chmod(temp_path, os.stat(path).st_mode & 0o7777)
        os.replace(temp_path, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp_path)
        raise


def rewrite_with_insertions(path: str, canonical: Sequence[str], merged: Sequence[str]) -> None:
    assert_existing_rows_kept_in_order(merged, canonical)
    _write_merged_then_replace(path, merged)
    # why: the caller holds LedgerLock on the pre-replace inode, so the re-read is the only post-replace check
    if not _canonical_lines_kept_in_order(canonical_lines(_read_ledger_bytes(path)), canonical):
        raise LedgerRewriteError(f"Ledger {path} lost an existing canonical row during rewrite")
