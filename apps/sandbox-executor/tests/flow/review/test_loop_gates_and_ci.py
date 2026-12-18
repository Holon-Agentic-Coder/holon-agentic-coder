import sys
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, run_review_loop
from sandbox_executor.flow.github.pr_head import PR_HEAD_TIMEOUT_SECONDS
from sandbox_executor.flow.review import ci_inspection
from sandbox_executor.flow.review import loop as loop_module
from sandbox_executor.flow.review.approval_gates import diff_gate_of
from sandbox_executor.flow.review.main_baseline_guard import BaselineSeams
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.review_target import DiffVerdict, ReviewTarget

from tests.flow.github.fake_github import FakeGitHub, ci_checks_payload
from tests.flow.helpers import _git
from tests.review_fakes import FakeEnsemble, objecting_reviewer, with_clean_peers
from tests.review_flow_repo import flow_worktree_copy
from tests.review_loop_stubs import EXEC_TARGET, _ensemble_ctx, _LoopStubs


def _applied(findings: Any) -> list[dict[str, Any]]:
    return [
        {
            "id": f.id,
            "severity": f.severity,
            "path": f.path,
            "line": f.line,
            "summary": f.summary,
            "disposition": "applied",
        }
        for f in findings
    ]


def _pushes(outcome: dict[str, Any]) -> dict[str, Any]:
    return {"head_sha": "c" * 40, "pushed": True} if outcome.get("pushed") else {"pushed": False}


class TestScopedDeltaReviewInTheLoop:
    @staticmethod
    def _run(
        work: Path, monkeypatch: pytest.MonkeyPatch, severity: str = "important"
    ) -> tuple[dict[str, Any], FlowContext, FakeEnsemble, list[str]]:
        addressed: list[str] = []

        def pushing_resolver(target, iteration, findings, action_ids, rejected_findings):
            addressed.extend(f.id for f in findings)
            (work / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
            _git(work, "commit", "-q", "-am", "fix")
            _git(work, "push", "-q", "origin", f"HEAD:refs/heads/{EXEC_TARGET}")
            return {"dispositions": _applied(findings), "head_sha": _git(work, "rev-parse", "HEAD"), "pushed": True}

        def real_head(repo_dir: str, review_target: str):
            return ReviewTarget(review_target, review_target, _git(work, "rev-parse", "HEAD")), None

        ctx = _ensemble_ctx(work)
        first_pass = with_clean_peers([objecting_reviewer(1, severity)])
        ensemble = FakeEnsemble(lambda size: first_pass if not ensemble.calls[1:] else with_clean_peers([]))
        monkeypatch.setattr("sandbox_executor.flow.review.loop_iteration._resolve_reviewed_target", real_head)
        with _LoopStubs():
            res = run_review_loop(
                ctx,
                target=EXEC_TARGET,
                max_iterations=2,
                ensemble_size=3,
                run_ensemble_fn=ensemble,
                run_resolver_fn=pushing_resolver,
            )
        return res, ctx, ensemble, addressed

    @staticmethod
    def _modes(ctx: FlowContext) -> list[str]:
        return [line.split("Review mode at iteration ")[1] for line in ctx.logs if "Review mode at iteration" in line]

    def test_the_pass_after_a_resolver_fix_is_scoped(self, tmp_path, tmp_path_factory, monkeypatch):
        monkeypatch.delenv("HOLON_SCOPED_REVIEW_MAX_LINES", raising=False)
        _, work = flow_worktree_copy(tmp_path_factory, tmp_path)

        res, ctx, ensemble, addressed = self._run(work, monkeypatch)

        assert res["consensus"]["approved"] is True
        assert self._modes(ctx) == ["1: full (last reviewed head unknown).", "2: scoped (delta 2 lines)."]
        assert diff_gate_of(ctx).mode == "scoped"
        first, second = (call["request"] for call in ensemble.calls)
        assert "Scoped Delta Review" not in first.pr_body
        assert "-x = 1" in second.diff_text and "+x = 2" in second.diff_text
        # why: the ledger commit between passes is bookkeeping and must stay out of the scoped diff
        assert "holon-knowledge" not in second.diff_text
        assert f"`{addressed[0]}`" in second.pr_body and "`src/app.py`:" in second.pr_body

    def test_the_pass_after_a_critical_finding_is_full(self, tmp_path, tmp_path_factory, monkeypatch):
        monkeypatch.delenv("HOLON_SCOPED_REVIEW_MAX_LINES", raising=False)
        _, work = flow_worktree_copy(tmp_path_factory, tmp_path)

        res, ctx, ensemble, _addressed = self._run(work, monkeypatch, "critical")

        assert res["consensus"]["approved"] is True
        assert self._modes(ctx)[1] == "2: full (critical finding on last pass)."
        assert all("Scoped Delta Review" not in call["request"].pr_body for call in ensemble.calls)

    def test_a_zero_limit_keeps_every_pass_full(self, tmp_path, tmp_path_factory, monkeypatch):
        monkeypatch.setenv("HOLON_SCOPED_REVIEW_MAX_LINES", "0")
        _, work = flow_worktree_copy(tmp_path_factory, tmp_path)

        res, ctx, ensemble, _addressed = self._run(work, monkeypatch)

        assert res["consensus"]["approved"] is True
        assert self._modes(ctx) == ["1: full (disabled).", "2: full (disabled)."]
        assert diff_gate_of(ctx).mode == "full"
        assert all("Scoped Delta Review" not in call["request"].pr_body for call in ensemble.calls)

    def test_a_conflict_scope_re_review_records_a_scoped_gate_even_when_the_delta_is_full(
        self, tmp_path, tmp_path_factory, monkeypatch
    ):
        monkeypatch.setenv("HOLON_SCOPED_REVIEW_MAX_LINES", "0")
        _, work = flow_worktree_copy(tmp_path_factory, tmp_path)

        def real_head(repo_dir: str, review_target: str):
            return ReviewTarget(review_target, review_target, _git(work, "rev-parse", "HEAD")), None

        ctx = _ensemble_ctx(work)
        ctx.review_scope_paths = ["src/app.py"]
        ensemble = FakeEnsemble()
        monkeypatch.setattr("sandbox_executor.flow.review.loop_iteration._resolve_reviewed_target", real_head)
        with _LoopStubs():
            res = run_review_loop(ctx, target=EXEC_TARGET, max_iterations=1, ensemble_size=3, run_ensemble_fn=ensemble)

        assert res["consensus"]["approved"] is True
        assert self._modes(ctx) == ["1: full (disabled)."]
        assert diff_gate_of(ctx).mode == "scoped"


class TestEveryFindingNeedsAResolverOutcome:
    @staticmethod
    def _run(tmp_path: Path, outcome: dict[str, Any]) -> dict[str, Any]:
        def ensemble(size: int):
            first = not ensemble_fake.calls[1:]
            return with_clean_peers([objecting_reviewer(1, "nit")] if first else [], size)

        def resolver(target, iteration, findings, action_ids, rejected_findings):
            return {"dispositions": [{**row, **outcome} for row in _applied(findings)], **_pushes(outcome)}

        ensemble_fake = FakeEnsemble(ensemble)
        with _LoopStubs():
            return run_review_loop(
                _ensemble_ctx(tmp_path),
                target=EXEC_TARGET,
                max_iterations=2,
                ensemble_size=3,
                run_ensemble_fn=ensemble_fake,
                run_resolver_fn=resolver,
            )

    @pytest.mark.parametrize(
        "outcome",
        [
            {"disposition": "open", "evidence": "could not reproduce"},
            {"disposition": "applied", "pushed": False},
        ],
    )
    def test_a_finding_left_without_an_outcome_blocks_a_clean_re_review(self, tmp_path, outcome):
        res = self._run(tmp_path, outcome)

        assert res["consensus"]["approved"] is False
        assert res["consensus"]["status"] != "approved"
        assert any(b.endswith("with a reason): R1-F1") for b in res["consensus_blockers"])

    @pytest.mark.parametrize(
        "outcome",
        [
            {"disposition": "applied", "pushed": True},
            {"disposition": "rejected", "rejection_reason": "inaccurate"},
        ],
    )
    def test_a_finding_applied_with_a_commit_or_rejected_with_a_reason_lets_a_clean_re_review_approve(
        self, tmp_path, outcome
    ):
        res = self._run(tmp_path, outcome)

        assert res["consensus"]["approved"] is True
        assert res["consensus_blockers"] == []

    @staticmethod
    def _run_three(tmp_path: Path, outcomes: list[dict[str, Any]]) -> tuple[dict[str, Any], list[list[str]]]:
        calls: list[list[str]] = []

        def ensemble(size: int):
            first = not ensemble_fake.calls[1:]
            return with_clean_peers([objecting_reviewer(1, "nit")] if first else [], size)

        def resolver(target, iteration, findings, action_ids, rejected_findings):
            calls.append([row.id for row in findings])
            outcome = outcomes[min(len(calls), len(outcomes)) - 1]
            return {"dispositions": [{**row, **outcome} for row in _applied(findings)], **_pushes(outcome)}

        ensemble_fake = FakeEnsemble(ensemble)
        with _LoopStubs():
            res = run_review_loop(
                _ensemble_ctx(tmp_path),
                target=EXEC_TARGET,
                max_iterations=3,
                ensemble_size=3,
                run_ensemble_fn=ensemble_fake,
                run_resolver_fn=resolver,
            )
        return res, calls

    def test_an_unpushed_fix_goes_back_to_the_resolver_and_approves_once_pushed(self, tmp_path):
        res, calls = self._run_three(
            tmp_path, [{"disposition": "applied", "pushed": False}, {"disposition": "applied", "pushed": True}]
        )

        assert calls == [["R1-F1"], ["R1-F1"]]
        assert res["consensus"]["approved"] is True
        assert res["consensus_blockers"] == []

    def test_a_finding_left_open_two_iterations_back_still_blocks_approval(self, tmp_path):
        res, calls = self._run_three(tmp_path, [{"disposition": "open", "evidence": "could not reproduce"}])

        # why: the carried finding is unchanged on an unchanged head, so iteration 3 halts as no-convergence.
        assert calls == [["R1-F1"]] * 2
        assert res["no_convergence"] is True
        assert res["consensus"]["approved"] is False
        assert any(b.endswith("with a reason): R1-F1") for b in res["consensus_blockers"])


def _stub_verified_diff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "sandbox_executor.flow.review.loop_finalize._resolve_review_commit", lambda *_a, **_kw: "abc1234"
    )
    monkeypatch.setattr(
        "sandbox_executor.review_target.verify_review_diff", lambda *_a, **_kw: (DiffVerdict.VERIFIED, "1 path")
    )


def test_an_injected_adapter_receives_every_github_call_of_the_loop(tmp_path, monkeypatch):
    github = FakeGitHub(
        views=[{"number": 7, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"}] * 2,
        checks=ci_checks_payload(passed=1),
        head_sha="stage3-head",
    )
    _stub_verified_diff(monkeypatch)
    res = run_review_loop(_ensemble_ctx(tmp_path), max_iterations=1, run_ensemble_fn=FakeEnsemble(), github=github)

    assert res["consensus"]["approved"] is True
    assert {"open_or_update", "mergeability", "ci_checks", "post_review"} <= set(github.methods())
    assert github.methods()[0] == "open_or_update"
    assert all(args[0] == EXEC_TARGET for name, args in github.calls if name in {"open_or_update", "ci_checks"})


def test_an_injected_adapter_supplies_the_proxy_environment_of_the_loop(tmp_path, monkeypatch):
    github = FakeGitHub(
        views=[{"number": 7, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"}] * 2,
        checks=ci_checks_payload(passed=1),
        head_sha="stage3-head",
        proxy_env={"HTTPS_PROXY": "http://p"},
    )
    resolve_calls: list[Any] = []
    gate_kwargs: list[dict[str, Any]] = []
    orig_gate = loop_module._ReviewTestGate

    def wrapped_gate(*args: Any, **kwargs: Any) -> Any:
        gate_kwargs.append(kwargs)
        return orig_gate(*args, **kwargs)

    _stub_verified_diff(monkeypatch)
    monkeypatch.setattr(loop_module, "review_proxy_env", lambda *a, **kw: resolve_calls.append((a, kw)))
    monkeypatch.setattr(loop_module, "_ReviewTestGate", wrapped_gate)
    res = run_review_loop(_ensemble_ctx(tmp_path), max_iterations=1, run_ensemble_fn=FakeEnsemble(), github=github)

    assert res["consensus"]["approved"] is True
    assert resolve_calls == []
    assert gate_kwargs[-1]["proxy_env"] == {"HTTPS_PROXY": "http://p"}
    assert gate_kwargs[-1]["pr_head"]("feat") == "stage3-head"
    assert github.calls[-1] == ("pr_head_sha", ("feat", PR_HEAD_TIMEOUT_SECONDS))


def test_without_an_injected_adapter_the_loop_builds_one_with_the_resolved_proxy_environment(tmp_path, monkeypatch):
    github = FakeGitHub(
        views=[{"number": 7, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"}] * 2,
        checks=ci_checks_payload(passed=1),
        head_sha="stage3-head",
    )
    ctx = _ensemble_ctx(tmp_path)
    resolve_calls: list[FlowContext] = []
    adapter_calls: list[tuple[Any, ...]] = []

    def fake_resolve(context: FlowContext) -> dict[str, str]:
        resolve_calls.append(context)
        return {"HTTPS_PROXY": "http://p"}

    def fake_adapter(*args: Any) -> FakeGitHub:
        adapter_calls.append(args)
        return github

    _stub_verified_diff(monkeypatch)
    monkeypatch.setattr(loop_module, "review_proxy_env", fake_resolve)
    monkeypatch.setattr(loop_module, "GitHubAdapter", fake_adapter)
    res = run_review_loop(ctx, max_iterations=1, run_ensemble_fn=FakeEnsemble())

    assert res["consensus"]["approved"] is True
    assert resolve_calls == [ctx]
    assert adapter_calls == [(ctx.target_worktree, {"HTTPS_PROXY": "http://p"})]


def test_an_unavailable_adapter_attempts_no_pr(tmp_path, monkeypatch):
    github = FakeGitHub(available=False)
    monkeypatch.setattr("shutil.which", lambda *_a, **_kw: None)
    _stub_verified_diff(monkeypatch)
    res = run_review_loop(
        _ensemble_ctx(tmp_path), max_iterations=1, auto_pr=True, run_ensemble_fn=FakeEnsemble(), github=github
    )

    assert res["pr"] == {}
    assert "open_or_update" not in github.methods()


_UNIT_RUN = {
    "name": "unit",
    "bucket": "fail",
    "state": "FAILURE",
    "link": "https://github.com/o/r/actions/runs/11/job/5",
}
_RED_UNIT_CI = {
    "source": "github_cli",
    "pending": 0,
    "failed": 1,
    "passed": 0,
    "total": 1,
    "all_passed": False,
    "checks": [_UNIT_RUN],
}


def _install_baseline_seams(monkeypatch: pytest.MonkeyPatch, target_conclusion: str) -> None:
    target_checks = [{"name": "unit", "status": "completed", "conclusion": target_conclusion, "run_id": "21"}]
    seams = BaselineSeams(
        target_head=lambda: "b" * 40,
        probe=lambda _sha: target_checks,
        failing_paths=lambda _run_id: ("pkg/tests/test_sample.py",),
        changed_paths=lambda _target, _head: ("pkg/own_change.py",),
    )
    detail = {"name": "unit", "failed_steps": ["Run tests"], "duration_seconds": 1.0, "timing_gate": False}
    monkeypatch.setattr(
        "sandbox_executor.flow.review.ci_noise_rerun.gh_detail_lookup", lambda r, p: lambda c: dict(detail)
    )
    monkeypatch.setattr(
        "sandbox_executor.flow.review.loop_resolver_step.gh_timing_seams",
        lambda r, p: (lambda check: dict(detail), lambda check: []),
    )
    monkeypatch.setattr("sandbox_executor.flow.review.ci_noise_rerun.BaselineSeams", lambda proxy_env: seams)


def _loop_under_baseline(ctx, ci, ensemble=None, disposition=None):
    resolver_calls: list[list[str]] = []
    now = [0.0]

    def resolver(target, iteration, findings, action_ids, rejected_findings):
        resolver_calls.append([finding.id for finding in findings])
        decided = [{**row, "disposition": disposition} for row in _applied(findings)] if disposition else []
        return {"dispositions": decided, "head_sha": target.head_sha, "pushed": False}

    def sleep(seconds: float) -> None:
        now[0] += seconds

    with _LoopStubs(ci=ci):
        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=3,
            ensemble_size=3,
            run_ensemble_fn=ensemble or FakeEnsemble(),
            run_resolver_fn=resolver,
            clock=lambda: now[0],
            sleep=sleep,
        )
    return res, resolver_calls


def _ci_routings(tmp_path: Path) -> list[tuple[str, str]]:
    rows = read_merged_rows(str(tmp_path / "holon-knowledge" / "ledger" / "executions.jsonl"))
    routings = [row["ci_failure_routing"] for row in rows if str(row.get("action_id", "")).startswith("ACT-CIROUTE-")]
    return [(routing["classification"], routing["decision"]) for routing in routings]


def test_a_red_check_inherited_from_the_target_blocks_the_loop_without_a_ci_finding_or_a_resolver(
    tmp_path, monkeypatch
):
    ctx = _ensemble_ctx(tmp_path)
    _install_baseline_seams(monkeypatch, "failure")
    res, resolver_calls = _loop_under_baseline(ctx, _RED_UNIT_CI)

    assert res["blocked_on"]["reason"] == "main-baseline-failing" and res["blocked_on"]["finding_ids"] == []
    assert res["error"] == "main-baseline-failing"
    assert res["consensus"]["approved"] is False
    assert res["findings"] == [] and resolver_calls == []
    assert res["total_iterations"] == 1
    assert _ci_routings(tmp_path) == [("main-baseline-failing", "block")]
    assert res["consensus"]["gates"]["pipeline"]["classification"] == "main-baseline-failing"

    again, resolver_calls = _loop_under_baseline(ctx, None)
    assert again["blocked_on"] is None and again["consensus"]["approved"] is True
    assert resolver_calls == [] and _ci_routings(tmp_path) == [("main-baseline-failing", "block")]


def test_the_same_red_check_on_a_green_target_goes_to_the_resolver_as_a_ci_finding(tmp_path, monkeypatch):
    _install_baseline_seams(monkeypatch, "success")
    res, resolver_calls = _loop_under_baseline(_ensemble_ctx(tmp_path), _RED_UNIT_CI)

    assert res["blocked_on"] is None and res["consensus"]["approved"] is False
    assert resolver_calls and "FIND-CI-001" in resolver_calls[0]
    assert ("defect", "resolve") in _ci_routings(tmp_path)


def _objecting_once() -> FakeEnsemble:
    def reviewers(size: int):
        return with_clean_peers([] if ensemble.calls[1:] else [objecting_reviewer(1, "nit")], size)

    ensemble = FakeEnsemble(reviewers)
    return ensemble


def test_an_inherited_red_check_is_no_ci_finding_under_an_objection_and_then_halts_the_loop(tmp_path, monkeypatch):
    ensemble = _objecting_once()
    _install_baseline_seams(monkeypatch, "failure")
    res, resolver_calls = _loop_under_baseline(_ensemble_ctx(tmp_path), _RED_UNIT_CI, ensemble, "open")

    assert resolver_calls == [["R1-F1"]]
    assert res["blocked_on"]["reason"] == "main-baseline-failing" and res["total_iterations"] == 2
    assert _ci_routings(tmp_path) == [("main-baseline-failing", "block")]
    assert [row["id"] for row in res["open_findings"]] == ["R1-F1"]


def test_the_same_red_check_on_a_green_target_stays_a_ci_finding_while_a_reviewer_objects(tmp_path, monkeypatch):
    ensemble = _objecting_once()
    _install_baseline_seams(monkeypatch, "success")
    res, resolver_calls = _loop_under_baseline(_ensemble_ctx(tmp_path), _RED_UNIT_CI, ensemble, "open")

    assert res["blocked_on"] is None
    assert sorted(resolver_calls[0]) == ["FIND-CI-001", "R1-F1"]


_PENDING_CI = {"all_passed": False, "passed": 0, "failed": 0, "pending": 1, "total": 1, "source": "github_cli"}


def _loop_over_pending_ci(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **kwargs: Any):
    pending = {**_PENDING_CI, "checks": ci_checks_payload(pending=1)}
    settle_calls: list[tuple[Any, ...]] = []

    def fake_settle(*args: Any, **call_kwargs: Any):
        settle_calls.append((args, call_kwargs))
        return pending, None

    monkeypatch.setattr(ci_inspection, "settle_pending_ci", fake_settle)
    with _LoopStubs(ci=_PENDING_CI):
        res = run_review_loop(
            _ensemble_ctx(tmp_path),
            target=EXEC_TARGET,
            max_iterations=1,
            run_ensemble_fn=FakeEnsemble(),
            skip_post=True,
            clock=lambda: 0.0,
            sleep=lambda _s: None,
            **kwargs,
        )
    return res, settle_calls


def test_a_skip_post_container_deferring_ci_never_settles_pending_ci(tmp_path, monkeypatch):
    res, settle_calls = _loop_over_pending_ci(tmp_path, monkeypatch, defer_ci_settle=True)

    assert settle_calls == []
    assert res["ci_checks"]["pending"] == 1
    assert res["consensus"]["approved"] is False


def test_a_loop_without_deferral_still_settles_pending_ci(tmp_path, monkeypatch):
    _res, settle_calls = _loop_over_pending_ci(tmp_path, monkeypatch)

    assert len(settle_calls) == 1


@pytest.mark.parametrize(("flags", "deferred"), [(["--skip-post"], True), ([], False)])
def test_the_container_entrypoint_defers_ci_settling_only_under_skip_post(tmp_path, flags, deferred, monkeypatch):
    from sandbox_executor.entrypoint.review_loop import main as review_loop_main

    (tmp_path / ".git").mkdir()
    runner_args = ["--agent=claude-agent", "--model=claude-fable-5-2"]
    argv = ["review_loop", EXEC_TARGET, *runner_args, f"--target-worktree={tmp_path}", "--dry-run", *flags]
    prepared = ReviewTarget(raw=EXEC_TARGET, head_branch=EXEC_TARGET, head_sha="a" * 40)
    loop_kwargs: list[dict[str, Any]] = []

    def fake_loop(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        loop_kwargs.append(kwargs)
        return {"consensus": {}}

    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(
        "sandbox_executor.entrypoint.review_loop.check_and_resolve_stage_conflicts", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        "sandbox_executor.entrypoint.review_loop_prepare._prepare_workspace", lambda *_a, **_kw: prepared
    )
    monkeypatch.setattr("sandbox_executor.entrypoint.review_loop.run_review_loop", fake_loop)
    with pytest.raises(SystemExit):
        review_loop_main()

    assert loop_kwargs[-1]["defer_ci_settle"] is deferred
    assert loop_kwargs[-1]["skip_post"] is deferred
