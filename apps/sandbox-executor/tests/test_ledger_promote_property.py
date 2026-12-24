from __future__ import annotations

import json
import tempfile
from collections import Counter
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st
from sandbox_executor.ledger import promote, read_merged_rows
from sandbox_executor.ledger.merged import parse_jsonl_rows, row_identity

LEDGER = "plans.jsonl"
LEDGER_REL = "holon-knowledge/ledger"
ROOTS = ("I-1-a", "I-2-b", "I-3-c")
HELD_ROOT = "I-9-held"
INSTANTS = (
    None,
    "2026-01-01T00:00:00Z",
    "2026-01-01T00:00:00+00:00",
    "2026-01-02T12:00:00Z",
    "2026-01-02T13:00:00+01:00",
    "2025-12-31T23:59:59Z",
    "not a time",
)

_rows = st.fixed_dictionaries(
    {
        "intent_branch": st.sampled_from([f"{root}/_" for root in ROOTS]),
        "ledger_revision": st.sampled_from([None, 1, 2]),
        "note": st.sampled_from(["", "x", "été"]),
    },
    optional={"plan_id": st.sampled_from(["P-1", "P-2", "P-3"]), "created_at": st.sampled_from(INSTANTS)},
)
_entry = st.tuples(st.sampled_from((*ROOTS, HELD_ROOT)), _rows)
_rerecorded = st.tuples(_entry, st.sampled_from(INSTANTS)).map(
    lambda pair: [pair[0], (pair[0][0], {**pair[0][1], "created_at": pair[1]})]
)
_round = st.lists(st.one_of(_entry.map(lambda entry: [entry]), _rerecorded), max_size=4).map(
    lambda groups: [entry for group in groups for entry in group]
)


def _added_identities(before_rows: list[dict], after_rows: list[dict]) -> Counter[str]:
    before, after = (Counter(row_identity(LEDGER, row) for row in rows) for rows in (before_rows, after_rows))
    return after - before


def _write_round(ledger_dir: Path, entries: list[tuple[str, dict]]) -> None:
    for root, row in entries:
        path = ledger_dir / "pending" / "plans" / f"{root}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        prefix = "{held\n" if root == HELD_ROOT and not path.exists() else ""
        with path.open("a", encoding="utf-8") as f:
            f.write(prefix + json.dumps(row, ensure_ascii=False) + "\n")


def _byte_rows(data: bytes) -> set[bytes]:
    return {row for row in data.split(b"\n") if row.strip()}


def _text_lines(data: bytes) -> list[str]:
    return [line for line in data.decode("utf-8").splitlines() if line.strip()]


def _kept_in_order(kept: list[str], original: list[str]) -> bool:
    index = 0
    for line in kept:
        if index < len(original) and line == original[index]:
            index += 1
    return index == len(original)


def _fragments(repo: Path, ledger_dir: Path) -> dict[str, bytes]:
    return {path.relative_to(repo).as_posix(): path.read_bytes() for path in (ledger_dir / "pending").rglob("*.jsonl")}


def _promote_round(repo: Path, ledger_dir: Path) -> None:
    canonical = ledger_dir / LEDGER
    before_bytes = canonical.read_bytes()
    before_lines = _text_lines(before_bytes)
    merged_before = Counter(row_identity(LEDGER, row) for row in read_merged_rows(str(canonical)))
    fragments_before = _fragments(repo, ledger_dir)
    result = promote(str(repo), force=True, environ={})
    after_bytes = canonical.read_bytes()
    assert _kept_in_order(_text_lines(after_bytes), before_lines)
    before_rows, after_rows = (parse_jsonl_rows(data.decode("utf-8")) for data in (before_bytes, after_bytes))
    assert all(count == 1 for count in _added_identities(before_rows, after_rows).values())
    assert Counter(row_identity(LEDGER, row) for row in read_merged_rows(str(canonical))) == merged_before
    canonical_rows = _byte_rows(after_bytes)
    assert all(_byte_rows(fragments_before[path]) <= canonical_rows for path in result.deleted)
    remaining = _fragments(repo, ledger_dir)
    assert set(remaining) == set(result.held)
    assert not any(_byte_rows(data) <= canonical_rows for data in remaining.values())
    promote(str(repo), force=True, environ={})
    assert canonical.read_bytes() == after_bytes


@settings(max_examples=100, deadline=None)
@given(canonical_rows=st.lists(_rows, max_size=5), rounds=st.lists(_round, min_size=1, max_size=3))
def test_promotion_is_additions_only_and_matches_the_reader(canonical_rows: list[dict], rounds: list) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp)
        ledger_dir = repo / LEDGER_REL
        ledger_dir.mkdir(parents=True)
        original = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in canonical_rows).encode("utf-8")
        (ledger_dir / LEDGER).write_bytes(original)
        fragment_identities: set[str] = set()
        for entries in rounds:
            _write_round(ledger_dir, entries)
            fragment_identities |= {row_identity(LEDGER, row) for root, row in entries if root != HELD_ROOT}
            _promote_round(repo, ledger_dir)
        final = (ledger_dir / LEDGER).read_bytes()
        assert _kept_in_order(_text_lines(final), _text_lines(original))
        added = _added_identities(canonical_rows, parse_jsonl_rows(final.decode("utf-8")))
        assert set(added) <= fragment_identities - {row_identity(LEDGER, row) for row in canonical_rows}
        assert all(count == 1 for count in added.values())
