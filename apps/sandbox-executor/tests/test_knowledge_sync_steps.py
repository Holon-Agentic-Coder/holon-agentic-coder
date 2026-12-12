"""Unit tests for the named steps of the incremental ledger sync in ``knowledge/ledger_sync.py``."""

from __future__ import annotations

import ast
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.knowledge import ledger_sync
from sandbox_executor.knowledge.index import ActionIndexDatabase
from sandbox_executor.knowledge.ledger_sync import (
    IndexedRow,
    SyncWatermark,
    accumulate_signatures,
    index_row,
    ledger_unchanged,
    read_new_rows,
    read_watermark,
    resume_offset,
    sync_ledger_incremental,
)
from sandbox_executor.ledger.order import parse_created_at


def test_index_row_fallback_created_at_is_a_zulu_utc_stamp() -> None:
    row = index_row(0, "{}", {})
    assert row.created_at.endswith("Z")
    instant = parse_created_at(row.created_at)
    assert instant is not None and instant.tzinfo is UTC


def _write_ledger(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _stat(size: int, mtime: float) -> os.stat_result:
    return os.stat_result((0, 0, 0, 0, 0, 0, size, 0, mtime, 0))


def test_read_new_rows_resumes_from_offset_and_skips_blank_and_corrupt_lines(tmp_path: Path) -> None:
    ledger = tmp_path / "executions.jsonl"
    first = json.dumps({"action_id": "a1"}) + "\n"
    ledger.write_text(first + "\n{corrupt\n" + json.dumps({"action_id": "a2"}) + "\n", encoding="utf-8")

    rows, end = read_new_rows(str(ledger), len(first))

    assert [data["action_id"] for _, _, data in rows] == ["a2"]
    assert rows[0][0] == len(first) + len("\n{corrupt\n")
    assert end == ledger.stat().st_size
    assert read_new_rows(str(ledger), end) == ([], end)


def test_ledger_unchanged_and_shrunk_ledger_resets_to_start() -> None:
    watermark = SyncWatermark(mtime=100.0, byte_offset=50)

    assert ledger_unchanged(_stat(50, 100.0), watermark)
    assert not ledger_unchanged(_stat(50, 101.0), watermark)
    assert not ledger_unchanged(_stat(60, 99.0), watermark)
    assert resume_offset(_stat(60, 101.0), watermark) == 50
    assert resume_offset(_stat(20, 101.0), watermark) == 0


def test_index_row_deduplicates_labels_and_derives_fields() -> None:
    data = {"action_id": "a1", "labels": "UI, ui ,db", "outcome": "FAILED", "created_at": "2026-01-01T00:00:00"}

    row = index_row(7, json.dumps(data), data)

    assert row.record[0] == "a1"
    assert row.record[6:8] == ("failed", "failed")
    assert row.record[-2:] == (json.dumps(data), 7)
    assert sorted(row.labels) == [("a1", "db"), ("a1", "ui")]
    assert row.fts[0] == "a1"
    assert row.delta_kind == "failure"
    assert row.action_origin == "initial_implementation"


def test_index_row_without_ids_gets_a_generated_record_id() -> None:
    row = index_row(0, "{}", {})

    assert row.record[0].startswith("rec-")
    assert row.delta_kind is None


def _indexed(signature: str, created_at: str, delta_kind: str | None) -> IndexedRow:
    return IndexedRow(
        record=(),
        fts=("", "", "", "", ""),
        labels=[],
        signature_hash=signature,
        context_fingerprint=f"fp-{signature}",
        action_origin="pr_review",
        created_at=created_at,
        delta_kind=delta_kind,
    )


def test_accumulate_signatures_sums_deltas_and_keeps_first_seen_timestamp() -> None:
    signatures = accumulate_signatures(
        [_indexed("s1", "t1", "success"), _indexed("s2", "t2", None), _indexed("s1", "t3", "failure")]
    )

    assert list(signatures) == ["s1", "s2"]
    assert signatures["s1"] == {
        "context_fingerprint": "fp-s1",
        "action_origin": "pr_review",
        "success_delta": 1,
        "failure_delta": 1,
        "last_seen_ts": "t1",
    }
    assert (signatures["s2"]["success_delta"], signatures["s2"]["failure_delta"]) == (0, 0)


def test_consecutive_syncs_ingest_new_rows_then_nothing(tmp_path: Path) -> None:
    db_path = str(tmp_path / "index.db")
    ledger = tmp_path / "executions.jsonl"
    ActionIndexDatabase(db_path=db_path)
    _write_ledger(ledger, [{"action_id": "a1", "outcome": "success"}, {"action_id": "a2", "outcome": "failure"}])

    assert sync_ledger_incremental(db_path, str(ledger)) == 2
    assert sync_ledger_incremental(db_path, str(ledger)) == 0


def test_failed_batch_write_rolls_back_and_keeps_the_watermark(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = str(tmp_path / "index.db")
    ledger = tmp_path / "executions.jsonl"
    ActionIndexDatabase(db_path=db_path)
    _write_ledger(ledger, [{"action_id": "a1", "outcome": "success"}])

    def write_then_fail(conn, batch) -> None:
        conn.execute("INSERT INTO record_labels (record_id, label) VALUES ('a1', 'partial')")
        raise RuntimeError("disk full")

    with monkeypatch.context() as mp, pytest.raises(RuntimeError):
        mp.setattr(ledger_sync, "write_row_batch", write_then_fail)
        sync_ledger_incremental(db_path, str(ledger))

    conn = ledger_sync.connect_wal(db_path)
    try:
        assert read_watermark(conn, str(ledger)) == SyncWatermark(0.0, 0)
        assert conn.execute("SELECT COUNT(*) FROM record_labels").fetchone()[0] == 0
    finally:
        conn.close()
    assert sync_ledger_incremental(db_path, str(ledger)) == 1


@pytest.mark.parametrize(
    ("data", "expected_record_id"),
    [
        (
            {
                "record_id": "rec-1",
                "action_id": "act-1",
                "execution_id": "exec-1",
                "branch": "br-1",
                "plan_id": "plan-1",
            },
            "rec-1",
        ),
        (
            {"record_id": "", "action_id": "act-1", "execution_id": "exec-1", "branch": "br-1", "plan_id": "plan-1"},
            "act-1",
        ),
        (
            {"record_id": None, "action_id": "", "execution_id": "exec-1", "branch": "br-1", "plan_id": "plan-1"},
            "exec-1",
        ),
        ({"execution_id": "", "branch": "br-1", "plan_id": "plan-1"}, "br-1"),
        ({"branch": None, "plan_id": "plan-1"}, "plan-1"),
        ({"record_id": 42}, "42"),
    ],
)
def test_index_row_record_id_fallback_precedence(data: dict[str, Any], expected_record_id: str) -> None:
    row = index_row(0, json.dumps(data), {**data, "created_at": "2026-01-01T00:00:00+00:00"})

    assert row.record[0] == expected_record_id
    assert row.fts[0] == expected_record_id


@pytest.mark.parametrize(
    ("data", "expected_action", "expected_category", "expected_target"),
    [
        (
            {
                "action": "act",
                "summary": "sum",
                "slug": "slg",
                "category": "cat",
                "event_type": "evt",
                "target": "tgt",
                "plan_branch": "pbr",
                "branch": "br",
            },
            "act",
            "cat",
            "tgt",
        ),
        (
            {
                "action": "",
                "summary": "sum",
                "slug": "slg",
                "category": None,
                "event_type": "evt",
                "target": "",
                "plan_branch": "pbr",
                "branch": "br",
            },
            "sum",
            "evt",
            "pbr",
        ),
        (
            {"action": None, "summary": "", "slug": "slg", "event_type": "", "plan_branch": None, "branch": "br"},
            "slg",
            "general",
            "br",
        ),
        ({}, "", "general", ""),
    ],
)
def test_index_row_action_category_target_fallback_precedence(
    data: dict[str, Any],
    expected_action: str,
    expected_category: str,
    expected_target: str,
) -> None:
    row = index_row(0, json.dumps(data), {**data, "created_at": "2026-01-01T00:00:00+00:00"})

    assert row.record[3] == expected_action
    assert row.record[4] == expected_category
    assert row.record[5] == expected_target


@pytest.mark.parametrize(
    ("data", "expected_outcome", "expected_verdict", "expected_delta_kind"),
    [
        ({"outcome": "SUCCESS", "status": "failed"}, "success", "success", "success"),
        ({"outcome": "", "status": "FAILED"}, "failed", "failed", "failure"),
        ({"outcome": None, "status": "PASSED", "verdict": "FAILURE"}, "passed", "failure", "failure"),
        ({"outcome": "FAILURE", "verdict": "SUCCESS"}, "failure", "success", "success"),
        ({"status": None, "verdict": ""}, "unknown", "unknown", None),
    ],
)
def test_index_row_outcome_verdict_and_delta_kind_precedence(
    data: dict[str, Any],
    expected_outcome: str,
    expected_verdict: str,
    expected_delta_kind: str | None,
) -> None:
    row = index_row(0, json.dumps(data), {**data, "created_at": "2026-01-01T00:00:00+00:00"})

    assert row.record[6] == expected_outcome
    assert row.record[7] == expected_verdict
    assert row.delta_kind == expected_delta_kind


def test_index_row_preserves_explicit_origin_and_timestamp_and_defaults_when_falsy() -> None:
    explicit = index_row(
        12,
        "{}",
        {"action_origin": "pr_review", "created_at": "2026-06-01T12:00:00+00:00", "error_context": "boom"},
    )
    fallback = index_row(0, "{}", {"action_origin": "", "created_at": ""})

    assert explicit.action_origin == "pr_review"
    assert explicit.created_at == "2026-06-01T12:00:00+00:00"
    assert explicit.record[9] == "boom"
    assert fallback.action_origin == "initial_implementation"
    assert datetime.fromisoformat(fallback.created_at) is not None


def test_ledger_sync_preserves_public_exports() -> None:
    expected_exports = (
        "compute_signature_hash",
        "connect_wal",
        "sync_ledger_incremental",
        "read_new_rows",
        "index_row",
        "accumulate_signatures",
        "build_row_batch",
        "write_row_batch",
        "IndexedRow",
        "RowBatch",
    )

    for symbol in expected_exports:
        assert hasattr(ledger_sync, symbol)


_BRANCH_NODES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.IfExp, ast.With, ast.AsyncWith)
_NESTING_NODES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.With, ast.AsyncWith)


def _function_complexity(func: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    complexity = 1
    for node in ast.walk(func):
        if isinstance(node, _BRANCH_NODES):
            complexity += 1
        elif isinstance(node, ast.BoolOp):
            complexity += len(node.values) - 1
        elif isinstance(node, ast.comprehension):
            complexity += 1 + len(node.ifs)
    return complexity


def _max_nesting_depth(node: ast.AST, depth: int = 0) -> int:
    next_depth = depth + 1 if isinstance(node, _NESTING_NODES) else depth
    children = list(ast.iter_child_nodes(node))
    if not children:
        return next_depth
    return max(_max_nesting_depth(child, next_depth) for child in children)


def test_ledger_sync_meets_complexity_nesting_and_line_bounds() -> None:
    source_path = Path(ledger_sync.__file__)
    source = source_path.read_text(encoding="utf-8")
    tree = ast.parse(source)

    assert len(source.splitlines()) <= 330
    functions = [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
    assert functions
    for func in functions:
        assert _function_complexity(func) <= 15, f"{func.name} exceeded CC <= 15"
        assert _max_nesting_depth(func) <= 4, f"{func.name} exceeded nesting <= 4"
