from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, run_review_loop, serialize_open
from sandbox_executor.flow.review import carried_findings
from sandbox_executor.flow.review.out_of_touch_set_widening import (
    _is_out_of_touch_set_block,
    _mark_out_of_touch_set_block,
    _request_from_block,
)
from sandbox_executor.review_report import FindingRow
from sandbox_executor.review_target import ReviewTarget

from tests.flow.helpers import _git
from tests.flow.review.test_loop_out_of_touch_set import (
    PLAN_ROW,
    _ScriptedResolver,
    _seed_plan_rows,
)
from tests.review_fakes import FakeEnsemble
from tests.review_flow_repo import flow_worktree_copy, plan_rows_on_origin
from tests.review_loop_stubs import EXEC_TARGET, _ensemble_ctx, _LoopStubs

CARRIED = FindingRow("R1-F1", "important", "src/app.py", 12, (1,), "important problem in the handler", "Fix it.")
RECORDED_REASON = (
    "resolver needs out-of-touch-set edit(s) tests/test_app.py for finding(s) R1-F1: "
    "tests/test_app.py outside the intent scope"
)
REDECISION_LOG = "Deciding the recorded out-of-touch-set block"


def _recorded_block(head_sha: str, **overrides: Any) -> dict[str, Any]:
    block = {"head_sha": head_sha, "finding_ids": ["R1-F1"], "reason": RECORDED_REASON, "paths": ["tests/test_app.py"]}
    return {**block, **overrides}


class TestBlockKind:
    def test_a_marked_record_is_an_out_of_touch_set_block(self) -> None:
        record = _mark_out_of_touch_set_block({"head_sha": "a" * 40, "finding_ids": [], "reason": "r"})

        assert _is_out_of_touch_set_block(record)

    def test_an_unmarked_record_with_paths_is_an_out_of_touch_set_block(self) -> None:
        assert _is_out_of_touch_set_block(_recorded_block("a" * 40))

    @pytest.mark.parametrize(
        "record",
        [
            {"head_sha": "a" * 40, "finding_ids": ["FIND-CI-001"], "reason": carried_findings._CLEAN_TREE_REASON},
            {"head_sha": "a" * 40, "finding_ids": ["R1-F1"], "reason": "r", "paths": []},
            {"head_sha": "a" * 40, "finding_ids": ["R1-F1"], "reason": "r", "paths": "tests/test_app.py"},
            {"blocked_on": "main-baseline-failing", "reason": "main is red"},
            {"head_sha": "a" * 40, "reason": "r", "paths": ["tests/test_app.py"], "kind": "local-test"},
        ],
    )
    def test_records_of_other_kinds_are_not_out_of_touch_set_blocks(self, record: dict[str, Any]) -> None:
        assert not _is_out_of_touch_set_block(record)


class TestRequestFromBlock:
    def test_the_request_carries_the_recorded_paths_and_finding_ids(self) -> None:
        record = _recorded_block("a" * 40, finding_ids=["R1-F1", "R1-F2"], paths=["./tests/test_app.py", "docs/a.md"])

        request = _request_from_block(record)

        assert request.paths == ("tests/test_app.py", "docs/a.md")
        assert request.finding_ids == ("R1-F1", "R1-F2")
        assert request.reasons == (("tests/test_app.py", "R1-F1"), ("docs/a.md", "R1-F1"))
        assert request.rejected_tokens == ()

    def test_unsafe_recorded_tokens_return_to_the_rejected_tokens(self) -> None:
        record = _recorded_block("a" * 40, paths=["tests/test_app.py", "../x.py", "/etc/passwd", "src/*.py", 7])

        request = _request_from_block(record)

        assert request.paths == ("tests/test_app.py",)
        assert request.rejected_tokens == ("../x.py", "/etc/passwd", "src/*.py")

    def test_a_record_without_finding_ids_still_builds_a_request(self) -> None:
        request = _request_from_block({"head_sha": "a" * 40, "paths": ["tests/test_app.py"]})

        assert request.paths == ("tests/test_app.py",)
        assert request.finding_ids == () and request.reasons == (("tests/test_app.py", ""),)


@pytest.fixture
def work(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    _, worktree = flow_worktree_copy(tmp_path_factory, tmp_path)
    _seed_plan_rows(worktree, [PLAN_ROW])
    return worktree


def _resume_loop(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    intent: dict[str, Any],
    block: dict[str, Any],
    dry_run: bool = False,
) -> tuple[dict[str, Any], FlowContext, _ScriptedResolver]:
    def real_head(repo_dir: str, review_target: str) -> tuple[ReviewTarget, None]:
        return ReviewTarget(review_target, review_target, _git(work, "rev-parse", "HEAD")), None

    ctx = _ensemble_ctx(work, intent_data=intent)
    ctx.carried_review_findings = serialize_open([CARRIED], {})
    ctx.review_state["blocked_on"] = block
    resolver = _ScriptedResolver([ctx], work, [None])
    monkeypatch.setattr("sandbox_executor.flow.review.loop_iteration._resolve_reviewed_target", real_head)
    with _LoopStubs():
        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=1,
            ensemble_size=3,
            dry_run=dry_run,
            run_ensemble_fn=FakeEnsemble(),
            run_resolver_fn=resolver,
            first_iteration=2,
        )
    return res, ctx, resolver


class TestResumedReviewRun:
    def test_a_checkpointed_block_for_the_current_head_widens_and_dispatches_the_resolver(
        self, work: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        block = _recorded_block(_git(work, "rev-parse", "HEAD"))

        res, ctx, resolver = _resume_loop(work, monkeypatch, {"scope": ["src/app.py"]}, block)

        assert sum(REDECISION_LOG in line for line in ctx.logs) == 1
        assert len(resolver.calls) == 1 and resolver.calls[0]["ids"] == ["R1-F1"]
        assert resolver.calls[0]["touch_set"] == ["src/app.py", "tests/test_app.py"]
        rows = plan_rows_on_origin(work)
        assert len(rows) == 2
        assert rows[-1]["scope_widening"] == [
            {"path": "tests/test_app.py", "reason": rows[-1]["scope_expansion"][0]["reason"], "stage": "review"}
        ]
        assert "R1-F1" in rows[-1]["scope_widening"][0]["reason"]
        assert not res.get("blocked_on") and "blocked_on" not in ctx.review_state

    @pytest.mark.parametrize("list_name", ["out_of_scope", "reserved"])
    def test_a_checkpointed_block_naming_an_excluded_path_halts_once_with_the_new_reason(
        self, list_name: str, work: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        head = _git(work, "rev-parse", "HEAD")
        intent = {"scope": ["src/app.py"], list_name: ["tests/"]}

        res, ctx, resolver = _resume_loop(work, monkeypatch, intent, _recorded_block(head))

        assert resolver.calls == []
        blocked = res["blocked_on"]
        assert f"tests/test_app.py matched the intent's {list_name} list; excluded by the intent" in blocked["reason"]
        assert "outside the intent scope" not in blocked["reason"]
        assert blocked["head_sha"] == head and blocked["paths"] == ["tests/test_app.py"]
        assert _is_out_of_touch_set_block(ctx.review_state["blocked_on"])
        assert sum("Already halted on blocked_on" in line for line in ctx.logs) == 1
        assert plan_rows_on_origin(work) == [PLAN_ROW]

    def test_a_checkpointed_block_for_another_head_is_dropped_without_a_new_decision(
        self, work: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        res, ctx, resolver = _resume_loop(work, monkeypatch, {"scope": ["src/app.py"]}, _recorded_block("f" * 40))

        assert sum(REDECISION_LOG in line for line in ctx.logs) == 0
        assert len(resolver.calls) == 1 and resolver.calls[0]["touch_set"] == ["src/app.py"]
        assert plan_rows_on_origin(work) == [PLAN_ROW]
        assert not res.get("blocked_on")

    def test_a_checkpointed_block_behind_a_code_commit_is_dropped_without_a_new_decision(
        self, work: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        block = _recorded_block(_git(work, "rev-parse", "HEAD"))
        (work / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        _git(work, "commit", "-q", "-am", "code change")
        _git(work, "push", "-q", "origin", f"HEAD:refs/heads/{EXEC_TARGET}")

        res, ctx, resolver = _resume_loop(work, monkeypatch, {"scope": ["src/app.py"]}, block)

        assert sum(REDECISION_LOG in line for line in ctx.logs) == 0
        assert len(resolver.calls) == 1 and resolver.calls[0]["touch_set"] == ["src/app.py"]
        assert plan_rows_on_origin(work) == [PLAN_ROW]
        assert not res.get("blocked_on")

    def test_a_clean_tree_block_still_halts_with_its_recorded_reason(
        self, work: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clean_tree = {
            "head_sha": _git(work, "rev-parse", "HEAD"),
            "finding_ids": ["R1-F1"],
            "reason": carried_findings._CLEAN_TREE_REASON,
        }

        res, ctx, resolver = _resume_loop(work, monkeypatch, {"scope": ["src/app.py"]}, clean_tree)

        assert sum(REDECISION_LOG in line for line in ctx.logs) == 0 and resolver.calls == []
        assert res["blocked_on"]["reason"] == carried_findings._CLEAN_TREE_REASON
        assert plan_rows_on_origin(work) == [PLAN_ROW]

    def test_a_dry_run_does_not_widen_a_checkpointed_block(self, work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        block = _recorded_block(_git(work, "rev-parse", "HEAD"))

        _res, ctx, resolver = _resume_loop(work, monkeypatch, {"scope": ["src/app.py"]}, block, dry_run=True)

        assert sum(REDECISION_LOG in line for line in ctx.logs) == 0 and resolver.calls == []
        assert plan_rows_on_origin(work) == [PLAN_ROW]
