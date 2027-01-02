from __future__ import annotations

import contextlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.flow import FlowContext, StageStatus
from sandbox_executor.flow.stages.calibrate import run_calibrate_stage

from tests.calibrate_scenarios import (
    LEDGER_REL,
    SYNC_CALIBRATED,
    SYNC_EXEC,
    SYNC_GIT_ENV,
    approve_execution_head,
    build_sync_repos,
    build_sync_repos_ahead,
    clone_flow_pair,
    commit_sync_file,
    own_copy,
    push_sync_ahead,
    run_guarded_template,
    run_sync_git,
)
from tests.repo_templates import shared_template

EXEC = SYNC_EXEC
CALIBRATED = SYNC_CALIBRATED
GIT_ENV = SYNC_GIT_ENV
git = run_sync_git
commit_file = commit_sync_file
make_repos = build_sync_repos
push_ahead = push_sync_ahead
STATUS_ARGS = ["status", "--porcelain", "--untracked-files=all", "--no-renames"]


@pytest.fixture(scope="session")
def sync_repos_ahead_template(tmp_path_factory: pytest.TempPathFactory, hermetic_git_config: str) -> SimpleNamespace:
    root, built = shared_template(tmp_path_factory, "calibrate-sync-repos-ahead", build_sync_repos_ahead)
    return SimpleNamespace(root=root, repos=built.repos, origin_head=built.origin_head)


@pytest.fixture
def repos(tmp_path_factory: pytest.TempPathFactory, hermetic_git_config: str, tmp_path: Path) -> SimpleNamespace:
    root, built = shared_template(tmp_path_factory, "calibrate-sync-repos", build_sync_repos)
    return own_copy(SimpleNamespace(root=root, repos=built), tmp_path)


@pytest.fixture
def repos_ahead(sync_repos_ahead_template: SimpleNamespace, tmp_path: Path) -> SimpleNamespace:
    own = own_copy(sync_repos_ahead_template, tmp_path)
    own.origin_head = sync_repos_ahead_template.origin_head
    return own


@pytest.fixture
def sync_stage5_ran_template(
    sync_repos_ahead_template: SimpleNamespace,
    tmp_path_factory: pytest.TempPathFactory,
    gh_write_guard: list[str],
    network_guard_fixture: list[str],
) -> SimpleNamespace:
    def build(root: Path) -> SimpleNamespace:
        own = own_copy(sync_repos_ahead_template, root)
        ctx, result = run_stage(own)
        return SimpleNamespace(
            repos=own,
            origin_head=sync_repos_ahead_template.origin_head,
            stage_run=(ctx, result),
        )

    root, ran = run_guarded_template(
        tmp_path_factory, "calibrate-sync-stage5-ran", build, (gh_write_guard, network_guard_fixture)
    )
    return SimpleNamespace(root=root, repos=ran.repos, origin_head=ran.origin_head, stage_run=ran.stage_run)


@pytest.fixture
def sync_stage5_ran(sync_stage5_ran_template: SimpleNamespace, tmp_path: Path) -> SimpleNamespace:
    own = own_copy(sync_stage5_ran_template, tmp_path)
    own.origin_head = sync_stage5_ran_template.origin_head
    own.ctx, own.result = clone_flow_pair(sync_stage5_ran_template.root, sync_stage5_ran_template.stage_run, own.host)
    return own


def fake_calibrate(**kwargs: object) -> SimpleNamespace:
    if kwargs["skip_commit"]:
        return SimpleNamespace(calibrated_branch=None, to_dict=dict)
    cwd = Path(str(kwargs["target_worktree"]))
    local = subprocess.run(["git", "rev-parse", "--verify", "-q", f"refs/heads/{CALIBRATED}"], cwd=cwd)
    git(cwd, "checkout", "-q", CALIBRATED) if local.returncode == 0 else git(cwd, "checkout", "-qb", CALIBRATED)
    (cwd / "report.md").write_text("report\n")
    tree = sorted(p.name for p in cwd.iterdir() if p.is_file())
    git(cwd, "add", "report.md")
    git(cwd, "commit", "-qm", "report")
    return SimpleNamespace(calibrated_branch=CALIBRATED, to_dict=lambda: {"tree": tree})


def run_stage(repos: SimpleNamespace, **kwargs: bool):
    ctx = FlowContext(target_worktree=str(repos.host), execution_branch=EXEC, agent="a", model="m", **kwargs)
    approve_execution_head(ctx, repos.host, EXEC)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("sandbox_executor.flow.stages.calibrate.sync_before_calibration", lambda *_a, **_kw: None)
        mp.setattr("sandbox_executor.flow.stages.calibrate.run_calibrate", fake_calibrate)
        mp.setattr(
            "sandbox_executor.flow.stages.calibrate.check_final_head_ci", lambda *_a, **_kw: {"state": "success"}
        )
        return ctx, run_calibrate_stage(ctx)


def test_calibrated_branch_descends_from_origin_head_and_fast_forwards(sync_stage5_ran: SimpleNamespace) -> None:
    origin_head, result = sync_stage5_ran.origin_head, sync_stage5_ran.result
    assert result.status == StageStatus.SUCCESS
    host = sync_stage5_ran.host
    git(host, "merge-base", "--is-ancestor", origin_head, CALIBRATED)
    assert git(host, "rev-parse", EXEC) == git(host, "rev-parse", CALIBRATED)
    assert git(host, "rev-list", "--merges", "--count", f"{origin_head}..{EXEC}") == "0"
    assert git(host, "rev-parse", f"origin/{EXEC}") == git(host, "rev-parse", EXEC)


def test_calibrated_report_tree_contains_origin_only_files(sync_stage5_ran: SimpleNamespace) -> None:
    result = sync_stage5_ran.result
    tree = result.payload["calibration_report"]["tree"]
    assert {"from-main.txt", "ledger-interleave.txt", "exec.txt"} <= set(tree)
    assert result.payload["stage5_reconciliation"] == {
        "status": "skipped_no_ledger",
        "verdict": "failure",
        "rows_appended": 0,
    }


def test_divergent_local_ref_fails_loudly_and_changes_nothing(repos_ahead: SimpleNamespace) -> None:
    origin_head = repos_ahead.origin_head
    git(repos_ahead.host, "checkout", "-q", EXEC)
    local_sha = commit_file(repos_ahead.host, "local-only.txt")
    git(repos_ahead.host, "checkout", "-q", "operator-work")
    _, result = run_stage(repos_ahead)
    assert result.status == StageStatus.FAILED
    assert EXEC in result.error
    assert local_sha[:12] in result.error and origin_head[:12] in result.error
    assert "git push origin" in result.error
    assert git(repos_ahead.host, "rev-parse", EXEC) == local_sha
    assert git(repos_ahead.host, "branch", "--list", CALIBRATED) == ""
    assert git(repos_ahead.host, "symbolic-ref", "--short", "HEAD") == "operator-work"


def test_strict_ancestor_calibrated_branch_is_rebuilt_from_the_origin_head(repos_ahead: SimpleNamespace) -> None:
    git(repos_ahead.host, "branch", CALIBRATED, "main")
    origin_head = repos_ahead.origin_head
    _, result = run_stage(repos_ahead)
    assert result.status == StageStatus.SUCCESS
    git(repos_ahead.host, "merge-base", "--is-ancestor", origin_head, CALIBRATED)
    assert git(repos_ahead.host, "rev-parse", EXEC) == git(repos_ahead.host, "rev-parse", CALIBRATED)
    assert git(repos_ahead.host, "symbolic-ref", "--short", "HEAD") == "operator-work"


def test_flow_ending_at_a_failed_review_restores_the_starting_branch(
    repos: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sandbox_executor.flow.pipeline import PipelineEngine
    from sandbox_executor.flow.stages.review import run_review_stage

    ctx = FlowContext(target_worktree=str(repos.host), execution_branch=EXEC, agent="a", model="m")

    def raise_boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("boom")

    def review_then_fail(context: FlowContext):
        monkeypatch.setattr("sandbox_executor.flow.stages.review._run_engine_review_loop", raise_boom)
        with contextlib.suppress(RuntimeError):
            run_review_stage(context)
        assert git(repos.host, "symbolic-ref", "--short", "HEAD") == EXEC
        raise RuntimeError("review failed")

    engine = PipelineEngine(ctx, from_stage="review")
    monkeypatch.setattr("sandbox_executor.flow.stages.review.at_stage_boundary", lambda *_a, **_kw: None)
    monkeypatch.setattr(engine, "execute_stage", lambda _stage: review_then_fail(ctx))
    monkeypatch.setattr("sandbox_executor.flow.pipeline.pre_run_guard_error", lambda *_a, **_kw: None)
    monkeypatch.setattr(engine, "save_checkpoint", lambda *_a, **_kw: None)
    monkeypatch.setattr("sandbox_executor.flow.pipeline.validate_stage_ledger", lambda *_a, **_kw: None)
    engine.run()
    assert git(repos.host, "symbolic-ref", "--short", "HEAD") == "operator-work"


def test_starting_branch_is_restored_with_a_clean_worktree(sync_stage5_ran: SimpleNamespace) -> None:
    assert git(sync_stage5_ran.host, "symbolic-ref", "--short", "HEAD") == "operator-work"
    assert git(sync_stage5_ran.host, "status", "--porcelain") == ""


def test_detached_head_is_restored(repos: SimpleNamespace) -> None:
    sha = git(repos.host, "rev-parse", "main")
    git(repos.host, "checkout", "-q", "--detach", sha)
    run_stage(repos)
    assert subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], cwd=repos.host).returncode != 0
    assert git(repos.host, "rev-parse", "HEAD") == sha


def test_missing_origin_branch_proceeds_from_local_ref(repos: SimpleNamespace) -> None:
    git(repos.host, "push", "-q", "origin", "--delete", EXEC)
    git(repos.host, "update-ref", "-d", f"refs/remotes/origin/{EXEC}")
    _, result = run_stage(repos, skip_push=True)
    assert result.status == StageStatus.SUCCESS
    assert git(repos.host, "rev-parse", EXEC) == git(repos.host, "rev-parse", CALIBRATED)


def test_dry_run_touches_no_ref(repos_ahead: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    before = git(repos_ahead.host, "for-each-ref")
    monkeypatch.setattr("sandbox_executor.flow.stages.calibrate._checkout_execution_branch", lambda *_a, **_kw: None)
    run_stage(repos_ahead, dry_run=True)
    assert git(repos_ahead.host, "for-each-ref") == before
    assert git(repos_ahead.host, "symbolic-ref", "--short", "HEAD") == "operator-work"


def test_recording_the_starting_branch_uses_the_callers_git_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sandbox_executor.flow.calibrate_sync import record_starting_branch

    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def fake(*args: object, **kwargs: object) -> SimpleNamespace:
        calls.append((args, dict(kwargs)))
        return SimpleNamespace(returncode=0, stdout="operator-work\n")

    def forbid_real_git(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("spawned a real git")

    ctx = FlowContext(target_worktree=str(tmp_path), execution_branch=EXEC, agent="a", model="m")
    monkeypatch.setattr("sandbox_executor.flow.calibrate_sync.run_git", forbid_real_git)
    record_starting_branch(ctx, fake)
    assert ctx.starting_branch == "operator-work"
    assert len(calls) == 1


def test_a_detached_head_is_resolved_through_the_callers_git_runner_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sandbox_executor.flow.calibrate_sync import record_starting_branch

    answers = [
        SimpleNamespace(returncode=1, stdout=""),
        SimpleNamespace(returncode=0, stdout="abc123\n"),
        SimpleNamespace(returncode=0, stdout="def456\n"),
    ]
    answer_iter = iter(answers)

    def forbid_real_git(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("spawned a real git")

    ctx = FlowContext(target_worktree=str(tmp_path), execution_branch=EXEC, agent="a", model="m")
    monkeypatch.setattr("sandbox_executor.flow.calibrate_sync.run_git", forbid_real_git)
    record_starting_branch(ctx, lambda *_args, **_kwargs: next(answer_iter))
    assert (ctx.starting_branch, ctx.starting_detached) == ("abc123", True)


def test_a_start_detached_at_the_execution_tip_is_recorded_as_the_branch_and_never_re_detached(
    repos: SimpleNamespace,
) -> None:
    from sandbox_executor.flow.calibrate_sync import record_starting_branch, restore_starting_branch

    git(repos.host, "checkout", "-q", "--detach", EXEC)
    ctx = FlowContext(target_worktree=str(repos.host), execution_branch=EXEC, agent="a", model="m")

    record_starting_branch(ctx)
    assert (ctx.starting_branch, ctx.starting_detached) == (EXEC, False)
    git(repos.host, "symbolic-ref", "HEAD", f"refs/heads/{EXEC}")
    restore_starting_branch(ctx)

    assert git(repos.host, "symbolic-ref", "--short", "HEAD") == EXEC
    assert any("nothing to restore" in line for line in ctx.logs)


def test_restore_starting_branch_names_dirty_paths_without_truncating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sandbox_executor.flow.calibrate_sync import restore_starting_branch

    porcelain = " M src/a.py\nA  src/b.py\n?? tmp.txt\nD  old.py\nA  new.py\n"

    def fake_run_git(args: list[str], **_kwargs: object) -> SimpleNamespace:
        if args == STATUS_ARGS:
            return SimpleNamespace(returncode=0, stdout=porcelain, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("sandbox_executor.flow.calibrate_sync.run_git", fake_run_git)
    ctx = FlowContext(
        target_worktree=str(tmp_path),
        execution_branch=EXEC,
        starting_branch="operator-work",
        agent="a",
        model="m",
    )
    restore_starting_branch(ctx)

    warnings = [line for line in ctx.logs if "uncommitted changes remain" in line]
    assert len(warnings) == 1
    for expected in ("src/a.py", "src/b.py", "tmp.txt", "old.py", "new.py"):
        assert expected in warnings[0]


def test_restore_starting_branch_emits_no_warning_on_clean_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sandbox_executor.flow.calibrate_sync import restore_starting_branch

    def fake_run_git(args: list[str], **_kwargs: object) -> SimpleNamespace:
        if args == STATUS_ARGS:
            return SimpleNamespace(returncode=0, stdout="   \n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("sandbox_executor.flow.calibrate_sync.run_git", fake_run_git)
    ctx = FlowContext(
        target_worktree=str(tmp_path),
        execution_branch=EXEC,
        starting_branch="operator-work",
        agent="a",
        model="m",
    )
    restore_starting_branch(ctx)

    assert not any("uncommitted changes remain" in line for line in ctx.logs)


@pytest.mark.parametrize(("pr_number", "expected_fragment"), [(573, "(#573)"), (None, "PR merged before calibration;")])
def test_sync_execution_ref_skips_deleted_origin_fetch_when_pr_is_merged(
    repos: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    pr_number: int | None,
    expected_fragment: str,
) -> None:
    from sandbox_executor.flow.calibrate_sync import sync_execution_ref
    from sandbox_executor.flow.host_remote import HostRemoteError

    expected_sha = git(repos.host, "rev-parse", EXEC)
    git(repos.host, "push", "-q", "origin", "--delete", EXEC)
    git(repos.host, "update-ref", f"refs/remotes/origin/{EXEC}", expected_sha)

    def fail_fetch(_context: FlowContext, branch: str) -> None:
        raise HostRemoteError("fetch", branch, "origin", "couldn't find remote ref")

    monkeypatch.setattr("sandbox_executor.flow.calibrate_sync._fetch_execution_branch_with_retry", fail_fetch)
    monkeypatch.setattr("sandbox_executor.flow.calibrate_sync._read_pr_state", lambda _ctx: ("MERGED", pr_number))
    ctx = FlowContext(target_worktree=str(repos.host), execution_branch=EXEC, agent="a", model="m", skip_push=False)

    assert sync_execution_ref(ctx) == expected_sha
    assert any("PR merged before calibration" in line and expected_fragment in line for line in ctx.logs)


@pytest.mark.parametrize("pr_state_result", [("OPEN", 573), ("CLOSED", 573), ("", None)])
def test_sync_execution_ref_raises_for_non_merged_pr_with_stale_remote_ref(
    repos: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    pr_state_result: tuple[str, int | None],
) -> None:
    from sandbox_executor.flow.calibrate_rebuild import CalibrationSyncError
    from sandbox_executor.flow.calibrate_sync import sync_execution_ref
    from sandbox_executor.flow.host_remote import HostRemoteError

    expected_sha = git(repos.host, "rev-parse", EXEC)
    git(repos.host, "push", "-q", "origin", "--delete", EXEC)
    git(repos.host, "update-ref", f"refs/remotes/origin/{EXEC}", expected_sha)

    def fail_fetch(_context: FlowContext, branch: str) -> None:
        raise HostRemoteError("fetch", branch, "origin", "couldn't find remote ref")

    monkeypatch.setattr("sandbox_executor.flow.calibrate_sync._fetch_execution_branch_with_retry", fail_fetch)
    monkeypatch.setattr("sandbox_executor.flow.calibrate_sync._read_pr_state", lambda _ctx: pr_state_result)
    ctx = FlowContext(target_worktree=str(repos.host), execution_branch=EXEC, agent="a", model="m", skip_push=False)

    with pytest.raises(CalibrationSyncError, match=f"could not fetch origin/{EXEC}"):
        sync_execution_ref(ctx)


def test_sync_and_publish_calibration_for_merged_pr_pushes_only_calibrated_branch(
    repos: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sandbox_executor.flow.calibrate_sync import (
        prepare_calibrated_branch,
        publish_calibration,
        sync_execution_ref,
    )
    from sandbox_executor.flow.host_remote import HostRemoteError

    expected_sha = git(repos.host, "rev-parse", EXEC)
    git(repos.host, "push", "-q", "origin", "--delete", EXEC)
    git(repos.host, "update-ref", f"refs/remotes/origin/{EXEC}", expected_sha)

    def fail_fetch(_context: FlowContext, branch: str) -> None:
        raise HostRemoteError("fetch", branch, "origin", "couldn't find remote ref")

    monkeypatch.setattr("sandbox_executor.flow.calibrate_sync._fetch_execution_branch_with_retry", fail_fetch)
    monkeypatch.setattr("sandbox_executor.flow.calibrate_sync._read_pr_state", lambda _ctx: ("MERGED", 573))
    ctx = FlowContext(target_worktree=str(repos.host), execution_branch=EXEC, agent="a", model="m", skip_push=False)

    start_sha = sync_execution_ref(ctx)
    assert start_sha == expected_sha
    assert prepare_calibrated_branch(ctx, start_sha) is True
    git(repos.host, "checkout", "-q", CALIBRATED)
    cal_sha = commit_file(repos.host, "cal-report.md")
    ctx.calibrated_branch = CALIBRATED

    assert publish_calibration(ctx) is True
    assert git(repos.host, "ls-remote", "origin", f"refs/heads/{CALIBRATED}").startswith(cal_sha)
    assert git(repos.host, "ls-remote", "origin", f"refs/heads/{EXEC}") == ""


@pytest.mark.parametrize(
    "sub_branch",
    [
        "I-1-x/P-2-y/P-2-y-1/E-4-w/_",
        "I-1-x/P-2-y/P-2-y-1/P-2-y-1-1/E-5-v/_",
        "I-1-x--1-part/P-4-a/E-5-b/_",
    ],
)
def test_starting_on_sub_intent_branch_records_parent_execution_branch(repos: SimpleNamespace, sub_branch: str) -> None:
    from sandbox_executor.flow.calibrate_sync import record_starting_branch, restore_starting_branch

    git(repos.host, "checkout", "-qb", sub_branch, EXEC)
    ctx = FlowContext(target_worktree=str(repos.host), execution_branch=EXEC, agent="a", model="m")

    record_starting_branch(ctx)
    assert (ctx.starting_branch, ctx.starting_detached) == (EXEC, False)

    git(repos.host, "checkout", "-q", EXEC)
    restore_starting_branch(ctx)
    assert git(repos.host, "symbolic-ref", "--short", "HEAD") == EXEC


def test_checkout_execution_branch_normalizes_preexisting_sub_intent_starting_branch(repos: SimpleNamespace) -> None:
    from sandbox_executor.flow.stages.branch_checkout import _checkout_execution_branch

    sub_branch = "I-1-x/P-2-y/P-2-y-1/E-4-w/_"
    git(repos.host, "checkout", "-qb", sub_branch, EXEC)
    ctx = FlowContext(
        target_worktree=str(repos.host),
        intent_branch="I-1-x/_",
        execution_branch=EXEC,
        starting_branch=sub_branch,
        agent="a",
        model="m",
    )

    assert _checkout_execution_branch(ctx) is None
    assert ctx.starting_branch == EXEC
    assert git(repos.host, "symbolic-ref", "--short", "HEAD") == EXEC


@pytest.mark.parametrize("intent_branch", ["I-1-x/P-2-y/P-2-y-1/_", None])
def test_child_flow_starting_on_parent_execution_branch_restores_parent(
    repos: SimpleNamespace, intent_branch: str | None
) -> None:
    from sandbox_executor.flow.calibrate_sync import record_starting_branch, restore_starting_branch

    child_exec = "I-1-x/P-2-y/P-2-y-1/E-4-w/_"
    git(repos.host, "branch", child_exec, EXEC)
    git(repos.host, "checkout", "-q", EXEC)
    ctx = FlowContext(
        target_worktree=str(repos.host),
        intent_branch=intent_branch,
        execution_branch=child_exec,
        agent="a",
        model="m",
    )

    record_starting_branch(ctx)
    assert ctx.starting_branch == EXEC

    git(repos.host, "checkout", "-q", child_exec)
    restore_starting_branch(ctx)
    assert git(repos.host, "symbolic-ref", "--short", "HEAD") == EXEC


@pytest.mark.parametrize("outside_branch", ["operator-work", "I-999-other/P-1-a/E-2-b/_"])
def test_starting_on_outside_branch_still_restores_outside_branch(repos: SimpleNamespace, outside_branch: str) -> None:
    if outside_branch != "operator-work":
        git(repos.host, "checkout", "-qb", outside_branch, "main")
    else:
        git(repos.host, "checkout", "-q", outside_branch)

    _, result = run_stage(repos)

    assert result.status == StageStatus.SUCCESS
    assert git(repos.host, "symbolic-ref", "--short", "HEAD") == outside_branch


def test_sync_and_calibrate_commits_pending_ledger_rows_and_preserves_user_files(repos: SimpleNamespace) -> None:
    git(repos.host, "checkout", "-q", EXEC)
    ledger_path = repos.host / LEDGER_REL
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    pending_row = json.dumps({"execution_id": "E-3-z", "action": "ACT-PENDING"})
    ledger_path.write_text(f"{pending_row}\n", encoding="utf-8")
    (repos.host / "exec.txt").write_text("user uncommitted edit\n", encoding="utf-8")
    (repos.host / "user-notes.txt").write_text("keep my untracked notes\n", encoding="utf-8")

    _, result = run_stage(repos)

    assert result.status == StageStatus.SUCCESS
    assert git(repos.host, "symbolic-ref", "--short", "HEAD") == EXEC
    assert pending_row in git(repos.host, "show", f"{EXEC}:{LEDGER_REL}")
    assert pending_row in git(repos.host, "show", f"origin/{EXEC}:{LEDGER_REL}")
    assert (repos.host / "exec.txt").read_text(encoding="utf-8") == "user uncommitted edit\n"
    assert (repos.host / "user-notes.txt").read_text(encoding="utf-8") == "keep my untracked notes\n"
