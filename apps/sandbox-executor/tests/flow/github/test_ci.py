"""Tests for the bounded wait for CI checks to register when Stage 3 measured no tests."""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest
from sandbox_executor.flow import (
    CI_REGISTRATION_TIMEOUT_ENV_VAR,
    CI_REGISTRATION_TIMEOUT_SECONDS,
    TESTS_NOT_MEASURED_ERROR,
    FlowContext,
    FlowStage,
    StageResult,
    StageStatus,
    probe_ci_checks,
    resolve_ci_registration_timeout,
    run_review_loop,
    run_review_stage,
)
from sandbox_executor.flow.github.ci import _wait_for_ci_registration
from sandbox_executor.flow.github.ci_policy import summarise_ci_checks
from sandbox_executor.ledger import read_merged_rows

from tests.flow.github.fake_github import FakeGitHub, checks_for, merge_view, spawn_failure
from tests.flow.helpers import _verified_diff
from tests.flow.sleep_patch import scoped_sleep_patch


class TestUnmeasuredTestsStopEarly:
    """Unmeasured tests wait boundedly for CI to register, then stop once with NOT_MEASURED."""

    LOCAL: ClassVar[dict[str, Any]] = {
        "source": "local_tests",
        "total": 1,
        "passed": 1,
        "failed": 0,
        "pending": 0,
        "skipped": 0,
        "all_passed": True,
        "checks": [{"name": "local_tests", "bucket": "pass", "state": "SUCCESS"}],
    }
    GITHUB_PASS: ClassVar[dict[str, Any]] = {
        "source": "github_cli",
        "total": 1,
        "passed": 1,
        "failed": 0,
        "pending": 0,
        "skipped": 0,
        "all_passed": True,
        "checks": [{"name": "test", "bucket": "pass", "state": "SUCCESS"}],
    }

    @staticmethod
    def _ctx(tmp_path: Path, payload: dict[str, Any] | None, *, dry_run: bool = False) -> FlowContext:
        ctx = FlowContext(
            repo_dir=str(tmp_path),
            plan_branch="I-1-x/P-2-a-b/_",
            execution_branch="I-1-x/P-2-a-b/E-3-a-b/_",
            dry_run=dry_run,
        )
        if payload is not None:
            ctx.stage_results["execute"] = StageResult(
                stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, payload=payload
            )
        return ctx

    @staticmethod
    def _ledger_rows(tmp_path: Path) -> list[dict[str, Any]]:
        return read_merged_rows(str(tmp_path / "holon-knowledge" / "ledger" / "executions.jsonl"))

    def _loop(
        self,
        ctx: FlowContext,
        statuses: list[dict[str, Any]] | dict[str, Any],
        *,
        gh: str | None = "/usr/bin/gh",
        **kwargs: Any,
    ) -> tuple[dict[str, Any], FakeGitHub, list[float]]:
        """Run the loop over a ``FakeGitHub`` answering each CI probe with the next of ``statuses``.

        ``statuses`` is a list of CI status dicts (the last one repeating) or one dict for every probe; ``gh=None`` is
        a fake without ``gh`` or PR head (``gh_available=True`` keeps the fake's ``gh``). ``shutil.which`` keeps
        fencing the ``gh`` callers outside the adapter.
        """
        sequence = statuses if isinstance(statuses, list) else [statuses]
        github = FakeGitHub(
            available=kwargs.pop("gh_available", gh is not None),
            standing_view=merge_view(),
            checks_sequence=[checks_for(s) for s in sequence],
            head_sha="stage3-head" if gh else None,
        )
        sleeps: list[float] = []
        with (
            pytest.MonkeyPatch.context() as mp,
            scoped_sleep_patch("sandbox_executor.flow.github.ci", sleeps.append),
            scoped_sleep_patch("sandbox_executor.flow.review.loop", sleeps.append),
            _verified_diff(),
        ):
            mp.setattr("shutil.which", lambda *_a, **_k: gh)
            mp.setattr("sandbox_executor.flow.review.loop_finalize._resolve_review_commit", lambda *_a, **_k: "abc123")
            mp.setattr("sandbox_executor.flow.review.local_tests._ReviewLocalTests._head", lambda _self: "stage3-head")
            res = run_review_loop(ctx, auto_pr=False, max_iterations=25, github=github, **kwargs)
        return res, github, sleeps

    def test_checks_registering_after_a_delay_burn_no_review_iterations(self, tmp_path):
        ctx = self._ctx(tmp_path, {"exit_code": 0, "test_pass_rate": None})
        probes = [dict(self.LOCAL), dict(self.LOCAL), dict(self.GITHUB_PASS), dict(self.GITHUB_PASS)]

        res, github, sleeps = self._loop(ctx, probes, ci_registration_timeout=600.0, ci_poll_interval=5.0)

        assert res["consensus"]["approved"] is True
        assert res["total_iterations"] == 1
        assert res["ci_checks"]["source"] == "github_cli"
        assert github.methods().count("ci_checks") == 4
        assert sleeps == [5.0, 5.0]
        rows = self._ledger_rows(tmp_path)
        assert not [r for r in rows if str(r.get("action_id", "")).startswith("ACT-RES")]
        rev_rows = [r for r in rows if str(r.get("action_id", "")).startswith("ACT-REV")]
        # One evaluation row for the iteration plus one row per (fake) reviewer.
        assert len([r for r in rev_rows if "evaluation for" in r["action"]]) == 1
        assert len([r for r in rev_rows if "review_reviewer_index" in r]) == 3

    def test_checks_never_registering_stop_once_with_not_measured(self, tmp_path, monkeypatch: pytest.MonkeyPatch):
        ctx = self._ctx(tmp_path, {"exit_code": 0, "test_pass_rate": None})
        clock = iter(float(t) for t in range(0, 1000, 5))

        monkeypatch.setattr("sandbox_executor.flow.github.ci.time.monotonic", lambda: next(clock))
        res, _github, sleeps = self._loop(ctx, dict(self.LOCAL), ci_registration_timeout=20.0, ci_poll_interval=5.0)

        assert res["consensus"]["approved"] is False
        assert res["consensus"]["status"] == "not_measured"
        assert res["total_iterations"] == 1
        assert res["ci_checks"]["measured"] is False
        assert res["findings"] == ["FIND-CI-001"]
        assert 1 <= len(sleeps) <= 4
        rows = self._ledger_rows(tmp_path)
        assert not [r for r in rows if str(r.get("action_id", "")).startswith("ACT-RES")]
        rev_rows = [r for r in rows if str(r.get("action_id", "")).startswith("ACT-REV")]
        assert len([r for r in rev_rows if "evaluation for" in r["action"]]) == 1
        assert len([r for r in rev_rows if "review_reviewer_index" in r]) == 3
        assert len([r for r in rows if r.get("entry_type") == "summary"]) == 1
        # Evaluation, three reviewer rows, FIND-CI, ACT-POST, summary and the action event.
        assert len(rows) <= 8

    def test_recorded_result_skips_the_registration_wait(self, tmp_path):
        ctx = self._ctx(tmp_path, {"head_sha": "stage3-head", "exit_code": 0, "test_pass_rate": 1.0})

        res, github, sleeps = self._loop(ctx, dict(self.LOCAL), ci_registration_timeout=600.0)

        assert res["consensus"]["approved"] is True
        assert github.methods().count("ci_checks") == 1
        assert sleeps == []

    def test_without_gh_unmeasured_tests_stop_after_one_iteration_without_waiting(self, tmp_path):
        ctx = self._ctx(tmp_path, {"exit_code": 0, "test_pass_rate": None})

        res, _github, sleeps = self._loop(ctx, dict(self.LOCAL), gh=None)

        assert res["consensus"]["status"] == "not_measured"
        assert res["total_iterations"] == 1
        assert sleeps == []

    def test_dry_run_keeps_its_simulated_consensus_without_waiting(self, tmp_path):
        ctx = self._ctx(tmp_path, {"exit_code": 0}, dry_run=True)

        res, _github, sleeps = self._loop(ctx, dict(self.LOCAL), ci_registration_timeout=600.0)

        # A simulated approval is never an approval: the dry run reports not_measured.
        assert res["consensus"]["approved"] is False
        assert res["consensus"]["status"] == "not_measured"
        assert res["ci_checks"]["measured"] is False
        assert sleeps == []
        assert self._ledger_rows(tmp_path) == []

    def test_reviewer_findings_bypass_ci_registration_wait_even_when_tests_unmeasured(self, tmp_path):
        from tests.review_fakes import FakeEnsemble, objecting_reviewer

        ctx = self._ctx(tmp_path, {"exit_code": 0, "test_pass_rate": None})

        res, github, sleeps = self._loop(
            ctx,
            dict(self.LOCAL),
            ci_registration_timeout=600.0,
            run_ensemble_fn=FakeEnsemble([objecting_reviewer(1)]),
        )

        assert res["consensus"]["approved"] is False
        assert sleeps == []
        assert github.methods().count("ci_checks") == 1
        assert not any("FIND-CI" in fid for fid in res["findings"])

    @pytest.mark.parametrize(
        ("explicit", "env", "expected"),
        [
            (None, {}, CI_REGISTRATION_TIMEOUT_SECONDS),
            (30.0, {CI_REGISTRATION_TIMEOUT_ENV_VAR: "90"}, 30.0),
            (None, {CI_REGISTRATION_TIMEOUT_ENV_VAR: "90"}, 90.0),
            (None, {CI_REGISTRATION_TIMEOUT_ENV_VAR: "0"}, 0.0),
            (None, {CI_REGISTRATION_TIMEOUT_ENV_VAR: "bogus"}, CI_REGISTRATION_TIMEOUT_SECONDS),
            (None, {CI_REGISTRATION_TIMEOUT_ENV_VAR: "-5"}, CI_REGISTRATION_TIMEOUT_SECONDS),
        ],
    )
    def test_registration_timeout_resolution(self, explicit, env, expected):
        assert resolve_ci_registration_timeout(explicit, environ=env) == expected

    def test_stage4_reports_unmeasured_tests_distinctly_from_failures(self, tmp_path, monkeypatch: pytest.MonkeyPatch):
        ctx = self._ctx(tmp_path, {"exit_code": 0, "test_pass_rate": None})
        loop_res = {
            "consensus": {"approved": False, "status": "not_measured"},
            "mergeability": {"is_dirty": False},
            "ci_checks": {"source": "local_tests", "measured": False, "all_passed": False},
        }
        monkeypatch.setattr(
            "sandbox_executor.flow.stages.review.run_git",
            lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=""),
        )
        monkeypatch.setattr("sandbox_executor.flow.stages.review.at_stage_boundary", lambda *_a, **_k: None)
        monkeypatch.setattr("sandbox_executor.flow.review.loop.run_review_loop", lambda *_a, **_k: loop_res)
        res = run_review_stage(ctx)

        assert res.status == StageStatus.FAILED
        assert res.error == TESTS_NOT_MEASURED_ERROR
        assert "reported failures" not in res.error

    def test_stage4_keeps_the_failure_message_for_measured_failures(self, tmp_path, monkeypatch: pytest.MonkeyPatch):
        ctx = self._ctx(tmp_path, {"head_sha": "stage3-head", "exit_code": 0, "test_pass_rate": 0.5})
        loop_res = {
            "consensus": {"approved": False, "status": "rejected"},
            "mergeability": {"is_dirty": False},
            "ci_checks": {"source": "local_tests", "all_passed": False},
            "tests_failed": True,
        }
        monkeypatch.setattr(
            "sandbox_executor.flow.stages.review.run_git",
            lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=""),
        )
        monkeypatch.setattr("sandbox_executor.flow.stages.review.at_stage_boundary", lambda *_a, **_k: None)
        monkeypatch.setattr("sandbox_executor.flow.review.loop.run_review_loop", lambda *_a, **_k: loop_res)
        res = run_review_stage(ctx)

        assert res.error == "Autonomous review consensus failed: test suite reported failures."

    @pytest.mark.parametrize(
        ("has_diff", "detail", "reason", "expected"),
        [
            (False, "no changes outside the ledgers", "empty_diff", "no changes outside the ledgers"),
            (None, "fetch failed: origin unreachable", "diff_unverified", "could not verify the execution diff"),
        ],
    )
    def test_guard_refusal_is_reported_as_its_own_reason_without_a_ci_wait(
        self, tmp_path, has_diff, detail, reason, expected
    ):
        """A refused PR runs no tests and triggers no CI, so Stage 4 neither waits nor blames the tests."""
        from sandbox_executor import flow as flow_module

        ctx = self._ctx(tmp_path, {"exit_code": 0, "test_pass_rate": None})
        github = FakeGitHub(standing_view=merge_view())
        sleeps: list[float] = []
        wait_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        real_wait = flow_module._wait_for_ci_registration

        def record_wait(*args: Any, **kwargs: Any) -> Any:
            wait_calls.append((args, kwargs))
            return real_wait(*args, **kwargs)

        with (
            pytest.MonkeyPatch.context() as mp,
            scoped_sleep_patch("sandbox_executor.flow.review.loop", sleeps.append),
        ):
            mp.setattr("shutil.which", lambda *_a, **_k: "/usr/bin/gh")
            mp.setattr(
                "sandbox_executor.flow.stages.review.run_git",
                lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=""),
            )
            mp.setattr("sandbox_executor.flow.stages.review.at_stage_boundary", lambda *_a, **_k: None)
            mp.setattr("sandbox_executor.flow.git_refs._execution_effective_diff", lambda *_a, **_k: (has_diff, detail))
            mp.setattr("sandbox_executor.flow.stages.review.GitHubAdapter", lambda *_a, **_k: github)
            mp.setattr(
                "sandbox_executor.flow.stage_conflicts.check_pr_mergeability", lambda *_a, **_k: {"is_dirty": False}
            )
            mp.setattr("sandbox_executor.flow.review.loop_finalize._resolve_review_commit", lambda *_a, **_k: "abc123")
            mp.setattr("sandbox_executor.flow.review.loop_runtime._wait_for_ci_registration", record_wait)
            res = run_review_stage(ctx)

        assert "open_or_update" not in github.methods()
        assert sleeps == []
        assert wait_calls == []
        assert res.status == StageStatus.FAILED
        assert res.error.startswith("Autonomous review halted: Refusing to create or update a PR for ")
        assert expected in res.error
        assert "reported failures" not in res.error
        assert res.error != TESTS_NOT_MEASURED_ERROR
        assert res.payload["pr"]["reason"] == reason
        summaries = [r for r in self._ledger_rows(tmp_path) if r.get("entry_type") == "summary"]
        if reason == "empty_diff":
            # The guard returns before any review iteration, so it writes no review rows.
            assert "ci_checks" not in github.methods()
            assert summaries == []
        else:
            # Fail closed, the refused PR is never reviewed, so only the halted summary row is written.
            assert "ci_checks" not in github.methods()
            assert len(summaries) == 1
            assert summaries[0]["status"] == "failed"
            assert "could not verify the execution diff" in summaries[0]["summary"]

    GREEN_EVIDENCE: ClassVar[list[Any]] = [
        pytest.param(
            {"head_sha": "stage3-head", "exit_code": 0, "test_pass_rate": 1.0}, None, id="stage3-pass-rate-1.0"
        ),
        pytest.param(
            {"exit_code": 0, "test_pass_rate": None},
            {"source": "github_cli", "all_passed": True, "total": 1, "passed": 1, "pending": 0},
            id="green-ci-on-existing-pr",
        ),
    ]

    def _refused_with_green_evidence(self, tmp_path, payload, ci, call):
        ctx = self._ctx(tmp_path, payload)
        github = FakeGitHub(standing_view=merge_view(), checks=checks_for(ci or self.LOCAL))
        with pytest.MonkeyPatch.context() as mp, scoped_sleep_patch("sandbox_executor.flow.review.loop"):
            mp.setattr("shutil.which", lambda *_a, **_k: "/usr/bin/gh")
            mp.setattr(
                "sandbox_executor.flow.stages.review.run_git",
                lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=""),
            )
            mp.setattr("sandbox_executor.flow.stages.review.at_stage_boundary", lambda *_a, **_k: None)
            mp.setattr(
                "sandbox_executor.flow.git_refs._execution_effective_diff", lambda *_a, **_k: (None, "fetch failed")
            )
            mp.setattr("sandbox_executor.flow.stages.review.GitHubAdapter", lambda *_a, **_k: github)
            mp.setattr("sandbox_executor.flow.review.loop.GitHubAdapter", lambda *_a, **_k: github)
            mp.setattr(
                "sandbox_executor.flow.stage_conflicts.check_pr_mergeability", lambda *_a, **_k: {"is_dirty": False}
            )
            mp.setattr("sandbox_executor.flow.review.loop_finalize._resolve_review_commit", lambda *_a, **_k: "abc123")
            mp.setattr("sandbox_executor.flow.review.loop_runtime._wait_for_ci_registration", lambda *_a, **_k: None)
            res = call(ctx)
        assert "open_or_update" not in github.methods()
        assert "post_review" not in github.methods()
        rows = self._ledger_rows(tmp_path)
        assert not [r for r in rows if str(r.get("action_id", "")).startswith(("ACT-REV", "ACT-POST"))]
        summaries = [r for r in rows if r.get("entry_type") == "summary"]
        assert len(summaries) == 1
        assert summaries[0]["status"] == "failed"
        assert "halted without consensus" in summaries[0]["summary"]
        assert "could not verify the execution diff" in summaries[0]["summary"]
        return res

    @pytest.mark.parametrize(("payload", "ci"), GREEN_EVIDENCE)
    def test_unverified_diff_never_approves_despite_green_evidence(self, tmp_path, payload, ci):
        """The loop fails closed on diff_unverified instead of returning approved plus the refusal."""
        res = self._refused_with_green_evidence(
            tmp_path, payload, ci, lambda ctx: run_review_loop(ctx, max_iterations=2, dry_run=False)
        )
        assert res["consensus"]["approved"] is False
        assert res["consensus"]["status"] == "failed"
        assert res["halted_for_human"] is False
        assert res["pr"]["reason"] == "diff_unverified"
        assert "could not verify the execution diff (fetch failed)" in res["error"]

    @pytest.mark.parametrize(("payload", "ci"), GREEN_EVIDENCE)
    def test_stage4_fails_on_unverified_diff_despite_green_evidence(self, tmp_path, payload, ci):
        """Stage 4 fails with the refusal's reason, so Stage 5 never calibrates a refused PR."""
        res = self._refused_with_green_evidence(tmp_path, payload, ci, run_review_stage)
        assert res.status == StageStatus.FAILED
        assert res.payload["halted_for_human"] is False
        assert res.error.startswith("Autonomous review halted: Refusing to create or update a PR for ")
        assert "could not verify the execution diff (fetch failed)" in res.error


class TestProbeCiChecks:
    """``probe_ci_checks`` reads ``gh pr checks`` through the injected adapter and falls back to local tests."""

    def test_checks_are_summarised_from_github(self):
        checks = [
            {"name": "unit", "bucket": "pass", "state": "SUCCESS"},
            {"name": "lint", "bucket": "fail", "state": "FAILURE"},
        ]
        github = FakeGitHub(checks=checks)
        res = probe_ci_checks("/repo", " 42 ", timeout=12.5, github=github)
        assert github.calls == [("ci_checks", ("42", 12.5))]
        assert (res["source"], res["total"], res["passed"], res["failed"], res["all_passed"]) == (
            "github_cli",
            2,
            1,
            1,
            False,
        )

    def test_default_timeout_is_thirty_seconds(self):
        github = FakeGitHub(checks=[{"name": "unit", "bucket": "pass", "state": "SUCCESS"}])
        probe_ci_checks("/repo", "feature/x", github=github)
        assert github.calls == [("ci_checks", ("feature/x", 30.0))]

    @pytest.mark.parametrize(
        "checks",
        [None, (0, "", ""), (0, "not json", ""), (0, json.dumps({"not": "a list"}), ""), spawn_failure()],
        ids=["no-checks", "empty", "invalid-json", "not-a-list", "could-not-run"],
    )
    def test_unusable_github_answers_fall_back_to_local_tests(self, checks):
        github = FakeGitHub(checks=checks)
        assert probe_ci_checks("/repo", "42", github=github)["source"] == "local_tests"
        assert github.methods() == ["ci_checks"]

    @pytest.mark.parametrize(("available", "target"), [(False, "42"), (True, "  ")])
    def test_missing_gh_or_target_never_asks_github(self, available, target):
        github = FakeGitHub(available=available, checks=[{"name": "unit", "bucket": "pass"}])
        assert probe_ci_checks("/repo", target, github=github)["source"] == "local_tests"
        assert github.calls == []


CODEQL_ONLY_CHECKS = [
    {"name": "CodeQL", "workflow": "", "bucket": "pass", "state": "SUCCESS"},
    {"name": "Analyze (python)", "workflow": "CodeQL", "bucket": "pass", "state": "SUCCESS"},
]
CORE_UNIT_CHECK = {"name": "unit", "workflow": "Test - Unit", "bucket": "pass", "state": "SUCCESS"}


class RegistrationClock:
    def __init__(self, *probes: list[dict[str, Any]]) -> None:
        self.now = 0.0
        self.probes = list(probes)
        self.probe_count = 0
        self.lines: list[str] = []

    def log(self, message: str) -> None:
        self.lines.append(message)

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def probe(self) -> dict[str, Any]:
        self.probe_count += 1
        checks = self.probes.pop(0) if len(self.probes) > 1 else self.probes[0]
        return summarise_ci_checks([dict(c) for c in checks])

    def wait(self, timeout: float) -> None:
        _wait_for_ci_registration(
            self,  # type: ignore[arg-type]
            "/repo",
            "42",
            {},
            timeout,
            10.0,
            clock=lambda: self.now,
            sleep=self.sleep,
            probe=self.probe,
        )


def test_registration_wait_polls_past_codeql_only_checks_until_core_checks_register():
    fake = RegistrationClock(CODEQL_ONLY_CHECKS, CODEQL_ONLY_CHECKS, [*CODEQL_ONLY_CHECKS, CORE_UNIT_CHECK])
    fake.wait(180.0)

    assert fake.probe_count == 3
    assert fake.lines.count("[Review Loop] CI checks registered.") == 1
    assert fake.lines[-1] == "[Review Loop] CI checks registered."
    assert fake.now == 20.0


def test_registration_wait_times_out_on_codeql_only_checks_without_reporting_registration():
    fake = RegistrationClock(CODEQL_ONLY_CHECKS)
    fake.wait(30.0)

    assert "[Review Loop] CI checks registered." not in fake.lines
    assert fake.lines[-1] == (
        "[Review Loop] Only code-scanning checks registered within 30s; core PR workflows did not."
    )
    assert fake.now == 30.0
