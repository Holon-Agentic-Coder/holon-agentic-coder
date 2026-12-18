from __future__ import annotations

import os
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.ledger.fragments import LEDGER_DIR_REL, ledger_name_of
from sandbox_executor.ledger.merged import Row, _fragment_texts, _read_text, merge_rows, parse_jsonl_rows, row_identity
from sandbox_executor.ledger.query import _TABLE_HEADERS, LedgerQuery, _query_result_row, format_query_results_table

SOURCE_CANONICAL = "canonical"
SOURCE_PENDING = "pending"
SOURCE_IN_FLIGHT = "in-flight"
# why: stored intent and execution rows already carry a `branch` field, so the branch label needs a key of its own
SOURCE_KEY = "source"
SOURCE_BRANCH_KEY = "source_branch"

_SOURCED_TABLE_HEADERS: tuple[str, ...] = (*_TABLE_HEADERS, "Source", "Branch")
_UNKNOWN_BRANCH_CELL = "-"

_SourceLabel = tuple[str, str]


@dataclass(frozen=True)
class SourcedRow:
    row: Row
    source: str
    branch: str


def worktree_ledger_name(ledger_path: str, worktree: str) -> str | None:
    ledger_name = ledger_name_of(ledger_path)
    if ledger_name is None:
        return None
    queried_dir = os.path.realpath(os.path.dirname(ledger_path))
    worktree_ledger_dir = os.path.realpath(os.path.join(worktree, LEDGER_DIR_REL))
    return ledger_name if queried_dir == worktree_ledger_dir else None


def _first_label_by_identity(
    ledger_name: str, labelled_row_lists: Iterable[tuple[_SourceLabel, list[Row]]]
) -> dict[str, _SourceLabel]:
    label_of: dict[str, _SourceLabel] = {}
    for label, rows in labelled_row_lists:
        for row in rows:
            label_of.setdefault(row_identity(ledger_name, row), label)
    return label_of


def read_sourced_rows(ledger_path: str, current_branch: str, in_flight: Mapping[str, list[Row]]) -> list[SourcedRow]:
    ledger_name = ledger_name_of(ledger_path) or ""
    canonical_rows = parse_jsonl_rows(_read_text(ledger_path) or "")
    pending_row_lists = [parse_jsonl_rows(text) for text in _fragment_texts(ledger_path)]
    label_of = _first_label_by_identity(
        ledger_name,
        [
            ((SOURCE_CANONICAL, current_branch), canonical_rows),
            *(((SOURCE_PENDING, current_branch), rows) for rows in pending_row_lists),
            *(((SOURCE_IN_FLIGHT, head_branch), rows) for head_branch, rows in in_flight.items()),
        ],
    )
    merged = merge_rows(ledger_name, canonical_rows, [*pending_row_lists, *in_flight.values()])
    return [SourcedRow(row, *label_of[row_identity(ledger_name, row)]) for row in merged]


def query_sourced_rows(
    ledger_path: str, current_branch: str, in_flight: Mapping[str, list[Row]], **filters: Any
) -> list[SourcedRow]:
    spec = LedgerQuery(**filters)
    active = spec.predicates()
    results: list[SourcedRow] = []
    for sourced in read_sourced_rows(ledger_path, current_branch, in_flight):
        if not all(predicate(sourced.row, wanted) for predicate, wanted in active):
            continue
        results.append(sourced)
        if spec.limit is not None and len(results) >= spec.limit:
            break
    return results


def sourced_rows_json(rows: Sequence[SourcedRow]) -> list[Row]:
    return [{**sourced.row, SOURCE_KEY: sourced.source, SOURCE_BRANCH_KEY: sourced.branch} for sourced in rows]


def _table_line(cells: Sequence[str], col_widths: Sequence[int]) -> str:
    padded = [cell.ljust(width) for cell, width in zip(cells, col_widths, strict=True)]
    return "| " + " | ".join(padded) + " |"


def format_sourced_rows_table(rows: Sequence[SourcedRow]) -> str:
    if not rows:
        return format_query_results_table([])
    cell_rows = [
        [*_query_result_row(sourced.row), sourced.source, sourced.branch or _UNKNOWN_BRANCH_CELL] for sourced in rows
    ]
    col_widths = [
        max(len(cells[column]) for cells in (_SOURCED_TABLE_HEADERS, *cell_rows))
        for column in range(len(_SOURCED_TABLE_HEADERS))
    ]
    separator = "|-" + "-|-".join("-" * width for width in col_widths) + "-|"
    lines = [_table_line(_SOURCED_TABLE_HEADERS, col_widths), separator]
    lines.extend(_table_line(cells, col_widths) for cells in cell_rows)
    return "\n".join(lines)
