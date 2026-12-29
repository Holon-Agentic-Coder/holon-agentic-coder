import argparse
import json
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from sandbox_executor.agent_runner import get_runner
from sandbox_executor.entrypoint import review_loop as review_loop_ep
from sandbox_executor.entrypoint import review_loop_resolver
from sandbox_executor.entrypoint.review_loop import _run_resolver_mode
from sandbox_executor.entrypoint.review_loop_resolver import _run_resolver_agent
from sandbox_executor.entrypoint.test_run_entries import RESOLVER_PRE_PUSH_RUNS
from sandbox_executor.out_of_touch_set_evidence import CONTRADICTING_TEST_PROOF_FILE
from sandbox_executor.turns import TurnResult

from tests.flow.github.fake_github import checks_for
from tests.review_fakes import install_fake_reviewers
from tests.review_loop_stubs import (
    EXEC_TARGET,
    _ensemble_ctx,
    _LoopStubs,
    _rows,
)
from tests.test_review_loop import (
    _real_git,
    _seed_local_remote,
)


@pytest.fixture(autouse=True)
def _no_leaked_pre_push_runs() -> Iterator[None]:
    RESOLVER_PRE_PUSH_RUNS.clear()
    yield
    RESOLVER_PRE_PUSH_RUNS.clear()


pytestmark = pytest.mark.usefixtures("sandboxed_clean_reviewers")


def test_review_with_findings_dispatches_injected_resolver(tmp_path):
    from sandbox_executor.flow import run_review_loop

    from tests.review_fakes import FakeEnsemble, objecting_reviewer, with_clean_peers

    resolver_invocations: list[dict] = []

    def fake_resolver(target, iteration, findings, action_ids, rejected_findings):
        resolver_invocations.append(
            {
                "target": target,
                "iteration": iteration,
                "findings": findings,
                "action_ids": action_ids,
            }
        )
        return {
            "dispositions": [
                {
                    "id": f.id,
                    "severity": f.severity,
                    "path": f.path,
                    "line": f.line,
                    "summary": f.summary,
                    "disposition": "applied",
                }
                for f in findings
            ],
            "head_sha": "new_sha_rev1",
            "pushed": True,
        }

    calls = 0

    def dynamic_ensemble(size):
        nonlocal calls
        calls += 1
        if calls == 1:
            return with_clean_peers([objecting_reviewer(1)])
        return with_clean_peers([])

    ctx = _ensemble_ctx(tmp_path)
    with _LoopStubs():
        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=2,
            ensemble_size=3,
            run_ensemble_fn=FakeEnsemble(dynamic_ensemble),
            run_resolver_fn=fake_resolver,
        )

    assert len(resolver_invocations) == 1
    assert resolver_invocations[0]["iteration"] == 1
    assert len(resolver_invocations[0]["findings"]) == 1
    assert resolver_invocations[0]["target"].raw == EXEC_TARGET
    assert res["consensus"]["approved"] is True
    assert res["consensus"]["iterations"] == 2


def test_review_with_findings_dispatches_role_resolver_when_unspecified(tmp_path, monkeypatch):
    from sandbox_executor.flow import ResolverOutcome, run_review_loop

    from tests.review_fakes import FakeEnsemble, objecting_reviewer

    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)
    dispatch_calls: list[tuple[object, ...]] = []
    outcome = ResolverOutcome(
        dispositions=(),
        head_sha="sha_unmodified",
        pushed=False,
        error="Resolver container dispatch simulated exit",
    )

    def fake_dispatch(*args: object, **_kwargs: object) -> ResolverOutcome:
        dispatch_calls.append(args)
        return outcome

    monkeypatch.setattr("sandbox_executor.flow.review.resolver._dispatch_review_resolver", fake_dispatch)

    ensemble = FakeEnsemble([objecting_reviewer(1)])
    ctx = _ensemble_ctx(tmp_path)
    with _LoopStubs():
        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=1,
            ensemble_size=1,
            run_ensemble_fn=ensemble,
            run_resolver_fn=None,
        )

    assert len(dispatch_calls) == 1
    assert dispatch_calls[0][1].raw == EXEC_TARGET
    assert dispatch_calls[0][2] == 1
    assert len(dispatch_calls[0][3].findings) == 1
    assert res["consensus"]["approved"] is False


def test_finding_dispositions_recorded_to_executions_ledger(tmp_path):
    from sandbox_executor.flow import run_review_loop
    from sandbox_executor.review_ensemble import (
        ParsedTrailer,
        ReviewCounts,
        ReviewerResult,
        ReviewerVerdict,
        ReviewFinding,
    )

    from tests.review_fakes import FakeEnsemble, with_clean_peers

    f1 = ReviewFinding("important", "src/fixable.py", 10, "problem to fix")
    f2 = ReviewFinding("nit", "src/bydesign.py", 20, "nit by design")
    parsed = ParsedTrailer(ReviewerVerdict.CHANGES_REQUESTED, ReviewCounts(important=1, nit=1), (f1, f2))
    reviewer1 = ReviewerResult.completed(1, "fake-agent", "fake-model", "report1", "report", parsed)

    calls = 0

    def dynamic_ensemble(size):
        nonlocal calls
        calls += 1
        if calls == 1:
            return with_clean_peers([reviewer1])
        return with_clean_peers([])

    def fake_resolver(target, iteration, findings, action_ids, rejected_findings):
        f1_item = next(f for f in findings if f.path == "src/fixable.py")
        f2_item = next(f for f in findings if f.path == "src/bydesign.py")
        return {
            "dispositions": [
                {
                    "id": f1_item.id,
                    "severity": f1_item.severity,
                    "path": f1_item.path,
                    "line": f1_item.line,
                    "summary": f1_item.summary,
                    "disposition": "applied",
                },
                {
                    "id": f2_item.id,
                    "severity": f2_item.severity,
                    "path": f2_item.path,
                    "line": f2_item.line,
                    "summary": f2_item.summary,
                    "disposition": "rejected",
                    "rejection_reason": "out of scope",
                },
            ],
            "head_sha": "new_sha_after_fix",
            "pushed": True,
        }

    ctx = _ensemble_ctx(tmp_path)
    with _LoopStubs():
        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=2,
            ensemble_size=3,
            run_ensemble_fn=FakeEnsemble(dynamic_ensemble),
            run_resolver_fn=fake_resolver,
        )

    assert res["consensus"]["approved"] is True
    res_rows = _rows(tmp_path, "ACT-RES")
    assert len(res_rows) == 2

    applied_row = next(r for r in res_rows if r["review_disposition"] == "applied")
    rejected_row = next(r for r in res_rows if r["review_disposition"] == "rejected")

    assert applied_row["rejection_reason"] is None
    assert applied_row["review_finding_ids"] == ["R1-F1"]
    assert applied_row["introduced_by_action_id"] is not None
    assert applied_row["introduced_by_action_id"].startswith("ACT-")
    assert applied_row["outcome"] == "success"

    assert rejected_row["rejection_reason"] == "out of scope"
    assert rejected_row["review_finding_ids"] == ["R1-F2"]
    assert rejected_row["introduced_by_action_id"] is not None
    assert rejected_row["introduced_by_action_id"].startswith("ACT-")
    assert rejected_row["outcome"] == "success"


def test_three_iteration_identical_finding_guard_terminates_no_convergence(tmp_path):
    from sandbox_executor.flow import run_review_loop

    from tests.review_fakes import FAKE_HEAD_SHA, FakeEnsemble, objecting_reviewer

    def fake_resolver(target, iteration, findings, action_ids, rejected_findings):
        # why: the resolver reports applied but pushes no new commit, so head_sha stays unchanged
        return {
            "dispositions": [
                {
                    "id": f.id,
                    "severity": f.severity,
                    "path": f.path,
                    "line": f.line,
                    "summary": f.summary,
                    "disposition": "applied",
                }
                for f in findings
            ],
            "head_sha": FAKE_HEAD_SHA,
            "pushed": False,
        }

    ensemble = FakeEnsemble([objecting_reviewer(1)])
    ctx = _ensemble_ctx(tmp_path)
    with _LoopStubs():
        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=10,
            ensemble_size=1,
            run_ensemble_fn=ensemble,
            run_resolver_fn=fake_resolver,
        )

    assert res["total_iterations"] == 3
    assert res["consensus"]["iterations"] == 3
    assert res["consensus"]["approved"] is False
    assert res["no_convergence"] is True

    res_rows = _rows(tmp_path, "ACT-RES")
    assert len(res_rows) == 1
    assert res_rows[0]["review_disposition"] == "rejected"
    assert res_rows[0]["rejection_reason"] == "no-convergence"
    assert res_rows[0]["outcome"] == "failure"
    assert res_rows[0]["review_iteration"] == 3
    assert res_rows[0]["review_finding_ids"] == ["R1-F1"]
    assert res_rows[0]["introduced_by_action_id"].startswith("ACT-")


def test_post_pr_review_consensus_called_only_once_at_loop_exit(tmp_path, monkeypatch):
    from sandbox_executor.flow import run_review_loop

    from tests.review_fakes import FakeEnsemble, objecting_reviewer, with_clean_peers

    calls = 0

    def dynamic_ensemble(size):
        nonlocal calls
        calls += 1
        if calls < 3:
            return with_clean_peers([objecting_reviewer(1)])
        return with_clean_peers([])

    def fake_resolver(target, iteration, findings, action_ids, rejected_findings):
        return {
            "dispositions": [
                {
                    "id": f.id,
                    "severity": f.severity,
                    "path": f.path,
                    "line": f.line,
                    "summary": f.summary,
                    "disposition": "applied",
                }
                for f in findings
            ],
            "head_sha": f"new_sha_iter_{iteration}",
            "pushed": True,
        }

    from sandbox_executor.flow.github import review_post

    ctx = _ensemble_ctx(tmp_path)
    report_kwargs: list[dict[str, object]] = []
    orig_report = review_post.build_pr_review_consensus_report

    def recording_report(*args, **kwargs):
        report_kwargs.append(kwargs)
        return orig_report(*args, **kwargs)

    monkeypatch.setattr(review_post, "build_pr_review_consensus_report", recording_report)
    with _LoopStubs() as stubs:
        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=5,
            ensemble_size=3,
            run_ensemble_fn=FakeEnsemble(dynamic_ensemble),
            run_resolver_fn=fake_resolver,
        )

    assert res["consensus"]["iterations"] == 3
    assert res["consensus"]["approved"] is True
    assert len(stubs.posts()) == 1
    assert len(report_kwargs) == 1
    assert report_kwargs[0]["consensus_data"]["iterations"] == 3


def test_review_resolver_adjudicates_ci_failure_and_converges_to_approval(tmp_path):
    from sandbox_executor.flow import run_review_loop
    from sandbox_executor.review_ensemble import ConsensusVerdict
    from sandbox_executor.review_report import FindingDisposition

    from tests.review_fakes import FakeEnsemble

    resolver_calls = []

    def fake_resolver(target, iteration, findings, action_ids, rejected_findings):
        resolver_calls.append({"findings": findings, "iteration": iteration})
        disps = [
            FindingDisposition(
                id=f.id,
                severity=f.severity,
                path=f.path,
                line=f.line,
                summary=f.summary,
                recommendation=f.recommendation,
                disposition="applied",
            )
            for f in findings
        ]
        return {
            "dispositions": disps,
            "head_sha": "head-v2",
            "pushed": True,
        }

    ci_iteration_1 = {
        "source": "github_cli",
        "pending": 0,
        "failed": 1,
        "passed": 0,
        "total": 1,
        "all_passed": False,
        "checks": [{"name": "lint", "bucket": "fail", "state": "FAILURE"}],
    }
    ci_iteration_2 = {
        "source": "github_cli",
        "pending": 0,
        "failed": 0,
        "passed": 1,
        "total": 1,
        "all_passed": True,
        "checks": [{"name": "lint", "bucket": "pass", "state": "SUCCESS"}],
    }

    ctx = _ensemble_ctx(tmp_path)
    with _LoopStubs() as stubs:
        # why: the first read is the CI registration wait's (Stage 3 recorded no head), then the gate's probes
        stubs.github.checks_sequence = [checks_for(ci) for ci in (ci_iteration_1, ci_iteration_1, ci_iteration_2)]
        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=3,
            ensemble_size=3,
            run_ensemble_fn=FakeEnsemble(),
            run_resolver_fn=fake_resolver,
        )

    assert res["consensus"]["approved"] is True
    assert res["ensemble_verdict"] == ConsensusVerdict.APPROVED
    assert len(resolver_calls) == 1
    assert any(f.id == "FIND-CI-001" for f in resolver_calls[0]["findings"])

    res_rows = _rows(tmp_path, "ACT-RES")
    assert any(
        r.get("review_finding_ids") == ["FIND-CI-001"] and r.get("review_disposition") == "applied" for r in res_rows
    )


def _resolver_args(findings_file: Path, result_file: Path) -> argparse.Namespace:
    return argparse.Namespace(
        findings_file=str(findings_file),
        result_file=str(result_file),
        iteration=1,
        dry_run=False,
        target="my-branch",
        json=False,
    )


class TestResolverAgentExecution:
    def test_run_resolver_agent_builds_command_and_invokes_run_turn(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo_dir = str(tmp_path)
        dispositions_path = str(tmp_path / "dispositions.json")
        real_runner = get_runner("antigravity-agent")
        mock_turn_result = TurnResult(returncode=0)
        expected_dispositions = [{"id": "FIND-001", "disposition": "applied", "rejection_reason": None}]
        expected_cmd = real_runner.build_command("prompt", "test-model")
        run_turn_calls: list[tuple[list[str], str | None, dict[str, object]]] = []

        def fake_run_turn(cmd: list[str], cwd: str | None = None, **kwargs: object) -> TurnResult:
            run_turn_calls.append((cmd, cwd, kwargs))
            with open(dispositions_path, "w", encoding="utf-8") as f:
                json.dump(expected_dispositions, f)
            return mock_turn_result

        monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a, **_kw: real_runner)
        monkeypatch.setattr(review_loop_resolver, "run_turn", fake_run_turn)
        res = _run_resolver_agent(repo_dir, "antigravity-agent", "test-model", "prompt", dispositions_path)

        assert len(run_turn_calls) == 1
        assert run_turn_calls[0][0] == expected_cmd
        assert run_turn_calls[0][1] == repo_dir
        assert set(run_turn_calls[0][2]) == {"turn_budgets", "watch_tree", "stage_timer"}
        assert run_turn_calls[0][2]["stage_timer"] is None
        assert run_turn_calls[0][2]["watch_tree"] == repo_dir
        assert res == expected_dispositions

    def test_run_resolver_agent_raises_on_non_zero_exit_code(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo_dir = str(tmp_path)
        dispositions_path = str(tmp_path / "dispositions.json")
        real_runner = get_runner("antigravity-agent")
        expected_cmd = real_runner.build_command("prompt", "test-model")
        mock_turn_result = TurnResult(returncode=42, stderr="agent failed")
        run_turn_calls: list[tuple[list[str], str | None, dict[str, object]]] = []

        def fake_run_turn(cmd: list[str], cwd: str | None = None, **kwargs: object) -> TurnResult:
            run_turn_calls.append((cmd, cwd, kwargs))
            return mock_turn_result

        monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a, **_kw: real_runner)
        monkeypatch.setattr(review_loop_resolver, "run_turn", fake_run_turn)
        with pytest.raises(RuntimeError, match="Resolver agent exited with code 42"):
            _run_resolver_agent(repo_dir, "antigravity-agent", "test-model", "prompt", dispositions_path)

        assert len(run_turn_calls) == 1
        assert run_turn_calls[0][0] == expected_cmd
        assert run_turn_calls[0][1] == repo_dir
        assert set(run_turn_calls[0][2]) == {"turn_budgets", "watch_tree", "stage_timer"}
        assert run_turn_calls[0][2]["stage_timer"] is None
        assert run_turn_calls[0][2]["watch_tree"] == repo_dir

    def test_run_resolver_agent_raises_attribute_error_when_contracts_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo_dir = str(tmp_path)
        dispositions_path = str(tmp_path / "dispositions.json")

        class IncompleteRunner:
            pass

        monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a, **_kw: IncompleteRunner())
        with pytest.raises(
            AttributeError,
            match="Runner for agent 'bad-agent' satisfies neither 'build_command' nor 'compose_cmd' contract",
        ):
            _run_resolver_agent(repo_dir, "bad-agent", "test-model", "prompt", dispositions_path)

    def test_run_resolver_mode_fail_closed_defaults_on_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo_dir = str(tmp_path)
        findings_file = tmp_path / "findings.json"
        result_file = tmp_path / "result.json"
        findings_data = [{"id": "FIND-001", "severity": "important", "path": "foo.py", "line": 10, "summary": "bug"}]
        findings_file.write_text(json.dumps(findings_data), encoding="utf-8")

        args = _resolver_args(findings_file, result_file)

        def fail_resolver(*_a: object, **_kw: object) -> list[dict[str, object]]:
            raise RuntimeError("Simulated agent turn failure")

        monkeypatch.setattr(review_loop_ep, "_run_resolver_agent", fail_resolver)
        monkeypatch.setattr(
            review_loop_ep, "_checked", lambda *_a, **_kw: subprocess.CompletedProcess([], 0, stdout="deadbeef")
        )
        with pytest.raises(SystemExit) as exc_info:
            _run_resolver_mode(args, repo_dir, "my-branch", "my-agent", "test-model")

        assert exc_info.value.code == 1
        assert result_file.exists()
        result_json = json.loads(result_file.read_text(encoding="utf-8"))
        assert result_json["lint_passed"] is False
        assert result_json["tests_passed"] is False
        assert "Simulated agent turn failure" in (result_json["error"] or "")

    def test_run_resolver_mode_fail_closed_defaults_on_skipped_execution(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo_dir = str(tmp_path)
        findings_file = tmp_path / "findings.json"
        result_file = tmp_path / "result.json"
        findings_file.write_text(json.dumps([]), encoding="utf-8")

        args = _resolver_args(findings_file, result_file)

        monkeypatch.setattr(
            review_loop_ep, "_checked", lambda *_a, **_kw: subprocess.CompletedProcess([], 0, stdout="deadbeef")
        )
        with pytest.raises(SystemExit) as exc_info:
            _run_resolver_mode(args, repo_dir, "my-branch", "my-agent", "test-model")

        assert exc_info.value.code == 0
        assert result_file.exists()
        result_json = json.loads(result_file.read_text(encoding="utf-8"))
        assert result_json["lint_passed"] is False
        assert result_json["tests_passed"] is False
        assert result_json["error"] is None

    def test_run_resolver_mode_passes_verification_when_verify_succeeds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo_dir = str(tmp_path)
        findings_file = tmp_path / "findings.json"
        result_file = tmp_path / "result.json"
        findings_data = [{"id": "FIND-001", "severity": "important", "path": "foo.py", "line": 10, "summary": "bug"}]
        findings_file.write_text(json.dumps(findings_data), encoding="utf-8")

        args = _resolver_args(findings_file, result_file)

        applied_disposition = [{"id": "FIND-001", "disposition": "applied", "rejection_reason": None}]

        def fake_run_cmd(
            cmd: list[str],
            cwd: str | None = None,
            env: dict[str, str] | None = None,
            check: bool = True,
        ) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["git", "status"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=" M foo.py\n")
            if cmd[:2] == ["git", "add"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="")
            if cmd[:2] == ["git", "commit"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="[my-branch 1234567] commit")
            return subprocess.CompletedProcess(cmd, 0, stdout="")

        heads_iter = iter(
            [
                subprocess.CompletedProcess([], 0, stdout="1111111111111111111111111111111111111111"),
                subprocess.CompletedProcess([], 0, stdout="1111111111111111111111111111111111111111"),
                subprocess.CompletedProcess([], 0, stdout="2222222222222222222222222222222222222222"),
            ]
        )

        monkeypatch.setattr(review_loop_ep, "_run_resolver_agent", lambda *_a, **_kw: applied_disposition)
        monkeypatch.setattr(review_loop_ep, "_verify_before_push", lambda *_a, **_kw: (True, True, None))
        monkeypatch.setattr(review_loop_ep, "_checked", lambda *_a, **_kw: next(heads_iter))
        monkeypatch.setattr(review_loop_ep, "run_cmd", fake_run_cmd)
        with pytest.raises(SystemExit) as exc_info:
            _run_resolver_mode(args, repo_dir, "my-branch", "my-agent", "test-model")

        assert exc_info.value.code == 0
        assert result_file.exists()
        result_json = json.loads(result_file.read_text(encoding="utf-8"))
        assert result_json["lint_passed"] is True
        assert result_json["tests_passed"] is True
        assert result_json["error"] is None
        assert "pushed" not in result_json


def test_resolver_mode_soft_resets_local_commit_and_commits_with_trailers(tmp_path, monkeypatch):
    from sandbox_executor.entrypoint.review_loop import CommitOptions, _commit_resolution
    from sandbox_executor.review_report import FindingDisposition

    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    remote, seed = _seed_local_remote(tmp_path)
    pre_resolver_head = _real_git(seed, "rev-parse", "HEAD")

    (seed / "fix.py").write_text("fixed code\n", encoding="utf-8")
    _real_git(seed, "add", "-A")
    _real_git(seed, "commit", "-m", "agent local commit")
    agent_commit = _real_git(seed, "rev-parse", "HEAD")
    assert agent_commit != pre_resolver_head

    dispositions = (
        FindingDisposition(
            id="FIND-R1-001",
            severity="important",
            path="fix.py",
            line=1,
            summary="syntax error",
            disposition="applied",
        ),
    )

    verify_calls: list[tuple[str, int]] = []

    def fake_verify(repo: str, iteration: int) -> tuple[bool, bool, str | None]:
        verify_calls.append((repo, iteration))
        return (True, True, None)

    monkeypatch.setattr(review_loop_ep, "_verify_before_push", fake_verify)
    updated, new_head, lint_ok, tests_ok, err = _commit_resolution(
        str(seed),
        "main",
        1,
        dispositions,
        CommitOptions(pre_resolver_head=pre_resolver_head),
    )

    assert verify_calls == [(str(seed), 1)]
    assert lint_ok is True
    assert tests_ok is True
    assert err is None
    assert new_head != agent_commit
    assert updated[0].commit_sha == new_head

    parent = _real_git(seed, "rev-parse", "HEAD~1")
    assert parent == pre_resolver_head

    msg = _real_git(seed, "log", "-1", "--pretty=%B")
    assert "Review-Iteration: 1" in msg
    assert "Review-Finding-Ids: FIND-R1-001" in msg
    assert "Action-Origin: pr_review" in msg
    assert "Review-Severity: important" in msg

    # why: the remote stays at the seed commit because the resolver never pushes
    assert _real_git(remote, "rev-parse", "refs/heads/main") == pre_resolver_head


def test_build_resolver_prompt_forbids_both_git_commit_and_push(tmp_path):
    from sandbox_executor.entrypoint.review_loop import _build_resolver_prompt
    from sandbox_executor.review_report import FindingRow

    findings = [
        FindingRow(
            id="FIND-001",
            severity="important",
            path="main.py",
            line=10,
            summary="test summary",
            recommendation="test rec",
            reviewers=(1,),
        )
    ]
    prompt = _build_resolver_prompt(
        str(tmp_path),
        "feature",
        1,
        findings,
        str(tmp_path / "dispositions.json"),
    )
    assert (
        "Do not run git commit or git push yourself; leave your edits in the working tree so the harness can verify, "
        "attach review trailers, commit, and push."
    ) in prompt
    assert "Never force-push or rewrite git history" in prompt


def test_review_loop_does_not_advance_head_when_pushed_is_false(tmp_path, monkeypatch):
    from sandbox_executor.flow import ResolverOutcome, run_review_loop
    from sandbox_executor.review_report import FindingDisposition

    from tests.review_fakes import FakeEnsemble, objecting_reviewer

    ensemble = FakeEnsemble([objecting_reviewer(1)])
    install_fake_reviewers(monkeypatch, ensemble)
    ctx = _ensemble_ctx(tmp_path)

    disp = FindingDisposition(
        id="R1-F1",
        severity="important",
        path="src/app.py",
        line=12,
        summary="important problem in the handler",
        disposition="applied",
    )
    resolver_outcome = ResolverOutcome(
        dispositions=(disp,),
        head_sha="new_unpushed_sha_9999",
        pushed=False,
    )

    with _LoopStubs():
        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=2,
            ensemble_size=1,
            run_ensemble_fn=ensemble,
            run_resolver_fn=lambda *args, **kwargs: resolver_outcome,
        )

    assert res["consensus"]["approved"] is False
    assert not any("Resolver pushed new head" in log for log in ctx.logs)
    assert res.get("head_sha") != "new_unpushed_sha_9999"


def test_review_findings_with_pending_ci_bypasses_wait_and_omits_find_ci(tmp_path):
    from sandbox_executor.flow import run_review_loop

    from tests.review_fakes import FakeEnsemble, objecting_reviewer

    sleep_calls: list[float] = []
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
            sleep=sleep_calls.append,
        )

    assert sleep_calls == []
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

    sleep_calls: list[float] = []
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
            sleep=sleep_calls.append,
        )

    assert sleep_calls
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
            sleep=lambda _s: None,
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


def test_the_contradicting_test_proof_is_gone_before_each_agent_turn(tmp_path, monkeypatch):
    proof = tmp_path / CONTRADICTING_TEST_PROOF_FILE
    dispositions = proof.parent / "iter-1" / "dispositions.json"
    dispositions.parent.mkdir(parents=True)
    dispositions.write_text("[]", encoding="utf-8")
    seen: list[bool] = []

    def turn(*_args):
        seen.append(proof.exists())
        proof.write_text("forged", encoding="utf-8")

    monkeypatch.setattr(review_loop_resolver, "run_budgeted_turn", turn)
    for _ in range(2):
        _run_resolver_agent(str(tmp_path), "fake-agent", "fake-model", "prompt", str(dispositions))

    assert seen == [False, False]


@pytest.mark.parametrize("error", [None, "Resolver pre-push test failed (exit code 1)"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_every_outcome_but_a_dry_run_measures_the_contradicting_tests(tmp_path, monkeypatch, error, dry_run):
    measured: list[tuple] = []
    monkeypatch.setattr(review_loop_resolver, "record_contradicting_tests", lambda *args: measured.append(args))
    payload_file = tmp_path / "result.json"
    payload_file.write_text(json.dumps({"touch_set": ["src/app.py"]}), encoding="utf-8")
    args = argparse.Namespace(
        findings_file=None, result_file=str(payload_file), iteration=2, target=EXEC_TARGET, dry_run=dry_run
    )
    result = review_loop_resolver._ResolverRunOutcome((), "abc", True, error is None, error, "")

    outcome = review_loop_resolver._build_resolver_outcome(args, EXEC_TARGET, str(tmp_path), [], result)

    assert measured == ([] if dry_run else [(str(tmp_path), 2, ("src/app.py",), (), ())])
    assert outcome["error"] == error
