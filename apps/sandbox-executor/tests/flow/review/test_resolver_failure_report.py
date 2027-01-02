from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review import resolver, resolver_failure_report
from sandbox_executor.flow.review.resolver import ResolverInput, _dispatch_review_resolver
from sandbox_executor.flow.review.resolver_failure_report import (
    _extract_resolver_failure_verdicts,
    _render_resolver_failure_comment,
    _report_resolver_test_failures,
)
from sandbox_executor.flow.review.test_run_record import _recording_test_runs
from sandbox_executor.ledger.merged import read_merged_rows
from sandbox_executor.resolver_result import RESOLVER_RESULT_MARKER, TEST_RUNS_KEY
from sandbox_executor.review_target import ReviewTarget


class _FakeGitHubAdapter:
    def __init__(self, *, available: bool = True, ok: bool = True, error: str = "") -> None:
        self.available = available
        self.ok = ok
        self.error = error
        self.calls: list[list[str]] = []

    def gh_result(self, args: list[str]) -> SimpleNamespace:
        self.calls.append(list(args))
        return SimpleNamespace(ok=self.ok, error=self.error)


def test_extract_verdicts_filters_unknown_sources_and_deduplicates() -> None:
    test_run = {
        TEST_RUNS_KEY: [
            {
                "source": "rerun_base_snapshot",
                "test_mode": "targeted",
                "test_seconds": 1.2,
                "cleared_failures": ["tests/test_b.py::test_two", "tests/test_a.py::test_one", ""],
                "refused_failures": ["tests/test_c.py::test_three"],
            },
            {
                "source": "unknown_source",
                "test_mode": "targeted",
                "test_seconds": 0.5,
                "cleared_failures": ["tests/test_ignored.py::test_x"],
            },
            {
                "source": "serial_rerun",
                "test_mode": "targeted",
                "test_seconds": 0.8,
                "cleared_failures": ["tests/test_a.py::test_one"],
            },
        ]
    }

    cleared, refused = _extract_resolver_failure_verdicts(test_run)

    assert cleared == ("tests/test_a.py::test_one", "tests/test_b.py::test_two")
    assert refused == ("tests/test_c.py::test_three",)


def test_a_verdict_entry_that_stands_for_no_run_still_names_its_failures() -> None:
    test_run = {TEST_RUNS_KEY: [{"refused_failures": ["tests/test_a.py::test_alpha"]}, "x", {"source": "lint"}]}

    assert _extract_resolver_failure_verdicts(test_run) == ((), ("tests/test_a.py::test_alpha",))


def test_a_long_list_of_names_stays_below_the_comment_limit_and_states_how_many_it_left_out() -> None:
    cleared = tuple(f"tests/test_pre.py::test_known_{index:05d}" for index in range(3000))
    refused = tuple(f"tests/test_new.py::test_regressed_{index:05d}" for index in range(3000))

    body = _render_resolver_failure_comment(2, "abcdef1234567890", cleared, refused)
    short = _render_resolver_failure_comment(2, "abcdef1234567890", cleared, refused[:3])

    assert max(len(body), len(short)) <= 60_000
    for names, label in ((cleared, "test_known_"), (refused, "test_regressed_")):
        shown = sum(1 for line in body.splitlines() if label in line)
        assert 0 < shown < len(names)
        assert f"- and {len(names) - shown} more, left out to keep this comment within the size limit" in body
    assert all(f"`{name}`" in short for name in refused[:3])
    assert sum(1 for line in short.splitlines() if "test_known_" in line) > sum(
        1 for line in body.splitlines() if "test_known_" in line
    )
    assert short.count("left out to keep this comment within the size limit") == 1


def test_report_posts_pr_comment_naming_cleared_and_refused_failures(tmp_path: Path) -> None:
    context = FlowContext(repo_dir=str(tmp_path), execution_branch="I-1/P-2/E-3/_")
    target = ReviewTarget(raw="https://example.test/pull/42", head_branch="feature", head_sha="abcdef1234567890")
    adapter = _FakeGitHubAdapter()
    test_run = {
        TEST_RUNS_KEY: [
            {
                "source": "rerun_base_snapshot",
                "test_mode": "targeted",
                "test_seconds": 1.5,
                "cleared_failures": ["tests/test_pre.py::test_known"],
                "refused_failures": ["tests/test_new.py::test_regressed"],
            }
        ]
    }

    posted = _report_resolver_test_failures(context, target, 2, test_run, github=adapter)

    assert posted is True
    assert len(adapter.calls) == 1
    args = adapter.calls[0]
    assert args[:3] == ["pr", "comment", "https://example.test/pull/42"]
    body = args[4]
    assert "tests/test_pre.py::test_known" in body
    assert "tests/test_new.py::test_regressed" in body
    assert body == _render_resolver_failure_comment(
        2, "abcdef1234567890", ("tests/test_pre.py::test_known",), ("tests/test_new.py::test_regressed",)
    )
    assert any("tests/test_pre.py::test_known" in line for line in context.logs)
    assert any("tests/test_new.py::test_regressed" in line for line in context.logs)


def test_report_skips_pr_comment_on_empty_dry_run_or_unavailable(tmp_path: Path) -> None:
    target = ReviewTarget(raw="https://example.test/pull/42", head_branch="feature", head_sha="abcdef123456")
    test_run = {
        TEST_RUNS_KEY: [
            {
                "source": "rerun_base_snapshot",
                "test_mode": "targeted",
                "test_seconds": 1.0,
                "cleared_failures": ["tests/test_pre.py::test_known"],
            }
        ]
    }

    dry_ctx = FlowContext(repo_dir=str(tmp_path), execution_branch="I-1/P-2/E-3/_", dry_run=True)
    adapter = _FakeGitHubAdapter()
    assert _report_resolver_test_failures(dry_ctx, target, 1, test_run, github=adapter) is False
    assert adapter.calls == []

    normal_ctx = FlowContext(repo_dir=str(tmp_path), execution_branch="I-1/P-2/E-3/_")
    assert _report_resolver_test_failures(normal_ctx, target, 1, {TEST_RUNS_KEY: []}, github=adapter) is False
    assert (
        _report_resolver_test_failures(normal_ctx, target, 1, test_run, github=_FakeGitHubAdapter(available=False))
        is False
    )


def test_dispatch_resolver_records_failure_names_in_ledger_and_posts_to_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload: dict[str, Any] = {
        RESOLVER_RESULT_MARKER: True,
        "dispositions": [],
        "head_sha": "new-head",
        "lint_passed": True,
        "tests_passed": True,
        "test_mode": "full",
        "test_seconds": 12.0,
        TEST_RUNS_KEY: [
            {
                "source": "rerun_base_snapshot",
                "test_mode": "targeted",
                "test_seconds": 1.1,
                "cleared_failures": ["tests/test_pre.py::test_known"],
                "refused_failures": ["tests/test_new.py::test_blocked"],
            }
        ],
    }

    def fake_dispatch(_context: Any, _role: str, _args: list[str], *, result_file: str) -> int:
        Path(result_file).write_text(json.dumps(payload), encoding="utf-8")
        return 0

    adapter = _FakeGitHubAdapter()
    monkeypatch.setattr(resolver, "_dispatch_role", fake_dispatch)
    monkeypatch.setattr(resolver, "_push_resolver_head", lambda *_a: (True, None))
    monkeypatch.setattr(resolver_failure_report, "GitHubAdapter", lambda _worktree: adapter)

    context = FlowContext(repo_dir=str(tmp_path), execution_branch="I-1/P-2/E-3/_")
    rt = SimpleNamespace(
        context=context,
        exec_file=str(tmp_path / "executions.jsonl"),
        review_target="https://example.test/pull/77",
        effective_dry_run=False,
    )
    target = ReviewTarget(raw="https://example.test/pull/77", head_branch="feature", head_sha="old-head")

    with _recording_test_runs(rt, 3):
        _dispatch_review_resolver(context, target, 3, ResolverInput(findings=[]))

    rows = [
        row
        for row in read_merged_rows(rt.exec_file)
        if row.get("test_run_source") == "resolver_pre_push.rerun_base_snapshot"
    ]
    assert len(rows) == 1
    assert rows[0]["cleared_failures"] == ["tests/test_pre.py::test_known"]
    assert rows[0]["refused_failures"] == ["tests/test_new.py::test_blocked"]
    assert len(adapter.calls) == 1
    assert "`new-head`" in adapter.calls[0][4]
    assert "`old-head`" not in adapter.calls[0][4]
    assert "tests/test_pre.py::test_known" in adapter.calls[0][4]
    assert "tests/test_new.py::test_blocked" in adapter.calls[0][4]
