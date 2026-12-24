from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, run_review_loop
from sandbox_executor.flow.review.pre_resolver_scope_filter import (
    pre_resolver_out_of_scope_request,
    render_touch_set_prompt_section,
)
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.review_ensemble import (
    ParsedTrailer,
    ReviewCounts,
    ReviewerResult,
    ReviewerVerdict,
    ReviewFinding,
    reviewer_report_rel,
)
from sandbox_executor.review_report_dispositions import FindingRow
from sandbox_executor.review_target import ReviewTarget
from sandbox_executor.touch_set import TouchSet, TouchSetEntry

from tests.flow.helpers import _git
from tests.review_fakes import FakeEnsemble, fake_review_request, with_clean_peers
from tests.review_flow_repo import flow_worktree_copy
from tests.review_loop_stubs import EXEC_TARGET, _ensemble_ctx, _LoopStubs

PLANS = "holon-knowledge/ledger/plans.jsonl"
PLAN_ROW = {
    "plan_id": "P-200-plan",
    "intent_branch": "I-100-intent",
    "plan_branch": "I-100-intent/P-200-plan/_",
    "ledger_revision": 1,
    "touch_set": [{"path": "src/app.py"}],
}
TOUCH_SET = TouchSet((TouchSetEntry("src/app.py"),))


def _finding(path: str, severity: str = "important") -> FindingRow:
    return FindingRow(
        id=f"FIND-1-{path or 'ci'}",
        severity=severity,
        path=path,
        line=None if path else 1,
        reviewers=(1,),
        summary=f"problem at {path}" if path else "CI checks failed",
        recommendation="fix it",
    )


def _objection_at(path: str, severity: str = "important") -> ReviewerResult:
    finding = ReviewFinding(severity, path, 12, f"{severity} problem at {path}")
    parsed = ParsedTrailer(ReviewerVerdict.CHANGES_REQUESTED, ReviewCounts(**{severity: 1}), (finding,))
    return ReviewerResult.completed(1, "fake-agent", "fake-model", reviewer_report_rel(1, 1), "report", parsed)


class _RecordingResolver:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.ensemble_calls: list[Any] = []

    def __call__(self, target, iteration, findings, action_ids, rejected_findings) -> dict[str, Any]:
        self.calls.append({"iteration": iteration, "ids": [f.id for f in findings]})
        dispositions = [
            {
                "id": f.id,
                "severity": f.severity,
                "path": f.path,
                "line": f.line,
                "summary": f.summary,
                "disposition": "open",
            }
            for f in findings
        ]
        return {"dispositions": dispositions, "pushed": False}


def _run_loop(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    reviewer: ReviewerResult,
    scope: list[str],
    excluded: dict[str, list[str]] | None = None,
) -> tuple[dict[str, Any], FlowContext, _RecordingResolver]:
    def real_head(repo_dir: str, review_target: str) -> tuple[ReviewTarget, None]:
        return ReviewTarget(review_target, review_target, _git(work, "rev-parse", "HEAD")), None

    ctx = _ensemble_ctx(work, intent_data={"scope": scope, **(excluded or {})})
    resolver = _RecordingResolver()
    first_pass = with_clean_peers([reviewer])
    ensemble = FakeEnsemble(lambda size: first_pass if not ensemble.calls[1:] else with_clean_peers([]))
    resolver.ensemble_calls = ensemble.calls
    monkeypatch.setattr("sandbox_executor.flow.review.loop_iteration._resolve_reviewed_target", real_head)
    with _LoopStubs():
        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=1,
            ensemble_size=3,
            run_ensemble_fn=ensemble,
            run_resolver_fn=resolver,
        )
    return res, ctx, resolver


@pytest.fixture
def work(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    _, worktree = flow_worktree_copy(tmp_path_factory, tmp_path)
    (worktree / PLANS).write_text(json.dumps(PLAN_ROW) + "\n", encoding="utf-8")
    _git(worktree, "add", PLANS)
    _git(worktree, "commit", "-q", "-m", "plan rows")
    _git(worktree, "push", "-q", "origin", f"HEAD:refs/heads/{EXEC_TARGET}")
    _git(worktree, "fetch", "-q", "origin")
    return worktree


class TestPromptSectionRendering:
    def test_the_section_lists_allowed_paths_and_deferral_guidance(self):
        section = render_touch_set_prompt_section(TOUCH_SET, ["tests/test_app.py (new)"])

        assert section is not None
        assert section.startswith("## Allowed Touch Set Boundary")
        assert "- `src/app.py`" in section
        assert "- `tests/test_app.py`" in section
        assert "(new)" not in section
        assert "non-blocking deferred notes" in section
        assert "genuine correctness bugs" in section

    def test_the_boundary_sentence_no_longer_limits_widening_to_intent_scope_paths(self):
        section = render_touch_set_prompt_section(TOUCH_SET, ["tests/test_app.py"])

        assert section is not None
        assert "may be widened to cover" not in section
        assert "Review may only change files" not in section
        assert "widened to a file outside this list only when" in section

    def test_excluded_intent_entries_are_not_put_into_the_section(self):
        section = render_touch_set_prompt_section(TOUCH_SET, ["tests/test_app.py"])

        assert section is not None
        assert "out_of_scope" not in section and "reserved" not in section

    def test_the_section_lists_intent_scope_paths_without_a_touch_set(self):
        section = render_touch_set_prompt_section(None, ["src/app.py", "docs/readme.md"])

        assert section is not None
        assert "- `src/app.py`" in section and "- `docs/readme.md`" in section

    def test_a_path_shared_by_both_sources_is_listed_once(self):
        shared = TouchSet((TouchSetEntry("src/app.py"), TouchSetEntry("src/lib.py")))
        section = render_touch_set_prompt_section(shared, ["src/app.py"])

        assert section is not None
        assert section.count("- `src/app.py`") == 1

    def test_no_scope_yields_no_section(self):
        assert render_touch_set_prompt_section(None, None) is None
        assert render_touch_set_prompt_section(None, []) is None
        assert render_touch_set_prompt_section(TouchSet(()), None) is None


class TestPreResolverOutOfScopeRequest:
    def test_a_missing_or_empty_touch_set_never_filters(self):
        assert pre_resolver_out_of_scope_request([_finding("docs/other.md")], None) is None
        assert pre_resolver_out_of_scope_request([_finding("docs/other.md")], TouchSet(())) is None

    def test_in_scope_blocking_findings_do_not_filter(self):
        findings = [_finding("src/app.py"), _finding("src/app.py", "critical")]
        assert pre_resolver_out_of_scope_request(findings, TOUCH_SET) is None

    def test_an_out_of_scope_blocking_finding_builds_a_request(self):
        request = pre_resolver_out_of_scope_request([_finding("docs/other.md")], TOUCH_SET)

        assert request is not None
        assert request.paths == ("docs/other.md",)
        assert request.finding_ids == ("FIND-1-docs/other.md",)
        assert request.reasons == (("docs/other.md", "FIND-1-docs/other.md"),)
        assert request.rejected_tokens == ()

    def test_nit_findings_are_deferred_and_never_filter(self):
        assert pre_resolver_out_of_scope_request([_finding("docs/other.md", "nit")], TOUCH_SET) is None

    def test_ci_and_synthetic_findings_without_a_concrete_path_never_filter(self):
        assert pre_resolver_out_of_scope_request([_finding("")], TOUCH_SET) is None
        assert pre_resolver_out_of_scope_request([_finding("(synthetic)")], TOUCH_SET) is None

    def test_glob_touch_set_entries_match_nested_paths(self):
        docs_glob = TouchSet((TouchSetEntry("docs/**"),))
        assert pre_resolver_out_of_scope_request([_finding("docs/other.md")], docs_glob) is None


class TestEnsembleBoundarySection:
    def test_a_scoped_intent_gets_the_boundary_section_on_the_request(self, tmp_path, monkeypatch):
        from sandbox_executor.flow.review.ensemble import _ensemble_iteration

        ctx = FlowContext(repo_dir=str(tmp_path), intent_data={"scope": ["src/app.py"]}, token_reduce=False)
        target = ReviewTarget(raw="b", head_branch="b", head_sha="0" * 40)
        monkeypatch.setattr("sandbox_executor.flow.review.ensemble._review_base_ref", lambda *_, **__: "origin/main")
        monkeypatch.setattr("sandbox_executor.flow.review.ensemble.build_review_request", fake_review_request)
        ensemble = FakeEnsemble()

        reviewers, error = _ensemble_iteration(ctx, target, "main", 1, ("T", "B"), ensemble, 1)

        assert error is None and len(reviewers) == 1
        body = ensemble.calls[0]["request"].pr_body
        assert "## Allowed Touch Set Boundary" in body
        assert "- `src/app.py`" in body

    def test_an_unscoped_intent_leaves_the_request_body_unchanged(self, tmp_path, monkeypatch):
        from sandbox_executor.flow.review.ensemble import _ensemble_iteration

        ctx = FlowContext(repo_dir=str(tmp_path), token_reduce=False)
        target = ReviewTarget(raw="b", head_branch="b", head_sha="0" * 40)
        monkeypatch.setattr("sandbox_executor.flow.review.ensemble._review_base_ref", lambda *_, **__: "origin/main")
        monkeypatch.setattr("sandbox_executor.flow.review.ensemble.build_review_request", fake_review_request)
        ensemble = FakeEnsemble()

        _ensemble_iteration(ctx, target, "main", 1, ("T", "B"), ensemble, 1)

        assert ensemble.calls[0]["request"].pr_body == "B"


class TestPreResolverShortCircuit:
    def test_an_out_of_scope_blocking_finding_no_longer_halts_before_the_resolver(
        self, work: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        res, ctx, resolver = _run_loop(work, monkeypatch, _objection_at("docs/other.md"), ["src/app.py"])

        assert len(resolver.calls) == 1
        assert not res.get("blocked_on")
        assert "blocked_on" not in ctx.review_state
        assert read_merged_rows_at_ref(str(work), f"refs/remotes/origin/{EXEC_TARGET}", "plans.jsonl") == [PLAN_ROW]

    @pytest.mark.parametrize(
        ("list_name", "entry"),
        [("out_of_scope", "docs/other.md"), ("reserved", "docs/other.md"), ("out_of_scope", "docs/")],
    )
    def test_a_blocking_finding_at_an_excluded_path_halts_with_zero_resolver_calls(
        self, list_name: str, entry: str, work: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        res, ctx, resolver = _run_loop(
            work, monkeypatch, _objection_at("docs/other.md"), ["src/app.py"], {list_name: [entry]}
        )

        assert resolver.calls == []
        blocked = res["blocked_on"]
        assert blocked["finding_ids"] and blocked["paths"] == ["docs/other.md"]
        assert "docs/other.md" in blocked["reason"]
        assert list_name in blocked["reason"] and "excluded by the intent" in blocked["reason"]
        assert ctx.review_state["blocked_on"]["reason"] == blocked["reason"]

    def test_an_in_scope_blocking_finding_dispatches_the_resolver_unchanged(
        self, work: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        res, _ctx, resolver = _run_loop(work, monkeypatch, _objection_at("src/app.py"), ["src/app.py"])

        assert len(resolver.calls) == 1
        assert not res.get("blocked_on")
        assert "## Allowed Touch Set Boundary" in resolver.ensemble_calls[0]["request"].pr_body

    def test_an_intent_scope_path_outside_the_touch_set_still_dispatches_the_resolver(
        self, work: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scope = ["src/app.py", "docs/other.md"]

        res, _ctx, resolver = _run_loop(work, monkeypatch, _objection_at("docs/other.md"), scope)

        assert len(resolver.calls) == 1
        assert not res.get("blocked_on")
