from collections.abc import Callable

import pytest
from sandbox_executor.flow.github.ci_policy import summarise_ci_checks
from sandbox_executor.flow.review import ci_noise_rerun, loop_iteration, loop_resolver_step

from tests.flow.github.fake_github import checks_for
from tests.review_fakes import (
    FakeEnsemble,
    clean_reviewer,
    install_fake_reviewers,
    objecting_reviewer,
    with_clean_peers,
)
from tests.review_loop_stubs import EXEC_TARGET, _ensemble_ctx, _LoopStubs

_CAUSE = "ci-unchanged-no-findings"
_NEW_HEAD = "f" * 40
_GREEN = {"all_passed": True, "passed": 1, "failed": 0, "pending": 0, "total": 1, "source": "github_cli"}


def _failing_checks(*names: str) -> dict:
    return summarise_ci_checks(
        [
            {
                "name": name,
                "bucket": "fail",
                "state": "FAILURE",
                "link": f"https://github.com/o/r/actions/runs/{n}/job/5",
            }
            for n, name in enumerate(names, start=11)
        ]
    )


def _test_step_failures(repo_dir, proxy_env):
    return lambda check: {
        "name": check["name"],
        "failed_steps": ["Run tests"],
        "duration_seconds": 1.0,
        "timing_gate": False,
    }


def _no_op_resolver(target, iteration, findings, action_ids, rejected_findings):
    return {"dispositions": [], "head_sha": target.head_sha, "pushed": False}


def _clean_round(size: int) -> list:
    return [clean_reviewer(i) for i in range(1, size + 1)]


class _Replay:
    def __init__(
        self,
        ci_for_iteration: Callable[[int], dict],
        resolver: Callable[..., dict] = _no_op_resolver,
        reviewers_for_iteration: Callable[[int, int], list] = lambda _, size: _clean_round(size),
    ):
        self.ci_for_iteration = ci_for_iteration
        self.resolver = resolver
        self.reviewers_for_iteration = reviewers_for_iteration
        self.ensemble = FakeEnsemble(self._review_round)
        self.stubs = _LoopStubs()

    @property
    def rounds(self) -> int:
        return len(self.ensemble.calls)

    def _review_round(self, size: int) -> list:
        self.stubs.github.checks = checks_for(self.ci_for_iteration(self.rounds))
        return self.reviewers_for_iteration(self.rounds, size)

    def run(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> dict:
        from sandbox_executor.flow import run_review_loop

        install_fake_reviewers(monkeypatch, self.ensemble)
        monkeypatch.setattr(loop_iteration, "reusable_approved_reviewers", lambda *_a: None)
        monkeypatch.setattr(ci_noise_rerun, "gh_detail_lookup", _test_step_failures)
        monkeypatch.setattr(loop_resolver_step, "gh_timing_seams", lambda r, p: (_test_step_failures(r, p), list))
        with self.stubs:
            return run_review_loop(
                _ensemble_ctx(tmp_path),
                target=EXEC_TARGET,
                max_iterations=25,
                ensemble_size=3,
                run_ensemble_fn=self.ensemble,
                run_resolver_fn=self.resolver,
                clock=lambda: 0.0,
                sleep=lambda _seconds: None,
            )


def test_three_unanimous_approvals_with_the_same_failing_checks_halt_after_iteration_3(tmp_path, monkeypatch):
    replay = _Replay(lambda _: _failing_checks("lint", "unit-tests"))
    res = replay.run(monkeypatch, tmp_path)
    assert res["total_iterations"] == 3
    assert res["consensus"]["approved"] is False
    assert _CAUSE in res["error"] and "lint" in res["error"] and "unit-tests" in res["error"]
    assert replay.rounds == 3


def _checks_changing_on_iteration_3(iteration: int) -> dict:
    return _failing_checks("lint", "unit-tests") if iteration < 3 else _failing_checks("lint", "e2e")


def _resolver_pushing_a_new_head_on_iteration_2(target, iteration, findings, action_ids, rejected_findings):
    if iteration != 2:
        return _no_op_resolver(target, iteration, findings, action_ids, rejected_findings)
    return {"dispositions": [], "head_sha": _NEW_HEAD, "pushed": True}


def _finding_on_iteration_2(iteration: int, size: int) -> list:
    return with_clean_peers([objecting_reviewer(1)], size) if iteration == 2 else _clean_round(size)


def _assert_rearmed_halt_at_iteration_5(replay: _Replay, res: dict) -> None:
    assert res["total_iterations"] == 5
    assert replay.rounds == 5
    assert _CAUSE in res["error"]


def test_a_changed_failing_set_resets_the_count(tmp_path, monkeypatch):
    replay = _Replay(_checks_changing_on_iteration_3)
    res = replay.run(monkeypatch, tmp_path)
    _assert_rearmed_halt_at_iteration_5(replay, res)
    assert "e2e" in res["error"] and "unit-tests" not in res["error"]


def test_a_new_head_resets_the_count(tmp_path, monkeypatch):
    replay = _Replay(
        lambda _: _failing_checks("lint", "unit-tests"), resolver=_resolver_pushing_a_new_head_on_iteration_2
    )
    res = replay.run(monkeypatch, tmp_path)
    _assert_rearmed_halt_at_iteration_5(replay, res)


def _reject_reviewer_findings_resolver(target, iteration, findings, action_ids, rejected_findings):
    dispositions = [
        {
            "id": finding.id,
            "severity": finding.severity,
            "path": finding.path,
            "line": finding.line,
            "summary": finding.summary,
            "disposition": "rejected",
            "rejection_reason": "inaccurate",
            "evidence": f"{finding.path}:{finding.line or 1} does not show this defect",
        }
        for finding in findings
        if not finding.id.startswith("FIND-CI-")
    ]
    return {"dispositions": dispositions, "head_sha": target.head_sha, "pushed": False}


def test_a_reviewer_finding_resets_the_count(tmp_path, monkeypatch):
    replay = _Replay(
        lambda _: _failing_checks("lint", "unit-tests"),
        resolver=_reject_reviewer_findings_resolver,
        reviewers_for_iteration=_finding_on_iteration_2,
    )
    res = replay.run(monkeypatch, tmp_path)
    _assert_rearmed_halt_at_iteration_5(replay, res)


def test_green_ci_with_approval_is_unaffected(tmp_path, monkeypatch):
    replay = _Replay(lambda _: _GREEN)
    res = replay.run(monkeypatch, tmp_path)
    assert res["consensus"]["approved"] is True
    assert res["total_iterations"] == 1
    assert _CAUSE not in str(res.get("error") or "")
