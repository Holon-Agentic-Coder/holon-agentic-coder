from __future__ import annotations

import json
import subprocess
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint.review_loop_commit import CommitCallbacks, CommitOptions, _commit_resolution
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs
from sandbox_executor.flow.review.consolidated_verification import _ConsolidatedTreeVerdict
from sandbox_executor.flow.review.resolver import ResolverOutcome
from sandbox_executor.flow.review.streaming_consolidation import _consolidated_message, _Issue
from sandbox_executor.flow.review.streaming_dispatch import _StreamingConfig, _StreamingCoordinator
from sandbox_executor.review_report import FindingDisposition, FindingRow
from sandbox_executor.review_target import ReviewTarget

from tests.process_helpers import checked_git

_BRANCH = "I-1-x/P-1-test/E-1-test/_"
_LEFTOVER = "holon-knowledge/kb/failure_modes/KB-failure-0a1b2c3d.json"


def _init_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Holon Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@holon.com")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
    (repo / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
    checked_git(repo, "init", "-q", "-b", "main")
    checked_git(repo, "add", "-A")
    checked_git(repo, "commit", "-q", "-m", "seed")
    checked_git(repo, "checkout", "-q", "-b", _BRANCH)
    return repo, checked_git(repo, "rev-parse", "HEAD")


def _callbacks() -> CommitCallbacks:
    return CommitCallbacks(
        run_cmd=partial(subprocess.run, text=True, capture_output=True),
        verify_before_push=lambda _r, _i: (True, True, None),
        checked=lambda cmd, cwd, _s: subprocess.run(cmd, cwd=cwd, check=True, text=True, capture_output=True),
        restore_budget_config=lambda _r, _i: None,
        log_stderr=lambda _m: None,
    )


def _pair(path_a: str = "src/a.py", path_b: str = "src/a.py") -> tuple[FindingDisposition, FindingDisposition]:
    return (
        FindingDisposition(
            id="FIND-1", severity="important", path=path_a, line=1, summary="one", disposition="applied"
        ),
        FindingDisposition(id="FIND-2", severity="important", path=path_b, line=2, summary="two", disposition="open"),
    )


def test_single_file_both_uncommitted_in_same_file_leaves_both_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    (repo / "src" / "a.py").write_text("a = 2\nhalf = True\n", encoding="utf-8")

    updated, head, _lint, _tests, err = _commit_resolution(
        str(repo), _BRANCH, 1, _pair(), CommitOptions(pre_resolver_head=base), callbacks=_callbacks()
    )

    assert err is None and head == base
    assert checked_git(repo, "rev-parse", "HEAD") == base
    assert (repo / "src" / "a.py").read_text(encoding="utf-8") == "a = 1\n"
    assert checked_git(repo, "status", "--porcelain") == ""
    assert all(d.disposition == "open" and d.commit_sha is None for d in updated)
    assert all("0 commits" in (d.evidence or "") and "src/a.py" in (d.evidence or "") for d in updated)


def test_single_file_one_committed_and_half_uncommitted_same_file_lands_only_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    (repo / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
    checked_git(repo, "add", "src/a.py")
    checked_git(repo, "commit", "-q", "-m", "fix one")
    (repo / "src" / "a.py").write_text("a = 2\nhalf_two = True\n", encoding="utf-8")

    updated, head, lint_ok, tests_ok, err = _commit_resolution(
        str(repo), _BRANCH, 1, _pair(), CommitOptions(pre_resolver_head=base), callbacks=_callbacks()
    )

    assert err is None and lint_ok and tests_ok and head != base
    assert checked_git(repo, "show", f"{head}:src/a.py", strip=False) == "a = 2\n"
    msg = checked_git(repo, "log", "-1", "--format=%B", head)
    assert "FIND-1" in msg and "FIND-2" not in msg
    by_id = {d.id: d for d in updated}
    assert by_id["FIND-1"].disposition == "applied" and by_id["FIND-1"].commit_sha == head
    assert by_id["FIND-2"].disposition == "open" and by_id["FIND-2"].commit_sha is None


def test_single_file_one_committed_and_half_uncommitted_other_file_lands_only_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    leftover = repo / _LEFTOVER
    leftover.parent.mkdir(parents=True, exist_ok=True)
    leftover.write_text('{"id": "KB-failure-0a1b2c3d"}\n', encoding="utf-8")
    (repo / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
    checked_git(repo, "add", "src/a.py")
    checked_git(repo, "commit", "-q", "-m", "fix one")
    (repo / "src" / "b.py").write_text("b = 99\n", encoding="utf-8")
    (repo / "src" / "extra.py").write_text("extra = 1\n", encoding="utf-8")

    updated, head, lint_ok, tests_ok, err = _commit_resolution(
        str(repo), _BRANCH, 1, _pair(), CommitOptions(pre_resolver_head=base), callbacks=_callbacks()
    )

    assert err is None and lint_ok and tests_ok and head != base
    assert checked_git(repo, "show", f"{head}:src/a.py", strip=False) == "a = 2\n"
    assert checked_git(repo, "show", f"{head}:src/b.py", strip=False) == "b = 1\n"
    assert not (repo / "src" / "extra.py").exists()
    assert leftover.exists()
    msg = checked_git(repo, "log", "-1", "--format=%B", head)
    assert "FIND-1" in msg and "FIND-2" not in msg
    assert next(d for d in updated if d.id == "FIND-1").disposition == "applied"
    assert next(d for d in updated if d.id == "FIND-2").disposition == "open"


def test_single_file_half_of_two_committed_after_one_in_same_file_leaves_both_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    (repo / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
    checked_git(repo, "add", "src/a.py")
    checked_git(repo, "commit", "-q", "-m", "fix one")
    (repo / "src" / "a.py").write_text("a = 2\nhalf = True\n", encoding="utf-8")
    checked_git(repo, "add", "src/a.py")
    checked_git(repo, "commit", "-q", "-m", "half of two")

    updated, head, _lint, _tests, err = _commit_resolution(
        str(repo), _BRANCH, 1, _pair(), CommitOptions(pre_resolver_head=base), callbacks=_callbacks()
    )

    assert err is None and head == base
    assert checked_git(repo, "rev-parse", "HEAD") == base
    assert (repo / "src" / "a.py").read_text(encoding="utf-8") == "a = 1\n"
    assert all(d.disposition == "open" and d.commit_sha is None for d in updated)
    assert all("2 commits" in (d.evidence or "") for d in updated)


def test_single_file_half_of_two_committed_after_one_in_other_file_leaves_both_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    (repo / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
    checked_git(repo, "add", "src/a.py")
    checked_git(repo, "commit", "-q", "-m", "fix one")
    (repo / "src" / "b.py").write_text("b = 99\n", encoding="utf-8")
    checked_git(repo, "add", "src/b.py")
    checked_git(repo, "commit", "-q", "-m", "half of two in other file")

    updated, head, _lint, _tests, err = _commit_resolution(
        str(repo), _BRANCH, 1, _pair(), CommitOptions(pre_resolver_head=base), callbacks=_callbacks()
    )

    assert err is None and head == base
    assert checked_git(repo, "rev-parse", "HEAD") == base
    assert (repo / "src" / "a.py").read_text(encoding="utf-8") == "a = 1\n"
    assert (repo / "src" / "b.py").read_text(encoding="utf-8") == "b = 1\n"
    assert all(d.disposition == "open" and d.commit_sha is None for d in updated)
    assert all("2 commits" in (d.evidence or "") for d in updated)


def test_single_file_both_uncommitted_in_two_files_leaves_both_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    (repo / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
    (repo / "src" / "b.py").write_text("b = 99\n", encoding="utf-8")

    updated, head, _lint, _tests, err = _commit_resolution(
        str(repo), _BRANCH, 1, _pair(), CommitOptions(pre_resolver_head=base), callbacks=_callbacks()
    )

    assert err is None and head == base
    assert checked_git(repo, "rev-parse", "HEAD") == base
    assert (repo / "src" / "a.py").read_text(encoding="utf-8") == "a = 1\n"
    assert (repo / "src" / "b.py").read_text(encoding="utf-8") == "b = 1\n"
    assert all(d.disposition == "open" and d.commit_sha is None for d in updated)
    assert all("0 commits" in (d.evidence or "") for d in updated)


def test_multi_file_resolver_keeps_applied_file_when_open_is_in_other_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    (repo / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")

    updated, head, lint_ok, tests_ok, err = _commit_resolution(
        str(repo),
        _BRANCH,
        1,
        _pair("src/a.py", "src/b.py"),
        CommitOptions(pre_resolver_head=base),
        callbacks=_callbacks(),
    )

    assert err is None and lint_ok and tests_ok and head != base
    assert checked_git(repo, "show", f"{head}:src/a.py", strip=False) == "a = 2\n"
    msg = checked_git(repo, "log", "-1", "--format=%B", head)
    assert "FIND-1" in msg and "FIND-2" not in msg
    assert next(d for d in updated if d.id == "FIND-1").disposition == "applied"
    assert next(d for d in updated if d.id == "FIND-2").disposition == "open"


def test_single_resolver_keeps_applied_file_when_open_is_pathless_ci_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    (repo / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
    dispositions = (
        FindingDisposition(
            id="FIND-1", severity="important", path="src/a.py", line=1, summary="one", disposition="applied"
        ),
        FindingDisposition(
            id="FIND-CI-1", severity="critical", path="", line=None, summary="ci failed", disposition="open"
        ),
    )

    updated, head, lint_ok, tests_ok, err = _commit_resolution(
        str(repo), _BRANCH, 1, dispositions, CommitOptions(pre_resolver_head=base), callbacks=_callbacks()
    )

    assert err is None and lint_ok and tests_ok and head != base
    assert checked_git(repo, "show", f"{head}:src/a.py", strip=False) == "a = 2\n"
    msg = checked_git(repo, "log", "-1", "--format=%B", head)
    assert "FIND-1" in msg and "FIND-CI-1" not in msg
    by_id = {d.id: d for d in updated}
    assert by_id["FIND-1"].disposition == "applied" and by_id["FIND-1"].commit_sha == head
    assert by_id["FIND-CI-1"].disposition == "open" and by_id["FIND-CI-1"].commit_sha is None


def test_consolidated_message_excludes_open_finding_ids() -> None:
    rows = (
        FindingRow(
            id="FIND-1",
            severity="important",
            path="src/a.py",
            line=1,
            summary="one",
            recommendation="r1",
            reviewers=("r",),
        ),
        FindingRow(
            id="FIND-2",
            severity="critical",
            path="src/a.py",
            line=2,
            summary="two",
            recommendation="r2",
            reviewers=("r",),
        ),
    )
    issue = _Issue("review:src/a.py", rows)
    issue.outcome = ResolverOutcome(dispositions=_pair())

    msg = _consolidated_message(1, [issue])

    assert "FIND-1" in msg
    assert "FIND-2" not in msg
    assert "Review-Severity: important" in msg


def _run_streaming_mixed_commit_case(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    commit_count: int,
) -> tuple[ResolverOutcome, FlowContext, Path, _StreamingCoordinator]:
    repo, base = _init_repo(tmp_path, monkeypatch)
    exec_file = tmp_path / "executions.jsonl"
    ctx = FlowContext(repo_dir=str(repo), target_worktree=str(repo), execution_branch=_BRANCH)
    target = ReviewTarget(raw="pr", pr_number=1, head_branch=_BRANCH, head_sha=base, base_branch="main")
    findings = (
        FindingRow(
            id="FIND-1",
            severity="important",
            path="src/a.py",
            line=1,
            summary="one",
            recommendation="r1",
            reviewers=("r",),
        ),
        FindingRow(
            id="FIND-2",
            severity="important",
            path="src/a.py",
            line=2,
            summary="two",
            recommendation="r2",
            reviewers=("r",),
        ),
    )

    def resolver_fn(**kwargs: Any) -> dict[str, Any]:
        wt = Path(kwargs["worktree"])
        if commit_count == 2:
            (wt / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
            checked_git(wt, "add", "src/a.py")
            checked_git(wt, "commit", "-q", "-m", "fix one")
            (wt / "src" / "a.py").write_text("a = 2\nhalf = True\n", encoding="utf-8")
            checked_git(wt, "add", "src/a.py")
            checked_git(wt, "commit", "-q", "-m", "half two")
        else:
            (wt / "src" / "a.py").write_text("a = 2\nhalf = True\n", encoding="utf-8")
        updated, head, lint_ok, tests_ok, err = _commit_resolution(
            str(wt), _BRANCH, 1, _pair(), CommitOptions(pre_resolver_head=base), callbacks=_callbacks()
        )
        return {
            "dispositions": updated,
            "head_sha": head,
            "lint_passed": lint_ok,
            "tests_passed": tests_ok,
            "error": err,
        }

    ci_inputs = CiInspectionInputs(
        repo_dir=str(repo),
        review_target="pr",
        proxy_env={},
        github=None,
        test_gate=None,
        ci_policy=CiWaitPolicy(60.0, 1.0, clock=lambda: 0.0, sleep=lambda _s: None),
        probe_ci=lambda: {"source": "none", "checks": []},
        wait_registration=lambda *_a, **_k: None,
        pr_allowed=True,
        ci_registration_timeout=None,
        ci_poll_interval=1.0,
        clock=lambda: 0.0,
        sleep=lambda _s: None,
    )
    cfg = _StreamingConfig(
        context=ctx,
        target=target,
        iteration=1,
        ci_inputs=ci_inputs,
        run_resolver_fn=resolver_fn,
        push_fn=lambda *_a: (True, None),
        verify_fn=lambda _wt: _ConsolidatedTreeVerdict(True, True),
        exec_file=str(exec_file),
        review_target="pr",
    )
    coord = _StreamingCoordinator(cfg)
    outcome, *_rest = coord.run({"source": "none", "checks": []}, findings)
    return outcome, ctx, exec_file, coord


def test_streaming_propagates_two_commit_mixed_reason_to_log_ledger_and_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcome, ctx, exec_file, coord = _run_streaming_mixed_commit_case(tmp_path, monkeypatch, 2)

    assert not outcome.pushed
    assert all(d.disposition == "open" for d in outcome.dispositions)
    assert any("2 commits" in line for line in ctx.logs)
    rows = [json.loads(line) for line in exec_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any("2 commits" in row.get("error_context", "") for row in rows)
    assert any("2 commits" in row.recommendation for row in coord.dropped_findings)


def test_streaming_propagates_zero_commit_mixed_reason_to_log_ledger_and_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcome, ctx, exec_file, coord = _run_streaming_mixed_commit_case(tmp_path, monkeypatch, 0)

    assert not outcome.pushed
    assert all(d.disposition == "open" for d in outcome.dispositions)
    assert any("0 commits" in line for line in ctx.logs)
    rows = [json.loads(line) for line in exec_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any("0 commits" in row.get("error_context", "") for row in rows)
    assert any("0 commits" in row.recommendation for row in coord.dropped_findings)
