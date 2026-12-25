from __future__ import annotations

import difflib
import json
import re
import subprocess
from pathlib import Path

import pytest
from sandbox_executor.flow.ledger_interleave import interleave_ledger_rows, resolve_ledger_only_conflicts
from sandbox_executor.flow.ledger_reconcile import ConflictResolutionError

from tests.flow.helpers import _git


def _row(name: str, created_at: str | None = None) -> str:
    row: dict[str, str] = {"id": name}
    if created_at is not None:
        row["created_at"] = created_at
    return json.dumps(row)


BASE = [_row("b1", "2026-11-01T00:00:00Z"), _row("b2", "2026-11-02T00:00:00Z")]


def _ids(lines: list[str]) -> list[str]:
    return [json.loads(line)["id"] for line in lines]


def _is_ordered_subsequence(kept: list[str], merged: list[str]) -> bool:
    remaining = iter(merged)
    return all(line in remaining for line in kept)


def _only_additions(before: list[str], after: list[str]) -> bool:
    return not any(line.startswith("- ") for line in difflib.ndiff(before, after))


def test_ours_is_kept_in_place_and_theirs_rows_are_inserted_on_created_at():
    ours = [*BASE, _row("o1", "2026-11-03T00:00:00Z"), _row("o2", "2026-11-05T00:00:00Z")]
    theirs = [*BASE, _row("t1", "2026-11-04T00:00:00Z"), _row("t2", "2026-11-06T00:00:00+00:00")]

    merged = interleave_ledger_rows(BASE, ours, theirs)

    assert _is_ordered_subsequence(ours, merged)
    assert _ids(merged) == ["b1", "b2", "o1", "t1", "o2", "t2"]


def test_an_incoming_row_older_than_the_base_tail_stays_behind_the_base_and_is_not_appended():
    ours = [*BASE, _row("o1", "2026-11-03T00:00:00Z")]
    theirs = [*BASE, _row("t-old", "2026-11-01T12:00:00Z")]

    merged = interleave_ledger_rows(BASE, ours, theirs)

    assert _ids(merged) == ["b1", "b2", "t-old", "o1"]
    assert _is_ordered_subsequence(theirs, merged)
    assert [line for line in merged if line in ours] == ours
    assert _only_additions(ours, merged)


def test_incoming_rows_out_of_created_at_order_keep_the_order_of_their_side():
    ours = [*BASE, _row("o1", "2026-11-04T00:00:00Z"), _row("o2", "2026-11-06T00:00:00Z")]
    theirs = [*BASE, _row("t-late", "2026-11-05T00:00:00Z"), _row("t-early", "2026-11-03T00:00:00Z")]

    merged = interleave_ledger_rows(BASE, ours, theirs)

    assert _ids(merged) == ["b1", "b2", "o1", "t-late", "t-early", "o2"]
    assert _is_ordered_subsequence(theirs, merged)
    assert _is_ordered_subsequence(ours, merged)


def test_rows_both_sides_added_in_a_different_order_are_refused():
    first, second = _row("x1", "2026-11-03T00:00:00Z"), _row("x2", "2026-11-04T00:00:00Z")

    with pytest.raises(ConflictResolutionError, match="not append-only: the rows of theirs cannot keep their order"):
        interleave_ledger_rows(BASE, [*BASE, first, second], [*BASE, second, first])


def test_sorted_sides_merge_sorted_and_as_additions_only():
    ours = [*BASE, _row("o1", "2026-11-03T00:00:00Z"), _row("o2", "2026-11-05T00:00:00.000000+00:00")]
    t0, t1, t3 = _row("t0", "2026-11-01T06:00:00Z"), _row("t1", "2026-11-04T00:00:00Z"), _row("t3", "2026-11-07")
    theirs = [BASE[0], t0, BASE[1], t1, t3]

    merged = interleave_ledger_rows(BASE, ours, theirs)

    assert _ids(merged) == ["b1", "t0", "b2", "o1", "t1", "o2", "t3"]
    assert _is_ordered_subsequence(ours, merged)
    assert _is_ordered_subsequence(theirs, merged)
    assert _only_additions(ours, merged)


def test_each_side_keeps_its_own_order_and_ours_wins_a_tie():
    # why: ours is appended out of time order because interleaving never reorders a side's own rows
    ours = [*BASE, _row("o-late", "2026-11-09T00:00:00Z"), _row("o-early", "2026-11-03T00:00:00Z")]
    theirs = [*BASE, _row("t-tie", "2026-11-09T00:00:00Z")]

    merged = interleave_ledger_rows(BASE, ours, theirs)

    assert [json.loads(line)["id"] for line in merged[2:]] == ["o-late", "o-early", "t-tie"]


def test_rows_without_created_at_follow_the_timed_rows_in_side_order():
    ours = [*BASE, _row("o-untimed"), _row("o1", "2026-11-03T00:00:00Z")]
    theirs = [*BASE, _row("t1", "2026-11-04T00:00:00Z"), "not json", _row("t2", "2026-11-05T00:00:00Z")]

    merged = interleave_ledger_rows(BASE, ours, theirs)

    # why: ours never moves; theirs' untimed row stays glued after the timed row it followed
    assert merged[2:] == [ours[2], ours[3], theirs[2], theirs[3], theirs[4]]


def test_a_row_both_sides_appended_is_kept_once():
    shared = _row("shared", "2026-11-03T00:00:00Z")
    merged = interleave_ledger_rows(BASE, [*BASE, shared], [*BASE, shared, _row("t1", "2026-11-04T00:00:00Z")])
    assert merged.count(shared) == 1
    assert len(merged) == 4


def test_a_row_appended_by_one_side_is_kept_even_when_it_repeats_a_base_or_own_row():
    again = _row("again", "2026-11-03T00:00:00Z")
    ours = [*BASE, BASE[0], again, again]
    theirs = [*BASE, again]

    merged = interleave_ledger_rows(BASE, ours, theirs)

    assert merged[:2] == BASE
    assert merged[2:] == [BASE[0], again, again]


@pytest.mark.parametrize(
    "rewritten",
    [[BASE[1], BASE[0]], [BASE[0]], [BASE[0], _row("b2", "2026-11-02T00:00:01Z")]],
    ids=["reordered", "truncated", "rewritten"],
)
def test_a_side_that_changed_a_base_row_is_refused(rewritten):
    with pytest.raises(ConflictResolutionError, match="not append-only"):
        interleave_ledger_rows(BASE, [*BASE, _row("o1")], rewritten)


def _conflicting_repo(tmp_path: Path, extra_conflict: bool = False) -> Path:
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, capture_output=True)
    ledger = repo / "holon-knowledge" / "ledger" / "executions.jsonl"
    ledger.parent.mkdir(parents=True)
    ledger.write_text("".join(f"{line}\n" for line in BASE), encoding="utf-8")
    (repo / "src.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "theirs")
    with ledger.open("a", encoding="utf-8") as f:
        f.write(_row("t1", "2026-11-04T00:00:00Z") + "\n")
    if extra_conflict:
        (repo / "src.txt").write_text("theirs\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "theirs")
    _git(repo, "checkout", "-q", "main")
    with ledger.open("a", encoding="utf-8") as f:
        f.write(_row("o1", "2026-11-03T00:00:00Z") + "\n")
    if extra_conflict:
        (repo / "src.txt").write_text("ours\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "ours")
    merge = subprocess.run(["git", "merge", "--no-ff", "--no-edit", "theirs"], cwd=repo, capture_output=True)
    assert merge.returncode != 0
    return repo


def test_a_real_conflicting_executions_ledger_is_resolved_and_staged(tmp_path):
    repo = _conflicting_repo(tmp_path)

    assert resolve_ledger_only_conflicts(str(repo)) is True

    content = (repo / "holon-knowledge" / "ledger" / "executions.jsonl").read_text(encoding="utf-8")
    assert content.splitlines() == [*BASE, _row("o1", "2026-11-03T00:00:00Z"), _row("t1", "2026-11-04T00:00:00Z")]
    assert _git(repo, "diff", "--name-only", "--diff-filter=U") == ""


def test_a_non_ledger_conflict_is_left_for_the_caller_to_abort(tmp_path):
    repo = _conflicting_repo(tmp_path, extra_conflict=True)

    with pytest.raises(ConflictResolutionError, match=r"outside holon-knowledge/ledger/.*src\.txt"):
        resolve_ledger_only_conflicts(str(repo))
    assert "executions.jsonl" in _git(repo, "diff", "--name-only", "--diff-filter=U")


def test_no_conflict_at_all_is_not_reported_as_resolved(tmp_path):
    repo = tmp_path / "clean"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, capture_output=True)
    assert resolve_ledger_only_conflicts(str(repo)) is False


CHRONO_BASE = [_row("b2", "2026-11-02T00:00:00Z"), _row("b1", "2026-11-01T00:00:00Z")]
CHRONO_NORMALISED = [_row("b1", "2026-11-01T00:00:00Z"), _row("b2", "2026-11-02T00:00:00Z")]


def test_ours_moving_the_base_rows_into_chronological_order_is_refused():
    theirs = [*CHRONO_BASE, _row("t1", "2026-11-03T00:00:00Z")]

    with pytest.raises(ConflictResolutionError, match="not append-only: ours"):
        interleave_ledger_rows(CHRONO_BASE, CHRONO_NORMALISED, theirs)


def test_theirs_moving_the_base_rows_into_chronological_order_is_refused():
    ours = [*CHRONO_BASE, _row("o1", "2026-11-01T12:00:00Z")]

    with pytest.raises(ConflictResolutionError, match="not append-only: theirs"):
        interleave_ledger_rows(CHRONO_BASE, ours, CHRONO_NORMALISED)


@pytest.mark.parametrize(
    "normalised_side",
    ["ours", "theirs"],
)
def test_a_rewritten_base_row_is_refused_whichever_side_normalises(normalised_side: str):
    rewritten = [_row("b1", "2026-11-01T00:00:00Z"), _row("b2", "2026-11-02T00:00:01Z")]
    ours, theirs = (CHRONO_NORMALISED, rewritten) if normalised_side == "ours" else (rewritten, CHRONO_NORMALISED)

    with pytest.raises(ConflictResolutionError, match="not append-only"):
        interleave_ledger_rows(CHRONO_BASE, ours, theirs)


def _chronology_conflicting_repo(tmp_path: Path, theirs_rows: list[str]) -> Path:
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, capture_output=True)
    ledger = repo / "holon-knowledge" / "ledger" / "executions.jsonl"
    ledger.parent.mkdir(parents=True)
    ledger.write_text("".join(f"{line}\n" for line in CHRONO_BASE), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "theirs")
    ledger.write_text("".join(f"{line}\n" for line in theirs_rows), encoding="utf-8")
    _git(repo, "commit", "-qam", "theirs")
    _git(repo, "checkout", "-q", "main")
    ledger.write_text("".join(f"{line}\n" for line in CHRONO_NORMALISED), encoding="utf-8")
    _git(repo, "commit", "-qam", "ours")
    merge = subprocess.run(["git", "merge", "--no-ff", "--no-edit", "theirs"], cwd=repo, capture_output=True)
    assert merge.returncode != 0
    return repo


def test_a_normalisation_conflict_is_refused_names_the_side_and_stays_unmerged(tmp_path):
    repo = _chronology_conflicting_repo(tmp_path, [*CHRONO_BASE, _row("t1", "2026-11-03T00:00:00Z")])
    before = (repo / "holon-knowledge" / "ledger" / "executions.jsonl").read_bytes()

    with pytest.raises(ConflictResolutionError, match=r"executions\.jsonl refused: .*not append-only: ours"):
        resolve_ledger_only_conflicts(str(repo))

    assert (repo / "holon-knowledge" / "ledger" / "executions.jsonl").read_bytes() == before
    assert "executions.jsonl" in _git(repo, "diff", "--name-only", "--diff-filter=U")


def test_a_rewritten_theirs_row_leaves_the_normalisation_conflict_unresolved(tmp_path):
    repo = _chronology_conflicting_repo(
        tmp_path, [_row("b1", "2026-11-01T00:00:00Z"), _row("b2", "2026-11-02T00:00:01Z")]
    )
    before = (repo / "holon-knowledge" / "ledger" / "executions.jsonl").read_bytes()

    with pytest.raises(ConflictResolutionError, match=r"executions\.jsonl refused: .*not append-only"):
        resolve_ledger_only_conflicts(str(repo))

    assert (repo / "holon-knowledge" / "ledger" / "executions.jsonl").read_bytes() == before


def _rows_of(prefix: str) -> dict[str, str]:
    return {
        "older": _row(f"{prefix}older", "2026-09-30T00:00:00Z"),
        "b1": _row(f"{prefix}b1", "2026-10-01T00:00:00Z"),
        "b2": _row(f"{prefix}b2", "2026-10-02T00:00:00Z"),
        "mid": _row(f"{prefix}mid", "2026-10-02T12:00:00Z"),
        "b3": _row(f"{prefix}b3", "2026-10-03T00:00:00Z"),
        "b4": _row(f"{prefix}b4", "2026-10-04T00:00:00Z"),
        "o1": _row(f"{prefix}o1", "2026-10-05T00:00:00Z"),
        "t1": _row(f"{prefix}t1", "2026-10-06T00:00:00Z"),
        "o-old": _row(f"{prefix}o-old", "2026-09-29T00:00:00Z"),
        "b2-changed": _row(f"{prefix}b2", "2026-10-02T00:00:01Z"),
    }


R = _rows_of("")
FOUR_BASE = [R["b1"], R["b2"], R["b3"], R["b4"]]


def _lines(*names: str, rows: dict[str, str] = R) -> list[str]:
    return [rows[name] for name in names]


INSERTED_ROW_CASES = {
    "theirs-above": (
        ("b1", "b2", "b3", "b4", "o1"),
        ("older", "b1", "b2", "b3", "b4", "t1"),
        ["older", "b1", "b2", "b3", "b4", "o1", "t1"],
    ),
    "theirs-between": (
        ("b1", "b2", "b3", "b4", "o1"),
        ("b1", "b2", "mid", "b3", "b4", "t1"),
        ["b1", "b2", "mid", "b3", "b4", "o1", "t1"],
    ),
    "theirs-after": (
        ("b1", "b2", "b3", "b4", "o1"),
        ("b1", "b2", "b3", "b4", "mid", "t1"),
        ["b1", "b2", "b3", "b4", "mid", "o1", "t1"],
    ),
    "ours-above": (
        ("older", "b1", "b2", "b3", "b4", "o1"),
        ("b1", "b2", "b3", "b4", "t1"),
        ["older", "b1", "b2", "b3", "b4", "o1", "t1"],
    ),
    "ours-between": (
        ("b1", "b2", "mid", "b3", "b4", "o1"),
        ("b1", "b2", "b3", "b4", "t1"),
        ["b1", "b2", "mid", "b3", "b4", "o1", "t1"],
    ),
    "both-sides": (
        ("o-old", "b1", "b2", "b3", "b4", "o1"),
        ("older", "b1", "b2", "mid", "b3", "b4", "t1"),
        ["o-old", "older", "b1", "b2", "mid", "b3", "b4", "o1", "t1"],
    ),
}


@pytest.mark.parametrize(
    ("ours_names", "theirs_names", "expected_ids"), INSERTED_ROW_CASES.values(), ids=INSERTED_ROW_CASES.keys()
)
def test_rows_inserted_around_kept_base_rows_are_united(ours_names, theirs_names, expected_ids):
    ours, theirs = _lines(*ours_names), _lines(*theirs_names)

    merged = interleave_ledger_rows(FOUR_BASE, ours, theirs)

    assert _ids(merged) == expected_ids
    assert _is_ordered_subsequence(ours, merged)
    assert _is_ordered_subsequence(theirs, merged)
    assert _only_additions(ours, merged)
    assert [line for line in merged if line in FOUR_BASE] == FOUR_BASE
    assert set(merged) == set(ours) | set(theirs)
    assert all(merged.count(line) <= max(ours.count(line), theirs.count(line)) for line in merged)


def test_an_older_row_both_sides_inserted_above_the_base_appears_once():
    ours = _lines("older", "b1", "b2", "b3", "b4", "o1")
    theirs = _lines("older", "b1", "b2", "b3", "b4", "t1")

    merged = interleave_ledger_rows(FOUR_BASE, ours, theirs)

    assert merged.count(R["older"]) == 1
    assert _ids(merged) == ["older", "b1", "b2", "b3", "b4", "o1", "t1"]


BASE_ROW_DAMAGE = {
    "changed": ("older", "b1", "b2-changed", "b3", "b4"),
    "removed": ("older", "b1", "b3", "b4"),
    "reordered": ("older", "b1", "b3", "b2", "b4"),
}


@pytest.mark.parametrize("damaged_side", ["ours", "theirs"])
@pytest.mark.parametrize("damage", BASE_ROW_DAMAGE.values(), ids=BASE_ROW_DAMAGE.keys())
def test_a_changed_removed_or_reordered_base_row_next_to_an_inserted_row_is_refused(damaged_side, damage):
    damaged, intact = _lines(*damage, "o1"), _lines("b1", "b2", "b3", "b4", "t1")
    ours, theirs = (damaged, intact) if damaged_side == "ours" else (intact, damaged)

    with pytest.raises(ConflictResolutionError, match=f"not append-only: {damaged_side}"):
        interleave_ledger_rows(FOUR_BASE, ours, theirs)


PENDING_LEDGERS = {
    "holon-knowledge/ledger/pending/executions/E-1.jsonl": "E-",
    "holon-knowledge/ledger/pending/plans/P-1.jsonl": "P-",
}


def _write_rows(repo: Path, path: str, lines: list[str]) -> None:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")


def _commit_pending_ledgers(repo: Path, names_by_path: dict[str, tuple[str, ...]], message: str) -> None:
    for path, prefix in PENDING_LEDGERS.items():
        _write_rows(repo, path, _lines(*names_by_path[path], rows=_rows_of(prefix)))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


def _pending_ledgers_repo(tmp_path: Path, plan_names: dict[str, tuple[str, ...]]) -> Path:
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, capture_output=True)
    _commit_pending_ledgers(repo, dict.fromkeys(PENDING_LEDGERS, ("b1", "b2", "b3", "b4")), "base")
    _git(repo, "checkout", "-q", "-b", "plan")
    _commit_pending_ledgers(repo, plan_names, "plan")
    _git(repo, "checkout", "-q", "main")
    _commit_pending_ledgers(repo, dict.fromkeys(PENDING_LEDGERS, ("b1", "b2", "b3", "b4", "o1")), "execution")
    merge = subprocess.run(["git", "merge", "--no-ff", "--no-edit", "plan"], cwd=repo, capture_output=True)
    assert merge.returncode != 0
    return repo


REAL_SHAPE_PLAN_NAMES = ("older", "b1", "b2", "b3", "b4", "t1")


def test_pending_ledgers_with_a_synced_older_row_above_the_base_are_united_through_git(tmp_path):
    repo = _pending_ledgers_repo(tmp_path, dict.fromkeys(PENDING_LEDGERS, REAL_SHAPE_PLAN_NAMES))

    assert resolve_ledger_only_conflicts(str(repo)) is True

    for path, prefix in PENDING_LEDGERS.items():
        rows = _rows_of(prefix)
        content = (repo / path).read_text(encoding="utf-8").splitlines()
        assert content == _lines("older", "b1", "b2", "b3", "b4", "o1", "t1", rows=rows)
        assert len(set(content)) == len(content)
    assert _git(repo, "diff", "--name-only", "--diff-filter=U") == ""


@pytest.mark.parametrize("damage", BASE_ROW_DAMAGE.values(), ids=BASE_ROW_DAMAGE.keys())
def test_a_damaged_base_row_in_one_pending_ledger_refuses_and_names_the_file(tmp_path, damage):
    refused, intact = PENDING_LEDGERS
    repo = _pending_ledgers_repo(tmp_path, {refused: (*damage, "t1"), intact: REAL_SHAPE_PLAN_NAMES})

    with pytest.raises(ConflictResolutionError, match=f"{re.escape(refused)} refused: .*not append-only"):
        resolve_ledger_only_conflicts(str(repo))

    assert refused in _git(repo, "diff", "--name-only", "--diff-filter=U")


@pytest.mark.parametrize(
    "copied",
    [[BASE[0], BASE[0], BASE[1]], [BASE[1], BASE[0], BASE[1]]],
    ids=["inner-copy", "copied-elsewhere-and-left-in-place"],
)
def test_a_copy_of_a_base_row_among_the_base_rows_is_refused(copied):
    with pytest.raises(ConflictResolutionError, match="not append-only: theirs"):
        interleave_ledger_rows(BASE, [*BASE, _row("o1", "2026-11-03T00:00:00Z")], copied)


def test_a_copy_of_a_base_row_appended_after_the_last_base_row_behaves_as_before():
    ours = [*BASE, _row("o1", "2026-11-03T00:00:00Z")]

    merged = interleave_ledger_rows(BASE, ours, [*BASE, BASE[0]])

    assert merged == ours


def _byte_conflict_repo(
    tmp_path: Path, path: str, ours_tail: bytes, theirs_tail: bytes, theirs_whole: bytes | None = None
) -> Path:
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, capture_output=True)
    target = repo / path
    target.parent.mkdir(parents=True)
    base = "".join(f"{line}\n" for line in BASE).encode()
    target.write_bytes(base)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "theirs")
    target.write_bytes(base + theirs_tail if theirs_whole is None else theirs_whole)
    _git(repo, "commit", "-qam", "theirs")
    _git(repo, "checkout", "-q", "main")
    target.write_bytes(base + ours_tail)
    _git(repo, "commit", "-qam", "ours")
    merge = subprocess.run(["git", "merge", "--no-ff", "--no-edit", "theirs"], cwd=repo, capture_output=True)
    assert merge.returncode != 0
    return repo


CANONICAL_EXECUTIONS = "holon-knowledge/ledger/executions.jsonl"
PENDING_EXECUTIONS = "holon-knowledge/ledger/pending/executions/I-1.jsonl"
OURS_ROW = (_row("o1", "2026-11-03T00:00:00Z") + "\n").encode()


def test_an_added_row_ending_in_a_carriage_return_is_refused_and_left_unchanged(tmp_path):
    theirs_tail = (_row("t1", "2026-11-04T00:00:00Z") + "\r\n").encode()
    repo = _byte_conflict_repo(tmp_path, CANONICAL_EXECUTIONS, OURS_ROW, theirs_tail)
    before = (repo / CANONICAL_EXECUTIONS).read_bytes()

    with pytest.raises(ConflictResolutionError, match=r"refused: line 3 of theirs ends in a carriage return"):
        resolve_ledger_only_conflicts(str(repo))

    assert (repo / CANONICAL_EXECUTIONS).read_bytes() == before


def test_a_merge_base_row_ending_in_a_carriage_return_is_kept_and_blames_no_side():
    base = [BASE[0] + "\r", BASE[1]]
    ours, theirs = [*base, _row("o1", "2026-11-03T00:00:00Z")], [*base, _row("t1", "2026-11-04T00:00:00Z")]

    assert interleave_ledger_rows(base, ours, theirs) == [*ours, theirs[-1]]


def test_a_raw_u2028_keeps_its_bytes_and_the_row_count(tmp_path):
    separated = {"id": "t1", "created_at": "2026-11-04T00:00:00Z", "note": "a" + chr(0x2028) + "b"}
    theirs_tail = json.dumps(separated, ensure_ascii=False).encode() + b"\n"
    repo = _byte_conflict_repo(tmp_path, CANONICAL_EXECUTIONS, OURS_ROW, theirs_tail)

    assert resolve_ledger_only_conflicts(str(repo)) is True

    merged = (repo / CANONICAL_EXECUTIONS).read_bytes()
    assert merged == "".join(f"{line}\n" for line in BASE).encode() + OURS_ROW + theirs_tail
    assert merged.count(b"\n") == len(BASE) + 2


def test_a_side_that_turned_its_rows_into_crlf_is_refused_and_left_unchanged(tmp_path):
    crlf = "".join(f"{line}\r\n" for line in [*BASE, _row("t1", "2026-11-04T00:00:00Z")]).encode()
    repo = _byte_conflict_repo(tmp_path, CANONICAL_EXECUTIONS, OURS_ROW, b"", theirs_whole=crlf)
    before = (repo / CANONICAL_EXECUTIONS).read_bytes()

    with pytest.raises(ConflictResolutionError, match="not append-only: theirs"):
        resolve_ledger_only_conflicts(str(repo))

    assert (repo / CANONICAL_EXECUTIONS).read_bytes() == before


def test_a_blank_line_is_refused_and_never_moved(tmp_path):
    theirs_tail = (_row("t1", "2026-11-04T00:00:00Z") + "\n\n").encode()
    repo = _byte_conflict_repo(tmp_path, CANONICAL_EXECUTIONS, OURS_ROW, theirs_tail)
    before = (repo / CANONICAL_EXECUTIONS).read_bytes()

    with pytest.raises(ConflictResolutionError, match=r"executions\.jsonl refused: line 4 of theirs is blank"):
        resolve_ledger_only_conflicts(str(repo))

    assert (repo / CANONICAL_EXECUTIONS).read_bytes() == before


def test_a_broken_json_line_in_a_pending_fragment_stops_the_merge_and_names_the_file(tmp_path):
    repo = _byte_conflict_repo(tmp_path, PENDING_EXECUTIONS, OURS_ROW, b'{"id": "t1", "created_at": \n')

    with pytest.raises(ConflictResolutionError, match=rf"{re.escape(PENDING_EXECUTIONS)} refused: line 3 of theirs"):
        resolve_ledger_only_conflicts(str(repo))

    assert PENDING_EXECUTIONS in _git(repo, "diff", "--name-only", "--diff-filter=U")


def test_an_untimed_row_stays_behind_its_timed_predecessor_of_its_own_side():
    ours = [*BASE, _row("o1", "2026-11-05T00:00:00Z")]
    theirs = [*BASE, _row("t1", "2026-11-03T00:00:00Z"), _row("t-untimed")]

    merged = interleave_ledger_rows(BASE, ours, theirs)

    assert _ids(merged) == ["b1", "b2", "t1", "t-untimed", "o1"]


def test_a_leading_untimed_row_that_a_later_timed_row_would_overtake_is_refused():
    untimed_base = [_row("u-base")]
    theirs = [*untimed_base, _row("t-untimed"), _row("t1", "2026-11-03T00:00:00Z")]

    with pytest.raises(
        ConflictResolutionError, match=r"row without created_at has no predecessor on theirs: .*t-untimed"
    ):
        interleave_ledger_rows(untimed_base, [*untimed_base, _row("o1", "2026-11-05T00:00:00Z")], theirs)


def test_untimed_rows_over_an_untimed_base_keep_their_side_order():
    ours = [_row("o-untimed")]
    theirs = [_row("t-untimed-1"), _row("t-untimed-2")]

    assert _ids(interleave_ledger_rows([], ours, theirs)) == ["o-untimed", "t-untimed-1", "t-untimed-2"]


def test_an_untimed_row_after_timed_base_rows_that_a_later_timed_row_would_overtake_is_refused():
    theirs = [*BASE, _row("t-untimed"), _row("t1", "2026-11-03T00:00:00Z")]

    with pytest.raises(
        ConflictResolutionError, match=r"row without created_at has no predecessor on theirs: .*t-untimed"
    ):
        interleave_ledger_rows(BASE, [*BASE, _row("o1", "2026-11-05T00:00:00Z")], theirs)
