import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from sandbox_executor.entrypoint.review_loop import (
    main as review_loop_main,
)
from sandbox_executor.flow.github.adapter_runner import GhResult

from tests.flow.github.fake_github import (
    checks_for,
    ci_checks_payload,
    merge_view,
    spawn_failure,
)
from tests.flow.lookup_patch import patch_lookup_sites
from tests.review_fakes import install_fake_reviewers
from tests.review_loop_stubs import (
    _GREEN_CI,
    EXEC_TARGET,
    _ensemble_ctx,
    _green_patches,
    _loop_ctx,
    _LoopStubs,
    _posts,
    _rows,
)
from tests.test_review_loop import (
    _ledger_rows,
    _loop,
    _prepared,
)


# why: mirrors the sandbox setup in tests/test_review_loop.py so both suites exercise the same entry conditions
@pytest.fixture(autouse=True)
def _sandboxed_clean_reviewers(monkeypatch):
    install_fake_reviewers(monkeypatch)


@pytest.mark.parametrize(
    "failure",
    [GhResult(True, 1, "", "HTTP 502"), spawn_failure("HTTP 502")],
    ids=["returned-failure", "raised"],
)
def test_failed_post_makes_the_loop_non_approved(tmp_path, failure):
    from sandbox_executor.flow import run_review_loop

    stack, _verify, github = _green_patches(failure=failure)
    with stack:
        res = run_review_loop(_loop_ctx(tmp_path), target="feature/x", auto_pr=False, max_iterations=1)

    assert len(_posts(github)) == 1
    assert res["consensus"]["approved"] is False
    assert res["consensus"]["status"] == "post_failed"
    assert res["consensus"]["score"] == 0.0
    assert res["halted_for_human"] is False
    assert "HTTP 502" in res["error"]
    rows = _ledger_rows(tmp_path)
    posts = [r for r in rows if str(r.get("action_id", "")).startswith("ACT-POST")]
    assert len(posts) == 1
    assert posts[0]["outcome"] == "failure"
    summary = next(r for r in rows if r.get("entry_type") == "summary")
    assert summary["status"] == "failed"
    assert "consensus post failed" in summary["summary"]


def test_failed_post_makes_the_cli_exit_one(tmp_path, capsys):
    import argparse

    from sandbox_executor.flow import run_review_loop_cli

    args = argparse.Namespace(
        repo_dir=str(tmp_path), target="feature/x", auto_pr=False, dry_run=False, json=False, max_iterations=1
    )
    (tmp_path / "holon-knowledge" / "ledger").mkdir(parents=True)
    # why: measured CI, so the post is attempted
    stack, _verify, _github = _green_patches(ci=_GREEN_CI, failure=GhResult(True, 1, "", "HTTP 502"))
    with stack:
        code = run_review_loop_cli(args)

    assert code == 1
    out = capsys.readouterr().out
    assert "POST_FAILED" in out
    assert "Reason:" in out and "HTTP 502" in out


def test_dry_run_is_never_approved(tmp_path):
    from sandbox_executor.flow import run_review_loop

    stack, verify, github = _green_patches()
    with stack:
        res = run_review_loop(_loop_ctx(tmp_path, dry_run=True), target="feature/x", dry_run=True, max_iterations=1)

    verify.assert_not_called()
    assert _posts(github) == []
    assert res["consensus"]["approved"] is False
    assert res["consensus"]["status"] == "not_measured"


_GH_GREEN_ANSWERS = {
    ("pr", "checks"): json.dumps(ci_checks_payload(passed=1)),
    ("pr", "view"): json.dumps(merge_view()),
}


def test_approved_loop_never_merges(tmp_path, gh_write_guard):
    from sandbox_executor.flow import run_review_loop
    from sandbox_executor.review_target import DiffVerdict

    real_run = subprocess.run
    gh_calls: list[list[str]] = []

    def _recording_run(argv, *args, **kwargs):
        if isinstance(argv, list) and argv and argv[0] == "gh":
            gh_calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, stdout=_GH_GREEN_ANSWERS.get(tuple(argv[1:3]), ""), stderr="")
        return real_run(argv, *args, **kwargs)

    with (
        patch("sandbox_executor.review_target.verify_review_diff", return_value=(DiffVerdict.VERIFIED, "ok")),
        patch("shutil.which", return_value="/usr/bin/gh"),
        patch("sandbox_executor.flow.review.loop._resolve_review_commit", return_value="abc123"),
        patch("sandbox_executor.flow.github.adapter.subprocess.run", side_effect=_recording_run),
    ):
        res = run_review_loop(_loop_ctx(tmp_path), target="feature/x", max_iterations=1)

    assert res["consensus"]["approved"] is True
    assert gh_calls, "the posting path issued no gh command"
    for argv in gh_calls:
        assert "merge" not in argv[:3], argv
        assert "--auto" not in argv, argv
    assert gh_write_guard == []


@pytest.mark.parametrize(("mounted", "expected_fetch"), [(True, False), (False, True)])
def test_reviewed_commit_lookup_fetches_only_outside_a_mounted_container(tmp_path, mounted, expected_fetch):
    # why: a mounted container has no ssh, so only the host fetches the reviewed commit
    from sandbox_executor.flow import run_review_loop
    from sandbox_executor.review_target import DiffVerdict

    with (
        patch("sandbox_executor.review_target.verify_review_diff", return_value=(DiffVerdict.VERIFIED, "ok")),
        patch("shutil.which", return_value="/usr/bin/gh"),
        patch("sandbox_executor.flow.review.loop.workspace_mounted", return_value=mounted),
        patch("sandbox_executor.flow.review.loop._resolve_reviewed_target", return_value=(None, None)),
        patch("sandbox_executor.flow.review.loop._resolve_review_commit", return_value="abc123") as resolve,
        patch(
            "sandbox_executor.flow.github.adapter.subprocess.run",
            return_value=MagicMock(returncode=0, stdout=""),
        ),
    ):
        run_review_loop(_loop_ctx(tmp_path), target="feature/x", max_iterations=1)

    assert resolve.call_args.kwargs["fetch"] is expected_fetch


def test_mergeability_probe_is_bounded_by_a_subprocess_timeout(tmp_path):
    from sandbox_executor.flow import check_pr_mergeability

    seen: list[dict] = []

    def _timing_out(argv, *args, **kwargs):
        if argv[0] == "gh":
            seen.append(kwargs)
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="")

    with (
        patch("sandbox_executor.flow.github.adapter.shutil.which", return_value="/usr/bin/gh"),
        patch("sandbox_executor.flow.github.adapter.subprocess.run", side_effect=_timing_out),
        patch("sandbox_executor.flow.github.pr.run_git", return_value=MagicMock(returncode=1, stdout="", stderr="")),
    ):
        res = check_pr_mergeability(str(tmp_path), "feature/x", "main")

    assert len(seen) == 1
    assert seen[0]["timeout"] == 60
    assert res["source"] != "github_cli"


def _reviewer_rows(tmp_path: Path) -> list[dict]:
    return [r for r in _rows(tmp_path, "ACT-REV") if "review_reviewer_index" in r]


def _cli(tmp_path: Path, ensemble, **stub_kwargs) -> int:
    import argparse

    from sandbox_executor.flow import run_review_loop_cli

    _ensemble_ctx(tmp_path)
    args = argparse.Namespace(
        target_worktree=str(tmp_path),
        target=EXEC_TARGET,
        max_iterations=5,
        ensemble_size=3,
        auto_pr=False,
        dry_run=False,
        json=False,
        agent="fake-agent",
        model="fake-model",
    )
    with _LoopStubs(**stub_kwargs), patch("sandbox_executor.flow.review.loop.run_ensemble", ensemble):
        return run_review_loop_cli(args)


def test_three_clean_reviewers_with_mergeable_pr_and_green_ci_approve(tmp_path):
    from tests.review_fakes import FakeEnsemble

    ensemble = FakeEnsemble()
    res, post, _ = _loop(tmp_path, ensemble)

    assert res["consensus"]["approved"] is True
    assert res["consensus"]["status"] == "approved"
    assert res["ensemble_verdict"] == "APPROVED"
    assert [call["size"] for call in ensemble.calls] == [3]
    assert (ensemble.calls[0]["agent"], ensemble.calls[0]["model"]) == ("fake-agent", "fake-model")
    rows = _reviewer_rows(tmp_path)
    assert [r["review_reviewer_index"] for r in rows] == [1, 2, 3]
    assert {(r["review_status"], r["review_verdict"], r["outcome"]) for r in rows} == {
        ("COMPLETED", "APPROVED", "success")
    }
    assert rows[0]["review_counts"] == {"critical": 0, "important": 0, "nit": 0}
    assert not _rows(tmp_path, "ACT-FIND")
    assert not _rows(tmp_path, "ACT-RES")
    ((_target, flag, body),) = _posts(post)
    assert flag == "--approve"
    assert [n for n in (1, 2, 3, 4) if f"**Reviewer {n}**" in body] == [1, 2, 3]


def test_stage4_action_event_rewrite_propagates_instead_of_warning(tmp_path):
    from sandbox_executor.ledger import LedgerRewriteError

    from tests.review_fakes import FakeEnsemble

    rewrite = LedgerRewriteError("executions.jsonl was rewritten, not appended")
    with (
        patch("sandbox_executor.flow.review.loop.append_action_event", side_effect=rewrite),
        patch_lookup_sites(
            "sandbox_executor.flow.review.loop._warn_ledger_failure",
            "sandbox_executor.flow.stages.calibrate._warn_ledger_failure",
        ) as warn,
        pytest.raises(LedgerRewriteError),
    ):
        _loop(tmp_path, FakeEnsemble())
    warn.assert_not_called()


def test_report_names_the_commit_the_reviewers_saw_even_when_the_branch_moves(tmp_path):
    from tests.review_fakes import FAKE_HEAD_SHA, FakeEnsemble

    # why: _LoopStubs makes the late branch lookup return abc1234, as if the head moved after the reviewers ran
    res, post, _ = _loop(tmp_path, FakeEnsemble())

    assert res["consensus"]["approved"] is True
    ((_target, _flag, body),) = _posts(post)
    assert f"at `{FAKE_HEAD_SHA[:8]}`" in body and "`abc1234`" not in body


def test_cli_exits_zero_only_for_the_clean_ensemble(tmp_path, capsys):
    from tests.review_fakes import FakeEnsemble

    assert _cli(tmp_path, FakeEnsemble()) == 0
    out = capsys.readouterr().out
    assert "Ensemble       : APPROVED" in out
    assert "Reviewer 1: fake-agent / fake-model: APPROVED (critical 0, important 0, nit 0)" in out


def _blocking_cases():
    from sandbox_executor.review_ensemble import ReviewerVerdict

    from tests.review_fakes import clean_reviewer, failed_reviewer, objecting_reviewer

    return {
        "zero-reviewers": [],
        "failed-reviewer": [clean_reviewer(1), failed_reviewer(2), clean_reviewer(3)],
        "unparseable-reviewer": [
            clean_reviewer(1),
            clean_reviewer(2),
            failed_reviewer(3, "invalid review trailer: the closing marker is not the last line"),
        ],
        "changes-requested": [clean_reviewer(1), objecting_reviewer(2, "important"), clean_reviewer(3)],
        "approved-with-a-nit": [
            clean_reviewer(1),
            clean_reviewer(2),
            objecting_reviewer(3, "nit", verdict=ReviewerVerdict.APPROVED),
        ],
    }


@pytest.mark.parametrize(
    "case", ["zero-reviewers", "failed-reviewer", "unparseable-reviewer", "changes-requested", "approved-with-a-nit"]
)
def test_any_blocking_reviewer_outcome_stops_after_one_iteration_and_records_rows(tmp_path, case):
    from tests.review_fakes import FakeEnsemble

    results = _blocking_cases()[case]
    ensemble = FakeEnsemble(results)
    res, post, _ = _loop(tmp_path, ensemble, budget=1)

    assert res["consensus"]["approved"] is False
    assert res["ensemble_verdict"] in ("FAILED", "CHANGES_REQUESTED")
    assert res["total_iterations"] == 1
    assert len(ensemble.calls) == 1
    rows = _reviewer_rows(tmp_path)
    assert [r["review_reviewer_index"] for r in rows] == [r.index for r in results]
    findings = [r for r in _rows(tmp_path, "ACT-FIND") if "review_reviewer_index" in r]
    assert len(findings) == sum(len(r.findings) for r in results)
    for row in findings:
        assert row["review_file"] == "src/app.py"
        assert row["review_line"] == 12
        assert row["outcome"] == "failure"
    failed_rows = [r for r in rows if r["review_status"] == "FAILED"]
    assert all(r["review_verdict"] is None and r["error_context"] for r in failed_rows)
    assert not _rows(tmp_path, "ACT-RES")
    # why: at the cap only a terminal verdict posts
    posted = case in ("changes-requested", "approved-with-a-nit")
    assert bool(_posts(post)) is posted is bool(_rows(tmp_path, "ACT-POST"))


@pytest.mark.parametrize(
    "case", ["zero-reviewers", "failed-reviewer", "unparseable-reviewer", "changes-requested", "approved-with-a-nit"]
)
def test_cli_exits_one_for_every_blocking_reviewer_outcome(tmp_path, case):
    from tests.review_fakes import FakeEnsemble

    assert _cli(tmp_path, FakeEnsemble(_blocking_cases()[case])) == 1
    assert _rows(tmp_path, "ACT-REV")


def test_changes_requested_maps_to_its_own_status_and_carries_reviewer_summaries(tmp_path):
    from tests.review_fakes import FakeEnsemble, clean_reviewer, objecting_reviewer

    res, post, _ = _loop(
        tmp_path, FakeEnsemble([clean_reviewer(1), objecting_reviewer(2, "critical")]), size=2, budget=1
    )

    assert res["consensus"]["status"] == "changes_requested"
    assert res["severity"] == "critical"
    assert "FIND-R2-001-01" in res["findings"]
    assert res["reviewers"][1]["verdict"] == "CHANGES_REQUESTED"
    assert "report_text" not in json.dumps(res)
    ((_target, flag, body),) = _posts(post)
    assert flag == "--comment"
    assert "**Ensemble Consensus Verdict**: `CHANGES_REQUESTED`" in body


@pytest.mark.parametrize(
    ("merge", "ci"),
    [
        ({"is_dirty": True, "merge_state_status": "DIRTY", "mergeable": "CONFLICTING"}, None),
        (None, {**_GREEN_CI, "all_passed": False, "passed": 0, "failed": 1}),
        (None, {"source": "github_cli", "total": 0}),
    ],
    ids=["dirty", "ci-failing", "ci-unknown"],
)
def test_clean_reviewers_never_approve_without_a_mergeable_pr_and_green_ci(tmp_path, merge, ci):
    from tests.review_fakes import FakeEnsemble

    res, _, _ = _loop(tmp_path, FakeEnsemble(), merge=merge, ci=ci)

    assert res["consensus"]["approved"] is False
    assert res["ensemble_verdict"] == "CHANGES_REQUESTED"
    assert res["total_iterations"] == 1


def test_host_run_dispatches_review_loop_container_when_unsandboxed(tmp_path, monkeypatch):
    from sandbox_executor.flow import run_review_loop
    from sandbox_executor.review_ensemble import (
        ConsensusVerdict,
        ParsedTrailer,
        ReviewCounts,
        ReviewerResult,
        ReviewerVerdict,
        serialize_review_outcome,
    )

    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)

    def fake_dispatch(role, runner, model, args, **kwargs):
        assert role == "review-loop"
        assert "--result-file=/tmp/review_result.json" in args
        result_file = kwargs.get("result_file")
        assert result_file is not None
        p1 = ParsedTrailer(ReviewerVerdict.APPROVED, ReviewCounts(), ())
        r1 = ReviewerResult.completed(1, "fake-agent", "fake-model", "r1.md", "", p1)
        r2 = ReviewerResult.completed(2, "fake-agent", "fake-model", "r2.md", "", p1)
        r3 = ReviewerResult.completed(3, "fake-agent", "fake-model", "r3.md", "", p1)
        payload = serialize_review_outcome([r1, r2, r3], ConsensusVerdict.APPROVED)
        with open(result_file, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        return 0

    ctx = _ensemble_ctx(tmp_path, dispatcher=fake_dispatch)
    ensemble = MagicMock(side_effect=AssertionError("a reviewer turn ran on the host"))
    with (
        _LoopStubs() as stubs,
        patch("sandbox_executor.flow.review.loop.run_ensemble", ensemble),
    ):
        res = run_review_loop(ctx, target=EXEC_TARGET, max_iterations=1)

    assert res["consensus"]["status"] == "approved"
    assert res["consensus"]["approved"] is True
    assert res["total_iterations"] == 1
    ensemble.assert_not_called()
    assert len(stubs.posts()) == 1
    assert len(_rows(tmp_path, "ACT-REV")) >= 3
    assert len(_rows(tmp_path, "ACT-POST")) == 1


def test_stage4_on_the_host_fails_closed_when_container_dispatch_fails(tmp_path, monkeypatch):
    from sandbox_executor.flow import StageStatus, run_review_stage

    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)
    dispatcher = MagicMock(return_value=1)
    ensemble = MagicMock(side_effect=AssertionError("a reviewer turn ran on the host"))
    ctx = _ensemble_ctx(tmp_path, plan_branch="I-100-intent/P-200-plan/_", dispatcher=dispatcher)
    with (
        _LoopStubs() as stubs,
        patch("sandbox_executor.flow.stages.review.GitHubAdapter", return_value=stubs.github),
        patch("sandbox_executor.flow.review.loop.run_ensemble", ensemble),
        patch("sandbox_executor.flow.stages.review._checkout_execution_branch", return_value=None),
        patch("sandbox_executor.flow.stages.review.at_stage_boundary", return_value=None),
        patch(
            "sandbox_executor.flow.stages.review.run_git", return_value=MagicMock(returncode=1, stdout="", stderr="")
        ),
    ):
        result = run_review_stage(ctx)

    assert result.status is StageStatus.FAILED
    assert "Reviewer ensemble container dispatch exited with code 1" in (result.error or "")
    dispatcher.assert_called_once()
    assert dispatcher.call_args[0][0] == "review-loop"
    ensemble.assert_not_called()
    assert stubs.posts() == []


def test_stage4_threads_the_flow_ensemble_size_and_reports_reviewer_objections(tmp_path):
    from sandbox_executor.flow import StageStatus, run_review_stage

    from tests.review_fakes import FakeEnsemble, objecting_reviewer

    ensemble = FakeEnsemble(lambda size: [objecting_reviewer(i) for i in range(1, size + 1)])
    ctx = _ensemble_ctx(tmp_path, review_ensemble_size=2)
    with (
        _LoopStubs(),
        patch("sandbox_executor.flow.review.loop.run_ensemble", ensemble),
        patch("sandbox_executor.flow.stages.review._checkout_execution_branch", return_value=None),
        patch("sandbox_executor.flow.stages.review.at_stage_boundary", return_value=None),
    ):
        result = run_review_stage(ctx)

    assert [call["size"] for call in ensemble.calls] == [2]
    assert result.status is StageStatus.FAILED
    assert "requested changes" in (result.error or "")
    assert "no automatic resolver" in (result.error or "")


def test_stage4_reports_an_incomplete_ensemble_rather_than_failed_tests(tmp_path):
    from sandbox_executor.flow import StageStatus, run_review_stage

    from tests.review_fakes import FakeEnsemble, clean_reviewer, failed_reviewer

    ensemble = FakeEnsemble([clean_reviewer(1), failed_reviewer(2, "runner exited token=ghp_" + "a" * 36)])
    ctx = _ensemble_ctx(tmp_path, review_ensemble_size=2)
    with (
        _LoopStubs(),
        patch("sandbox_executor.flow.review.loop.run_ensemble", ensemble),
        patch("sandbox_executor.flow.stages.review._checkout_execution_branch", return_value=None),
        patch("sandbox_executor.flow.stages.review.at_stage_boundary", return_value=None),
    ):
        result = run_review_stage(ctx)

    error = result.error or ""
    assert result.status is StageStatus.FAILED
    assert "the reviewer ensemble did not complete" in error
    assert "Reviewer 1: fake-agent / fake-model: APPROVED" in error
    assert "Reviewer 2: fake-agent / fake-model: FAILED (runner exited" in error
    assert "ghp_" + "a" * 36 not in error
    assert "test suite reported failures" not in error


def test_unresolvable_target_fails_closed_without_reviewers_or_post(tmp_path, monkeypatch):

    monkeypatch.setattr(
        "sandbox_executor.flow.review.loop._resolve_reviewed_target", lambda repo, target: (None, "Could not resolve x")
    )
    ensemble = MagicMock()
    res, post, _ = _loop(tmp_path, ensemble)

    assert res["consensus"]["status"] == "failed"
    assert res["error"] == "Could not resolve x"
    ensemble.assert_not_called()
    assert _posts(post) == []


def test_a_failing_diff_fails_the_iteration_and_posts_nothing(tmp_path, monkeypatch):

    def _broken(*_args, **_kwargs):
        raise RuntimeError("git diff exited 128")

    monkeypatch.setattr("sandbox_executor.flow.review.ensemble.build_review_request", _broken)
    ensemble = MagicMock()
    res, post, _ = _loop(tmp_path, ensemble)

    assert res["consensus"]["status"] == "failed"
    assert res["ensemble_verdict"] == "FAILED"
    assert "git diff exited 128" in res["error"]
    assert res["total_iterations"] == 1
    ensemble.assert_not_called()
    assert _posts(post) == []
    assert not _rows(tmp_path, "ACT-POST")


def test_dry_run_never_dispatches_reviewers(tmp_path):
    ensemble = MagicMock()
    res, post, _ = _loop(tmp_path, ensemble, dry_run=True)

    assert res["consensus"]["approved"] is False
    assert res["consensus"]["status"] == "not_measured"
    ensemble.assert_not_called()
    assert _posts(post) == []


def test_entrypoint_exits_one_when_the_consensus_lacks_an_approved_ensemble_verdict(tmp_path):
    (tmp_path / "holon-knowledge" / "ledger").mkdir(parents=True)
    loop_result = {"target": "I-100-test", "consensus": {"approved": True, "iterations": 1}}
    with (
        patch.object(sys, "argv", ["review_loop", "I-100-test", f"--target-worktree={tmp_path}"]),
        patch("sandbox_executor.entrypoint.review_loop.check_and_resolve_stage_conflicts"),
        patch("sandbox_executor.entrypoint.review_loop.run_review_loop", return_value=loop_result),
        patch("sandbox_executor.entrypoint.review_loop.run_cmd"),
        _prepared("I-100-test"),
        pytest.raises(SystemExit) as exc_info,
    ):
        review_loop_main()
    assert exc_info.value.code == 1


def test_build_review_request_diffs_base_to_head_without_metadata_paths(tmp_path):
    from sandbox_executor.review_ensemble import build_review_request
    from sandbox_executor.review_target import ReviewTarget

    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True).stdout.strip()

    git("init", "-q", "-b", "main")
    (tmp_path / "README.md").write_text("base\n")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    git("checkout", "-q", "-b", "feature")
    (tmp_path / "src.py").write_text("print('changed')\n")
    (tmp_path / "plans").mkdir()
    (tmp_path / "plans" / "P-1.md").write_text("plan\n")
    git("add", "-A")
    git("commit", "-q", "-m", "change")
    head = git("rev-parse", "HEAD")

    target = ReviewTarget(raw="feature", head_branch="feature", head_sha=head, title="Real title", body="Real body")
    request = build_review_request(target, "main", 2, "fallback title", "fallback body", str(tmp_path))

    assert request.head_sha == head
    assert request.iteration == 2
    assert (request.pr_title, request.pr_body) == ("Real title", "Real body")
    assert "src.py" in request.diff_text
    assert "plans/P-1.md" not in request.diff_text
    with pytest.raises(RuntimeError):
        build_review_request(target, "no-such-base", 1, "", "", str(tmp_path))
    with pytest.raises(RuntimeError):
        build_review_request(ReviewTarget("x", "x", ""), "main", 1, "", "", str(tmp_path))


def test_ensemble_size_help_text_and_validation(capsys):
    from sandbox_executor.cli import main
    from sandbox_executor.review_ensemble import ENSEMBLE_SIZE_HELP

    assert ENSEMBLE_SIZE_HELP == (
        "Number of independent reviewer agent turns per iteration; approval needs every reviewer to approve with "
        "zero findings (default: 3)"
    )
    for command in ("review-loop", "flow"):
        with patch.object(sys, "argv", ["holon", command, "--help"]), pytest.raises(SystemExit):
            main()
        assert ENSEMBLE_SIZE_HELP in " ".join(capsys.readouterr().out.split())
    with patch.object(sys, "argv", ["holon", "flow", "--ensemble-size", "0"]), pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 1
    assert "--ensemble-size must be at least 1" in capsys.readouterr().err


def test_review_findings_with_pending_ci_bypasses_wait_and_omits_find_ci(tmp_path):
    from sandbox_executor.flow import run_review_loop

    from tests.review_fakes import FakeEnsemble, objecting_reviewer

    mock_sleep = MagicMock()
    resolver_calls = []

    def fake_resolver(target, iteration, findings, action_ids, rejected_findings):
        resolver_calls.append({"findings": findings, "iteration": iteration})
        return {"dispositions": [], "head_sha": target.head_sha, "pushed": False}

    pending_ci = {
        "source": "github_cli",
        "pending": 1,
        "failed": 0,
        "passed": 0,
        "total": 1,
        "all_passed": False,
    }
    ctx = _ensemble_ctx(tmp_path)
    with _LoopStubs(ci=pending_ci):
        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=1,
            ensemble_size=1,
            run_ensemble_fn=FakeEnsemble([objecting_reviewer(1)]),
            run_resolver_fn=fake_resolver,
            sleep=mock_sleep,
        )

    mock_sleep.assert_not_called()
    assert len(resolver_calls) == 1
    passed_finding_ids = [f.id for f in resolver_calls[0]["findings"]]
    assert not any("FIND-CI" in fid for fid in passed_finding_ids)
    assert not any("FIND-CI" in fid for fid in res["findings"])


def test_review_findings_with_failed_ci_includes_find_ci(tmp_path):
    from sandbox_executor.flow import run_review_loop

    from tests.review_fakes import FakeEnsemble, objecting_reviewer

    resolver_calls = []

    def fake_resolver(target, iteration, findings, action_ids, rejected_findings):
        resolver_calls.append({"findings": findings, "iteration": iteration})
        return {"dispositions": [], "head_sha": target.head_sha, "pushed": False}

    failed_ci = {
        "source": "github_cli",
        "pending": 0,
        "failed": 1,
        "passed": 0,
        "total": 1,
        "all_passed": False,
    }
    ctx = _ensemble_ctx(tmp_path)
    with _LoopStubs(ci=failed_ci):
        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=1,
            ensemble_size=1,
            run_ensemble_fn=FakeEnsemble([objecting_reviewer(1)]),
            run_resolver_fn=fake_resolver,
        )

    assert len(resolver_calls) == 1
    passed_finding_ids = [f.id for f in resolver_calls[0]["findings"]]
    assert "FIND-CI-001" in passed_finding_ids
    assert "FIND-CI-001" in res["findings"]


def test_clean_review_with_pending_ci_waits_for_settlement_and_approves_when_green(tmp_path):
    from sandbox_executor.flow import run_review_loop

    from tests.review_fakes import FakeEnsemble

    mock_sleep = MagicMock()
    ci_sequence = [
        {"source": "github_cli", "pending": 1, "failed": 0, "passed": 0, "all_passed": False, "total": 1},
        {"source": "github_cli", "pending": 0, "failed": 0, "passed": 1, "all_passed": True, "total": 1},
    ]
    ctx = _ensemble_ctx(tmp_path)
    with _LoopStubs() as stubs:
        # why: the first read is the CI registration wait's (Stage 3 recorded no head), then the gate's probes
        stubs.github.checks_sequence = [checks_for(status) for status in ci_sequence[:1] + ci_sequence]
        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=1,
            ensemble_size=3,
            run_ensemble_fn=FakeEnsemble(),
            sleep=mock_sleep,
        )

    assert mock_sleep.called
    assert res["consensus"]["approved"] is True
    assert res["consensus"]["status"] == "approved"
    assert res["ensemble_verdict"] == "APPROVED"
    assert res["ci_checks"]["all_passed"] is True


def test_clean_review_with_pending_ci_dispatches_resolver_when_ci_fails(tmp_path):
    from sandbox_executor.flow import run_review_loop

    from tests.review_fakes import FakeEnsemble, clean_reviewer

    resolver_calls = []

    def fake_resolver(target, iteration, findings, action_ids, rejected_findings):
        resolver_calls.append({"findings": findings, "iteration": iteration})
        return {"dispositions": [], "head_sha": target.head_sha, "pushed": False}

    ci_sequence = [
        {"source": "github_cli", "pending": 1, "failed": 0, "passed": 0, "all_passed": False, "total": 1},
        {"source": "github_cli", "pending": 0, "failed": 1, "passed": 0, "all_passed": False, "total": 1},
    ]
    ctx = _ensemble_ctx(tmp_path)
    with _LoopStubs() as stubs:
        # why: the first read is the CI registration wait's (Stage 3 recorded no head), then the gate's probes
        stubs.github.checks_sequence = [checks_for(status) for status in ci_sequence[:1] + ci_sequence]
        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=1,
            ensemble_size=1,
            run_ensemble_fn=FakeEnsemble([clean_reviewer(1)]),
            run_resolver_fn=fake_resolver,
            sleep=MagicMock(),
        )

    assert res["consensus"]["approved"] is False
    assert len(resolver_calls) == 1
    passed_finding_ids = [f.id for f in resolver_calls[0]["findings"]]
    assert "FIND-CI-001" in passed_finding_ids
    assert "FIND-CI-001" in res["findings"]


def test_review_approved_with_failed_ci_dispatches_resolver_with_finding_ci(tmp_path):
    from sandbox_executor.flow import run_review_loop

    from tests.review_fakes import FakeEnsemble, clean_reviewer

    resolver_calls = []

    def fake_resolver(target, iteration, findings, action_ids, rejected_findings):
        resolver_calls.append({"findings": findings, "iteration": iteration})
        return {"dispositions": [], "head_sha": target.head_sha, "pushed": False}

    failed_ci = {
        "source": "github_cli",
        "pending": 0,
        "failed": 1,
        "passed": 0,
        "total": 1,
        "all_passed": False,
        "checks": [{"name": "lint", "bucket": "fail", "state": "FAILURE"}],
    }
    ctx = _ensemble_ctx(tmp_path)
    with _LoopStubs(ci=failed_ci):
        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=1,
            ensemble_size=1,
            run_ensemble_fn=FakeEnsemble([clean_reviewer(1)]),
            run_resolver_fn=fake_resolver,
        )

    assert len(resolver_calls) == 1
    passed_findings = resolver_calls[0]["findings"]
    finding_ci = next((f for f in passed_findings if f.id == "FIND-CI-001"), None)
    assert finding_ci is not None
    assert "lint" in finding_ci.summary
    assert "linters" in finding_ci.recommendation and "tests" in finding_ci.recommendation
    assert "commit" in finding_ci.recommendation
    assert "FIND-CI-001" in res["findings"]
