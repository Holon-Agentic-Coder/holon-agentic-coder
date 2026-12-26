from __future__ import annotations

import json
from pathlib import Path

import pytest
from sandbox_executor.flow import FlowContext, host_remote
from sandbox_executor.flow.execution_publish import publish_with_first_row
from sandbox_executor.flow.execution_recovery import RECOVERY_BRANCH_PREFIX, _pin, _push_reusable_execution
from sandbox_executor.flow.host_remote import HostRemoteError, publish_new_child_branches
from sandbox_executor.flow.partial_salvage import SalvageError, _publish_partial
from sandbox_executor.flow.review import resolver
from sandbox_executor.flow.review.resolver import ResolverInput, ResolverOutcome
from sandbox_executor.flow.stages.execute_amend import _push_continued_branch
from sandbox_executor.git import run_git
from sandbox_executor.plan_ledger_agent_edit import (
    PLAN_LEDGER_AGENT_EDIT,
    plan_ledger_row_edits,
    range_plan_ledger_refusal,
)
from sandbox_executor.review_report import FindingDisposition, FindingRow
from sandbox_executor.review_target import ReviewTarget

from tests.flow.helpers import _configure_identity, _git
from tests.flow.sleep_patch import time_with_sleep
from tests.test_review_loop import _real_git, _seed_local_remote

PLANS = "holon-knowledge/ledger/plans.jsonl"
EXECUTIONS = "holon-knowledge/ledger/executions.jsonl"
PENDING_PLANS = "holon-knowledge/ledger/pending/plans/I-1-x.jsonl"
PLAN_PREFIX = "I-1-x/P-1-plan"
PLAN_BRANCH = f"{PLAN_PREFIX}/_"
EXECUTION_BRANCH = f"{PLAN_PREFIX}/E-1-exec/_"
PLAN_ROW = {"intent_branch": "I-1-x/_", "plan_id": "P-1-plan", "ledger_revision": 1, "touch_set": ["src/app.py"]}
FORGED_ROW = {**PLAN_ROW, "ledger_revision": 9, "touch_set": ["src/app.py", "src/anything.py"]}
AMENDED_SUMMARY = {"entry_type": "summary", "execution_id": "E-1-exec", "plan_branch": PLAN_BRANCH, "status": "success"}
FINDING = FindingRow(
    id="F1", severity="important", path="src/app.py", line=1, reviewers=(1,), summary="fix", recommendation="fix"
)
APPLIED = FindingDisposition(
    id="F1", severity="important", path="src/app.py", line=1, summary="fix", disposition="applied"
)


def _write(repo: Path, files: dict[str, str]) -> None:
    for rel_path, text in files.items():
        (repo / rel_path).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel_path).write_text(text, encoding="utf-8")


def _commit(repo: Path, files: dict[str, str], message: str = "change") -> str:
    _write(repo, files)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


def _append_row(repo: Path, rel_path: str, row: dict) -> dict[str, str]:
    current = (repo / rel_path).read_text(encoding="utf-8") if (repo / rel_path).exists() else ""
    return {rel_path: current + json.dumps(row) + "\n"}


def _remote_head(remote: Path, branch: str) -> str:
    found = run_git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=str(remote), check=False)
    return found.stdout.strip() if found.returncode == 0 else ""


@pytest.mark.parametrize(
    ("before", "after", "edited"),
    [
        pytest.param("a\n", "a\nb\n", True, id="row-added"),
        pytest.param("a\nb\n", "a\nc\n", True, id="row-changed"),
        pytest.param("a\nb\n", "a\n", True, id="row-removed"),
        pytest.param("a\nb\n", "  a  \n\n b\n", False, id="whitespace-only"),
        pytest.param("", "a\n", True, id="file-was-missing"),
        pytest.param("a\n", "a\n{not json\n", True, id="malformed-line-added"),
        pytest.param("a\nb\n", "b\na\n", False, id="rows-reordered"),
    ],
)
def test_plan_ledger_row_edits_compares_the_rows_of_a_file(before: str, after: str, edited: bool) -> None:
    assert plan_ledger_row_edits(before, after) is edited


@pytest.fixture
def seeded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, str]:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    remote, seed = _seed_local_remote(tmp_path)
    _configure_identity(seed)
    head = _commit(seed, {PLANS: json.dumps(PLAN_ROW) + "\n", "src/app.py": "x = 1\n"}, "plan row")
    _real_git(seed, "push", "-q", "origin", "main")
    return remote, seed, head


def _forge(repo: Path, ledger_path: str) -> str:
    forged_fix = {**_append_row(repo, ledger_path, FORGED_ROW), "src/app.py": "x = 2\n"}
    return _commit(repo, forged_fix, "agent fix")


@pytest.mark.parametrize("ledger_path", [PLANS, PENDING_PLANS])
def test_a_resolver_commit_with_a_forged_plan_row_is_refused_before_the_host_push(
    seeded: tuple[Path, Path, str], ledger_path: str
) -> None:
    remote, seed, base = seeded
    context = FlowContext(target_worktree=str(seed))
    target = ReviewTarget(raw="main", head_branch="main", head_sha=base)

    def agent(**_kwargs: object) -> ResolverOutcome:
        forged_head = _forge(seed, ledger_path)
        return ResolverOutcome(dispositions=(APPLIED,), head_sha=forged_head, pushed=True)

    outcome = resolver._run_resolver_pass(context, target, 1, ResolverInput(findings=(FINDING,)), agent)
    pushed, error = resolver._push_resolver_head(context, target, outcome.head_sha, None)

    assert outcome.pushed is False and outcome.dispositions == ()
    assert outcome.error is not None and PLAN_LEDGER_AGENT_EDIT in outcome.error and ledger_path in outcome.error
    assert pushed is False and error is not None and PLAN_LEDGER_AGENT_EDIT in error
    assert _remote_head(remote, "main") == base


def test_a_resolver_commit_without_plan_rows_still_reaches_origin(seeded: tuple[Path, Path, str]) -> None:
    remote, seed, base = seeded
    context = FlowContext(target_worktree=str(seed))
    target = ReviewTarget(raw="main", head_branch="main", head_sha=base)
    head = _commit(seed, {"src/app.py": "x = 3\n"}, "agent fix")

    assert resolver._push_resolver_head(context, target, head, None) == (True, None)
    assert _remote_head(remote, "main") == head


def _commit_in_container(seed: Path, head: str, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str | None]:
    from sandbox_executor.entrypoint import review_loop
    from sandbox_executor.entrypoint.review_loop import CommitOptions, _commit_resolution

    monkeypatch.setattr(review_loop, "_verify_before_push", lambda *args, **kwargs: (True, True, None))
    _updated, new_head, _lint, _tests, error = _commit_resolution(
        str(seed), "main", 1, (APPLIED,), CommitOptions(pre_resolver_head=head, intent_data={"branch": "I-1-x"})
    )
    return new_head, error


@pytest.mark.parametrize("ledger_path", [PLANS, PENDING_PLANS])
def test_an_in_container_forged_plan_row_only_warns_and_the_host_refuses_the_push(
    seeded: tuple[Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    ledger_path: str,
) -> None:
    _remote, seed, head = seeded
    _forge(seed, ledger_path)

    new_head, error = _commit_in_container(seed, head, monkeypatch)

    assert error is None and new_head != head
    assert f"warning: {PLAN_LEDGER_AGENT_EDIT}" in capsys.readouterr().err
    refusal = range_plan_ledger_refusal(str(seed), head, new_head)
    assert refusal is not None and refusal.startswith(PLAN_LEDGER_AGENT_EDIT) and ledger_path in refusal


def test_an_uncommitted_plan_row_edit_in_the_container_only_warns_and_the_host_refuses_the_push(
    seeded: tuple[Path, Path, str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _remote, seed, head = seeded
    _write(seed, {**_append_row(seed, PLANS, FORGED_ROW), "src/app.py": "x = 2\n"})

    new_head, error = _commit_in_container(seed, head, monkeypatch)

    assert error is None and new_head != head
    assert f"warning: {PLAN_LEDGER_AGENT_EDIT}" in capsys.readouterr().err
    refusal = range_plan_ledger_refusal(str(seed), head, new_head)
    assert refusal is not None and refusal.startswith(PLAN_LEDGER_AGENT_EDIT)


@pytest.fixture
def executor_repos(flow_repos: tuple[Path, Path]) -> tuple[Path, Path]:
    host, origin = flow_repos
    _configure_identity(host)
    _git(host, "checkout", "-q", "-B", PLAN_BRANCH, "main")
    _commit(host, _append_row(host, PLANS, PLAN_ROW), "plan row")
    _git(host, "push", "-q", "origin", f"{PLAN_BRANCH}:{PLAN_BRANCH}")
    _git(host, "fetch", "-q", "origin", f"+refs/heads/{PLAN_BRANCH}:refs/remotes/origin/{PLAN_BRANCH}")
    _git(host, "checkout", "-q", "-B", EXECUTION_BRANCH, PLAN_BRANCH)
    _commit(host, {"src/app.py": "x = 1\n"}, "executor change")
    return host, origin


def test_an_execution_branch_with_a_forged_plan_row_is_refused_before_any_push(
    executor_repos: tuple[Path, Path],
) -> None:
    host, origin = executor_repos
    _commit(host, _append_row(host, PENDING_PLANS, FORGED_ROW), "agent row")
    clean = f"{PLAN_PREFIX}/E-2-clean/_"
    _git(host, "branch", clean, PLAN_BRANCH)

    with pytest.raises(HostRemoteError) as refused:
        publish_new_child_branches(str(host), PLAN_PREFIX, "E", set())

    assert "refusing to push: " in refused.value.detail and PLAN_LEDGER_AGENT_EDIT in refused.value.detail
    assert _remote_head(origin, EXECUTION_BRANCH) == ""
    assert _remote_head(origin, clean) == ""


def test_an_execution_branch_that_merged_the_published_target_publishes(executor_repos: tuple[Path, Path]) -> None:
    host, origin = executor_repos
    _git(host, "checkout", "-q", "main")
    _commit(host, _append_row(host, PLANS, {**PLAN_ROW, "plan_id": "P-9-other"}), "other plan on main")
    _git(host, "push", "-q", "origin", "main")
    _git(host, "fetch", "-q", "origin", "+refs/heads/main:refs/remotes/origin/main")
    main_rows = (host / PLANS).read_text(encoding="utf-8")
    _git(host, "checkout", "-q", EXECUTION_BRANCH)
    run_git(["merge", "-q", "--no-edit", "--no-ff", "origin/main"], cwd=str(host), check=False)
    _write(host, {PLANS: main_rows + json.dumps(PLAN_ROW) + "\n"})
    _git(host, "add", PLANS)
    _git(host, "commit", "-q", "--no-edit")

    assert publish_new_child_branches(str(host), PLAN_PREFIX, "E", set()) == [EXECUTION_BRANCH]
    assert _remote_head(origin, EXECUTION_BRANCH) == _git(host, "rev-parse", EXECUTION_BRANCH)


def test_a_merge_that_adds_a_row_of_an_unpublished_side_is_refused(executor_repos: tuple[Path, Path]) -> None:
    host, _origin = executor_repos
    base = _git(host, "rev-parse", EXECUTION_BRANCH)
    _git(host, "checkout", "-q", "-b", "agent-side", EXECUTION_BRANCH)
    _commit(host, _append_row(host, PLANS, FORGED_ROW), "agent row on a side branch")
    _git(host, "checkout", "-q", EXECUTION_BRANCH)
    _git(host, "merge", "-q", "--no-edit", "--no-ff", "agent-side")
    head = _git(host, "rev-parse", "HEAD")

    refusal = range_plan_ledger_refusal(str(host), base, head)

    assert refusal is not None and refusal.startswith(PLAN_LEDGER_AGENT_EDIT) and PLANS in refusal


def test_a_forged_remote_tracking_ref_does_not_publish_an_agent_plan_row(executor_repos: tuple[Path, Path]) -> None:
    host, origin = executor_repos
    forged = _commit(host, _append_row(host, PENDING_PLANS, FORGED_ROW), "agent row")
    _git(host, "update-ref", "refs/remotes/origin/agent-forged", forged)

    with pytest.raises(HostRemoteError) as refused:
        publish_new_child_branches(str(host), PLAN_PREFIX, "E", set())

    assert PLAN_LEDGER_AGENT_EDIT in refused.value.detail
    assert _remote_head(origin, EXECUTION_BRANCH) == ""


def test_a_merge_of_a_side_behind_a_forged_remote_tracking_ref_is_refused(executor_repos: tuple[Path, Path]) -> None:
    host, _origin = executor_repos
    base = _git(host, "rev-parse", EXECUTION_BRANCH)
    _git(host, "checkout", "-q", "-b", "agent-side", EXECUTION_BRANCH)
    side = _commit(host, _append_row(host, PLANS, FORGED_ROW), "agent row on a side branch")
    _git(host, "update-ref", "refs/remotes/origin/agent-side", side)
    _git(host, "checkout", "-q", EXECUTION_BRANCH)
    _git(host, "merge", "-q", "--no-edit", "--no-ff", "agent-side")

    refusal = range_plan_ledger_refusal(str(host), base, _git(host, "rev-parse", "HEAD"))

    assert refusal is not None and refusal.startswith(PLAN_LEDGER_AGENT_EDIT) and PLANS in refusal


def test_a_continued_branch_whose_engine_row_is_on_origin_publishes(executor_repos: tuple[Path, Path]) -> None:
    host, origin = executor_repos
    engine_row = {**PLAN_ROW, "ledger_revision": 2, "touch_set": ["src/app.py", "tests/test_app.py"]}
    _commit(host, _append_row(host, PLANS, engine_row), "engine correction row")
    _git(host, "push", "-q", "origin", f"{EXECUTION_BRANCH}:{EXECUTION_BRANCH}")
    _git(host, "fetch", "-q", "origin", f"+refs/heads/{EXECUTION_BRANCH}:refs/remotes/origin/{EXECUTION_BRANCH}")
    amended = _commit(host, {"tests/test_app.py": "def test_x():\n    pass\n"}, "amended run")

    assert publish_new_child_branches(str(host), PLAN_PREFIX, "E", set()) == [EXECUTION_BRANCH]
    assert _remote_head(origin, EXECUTION_BRANCH) == amended


def test_a_forged_plan_row_is_never_republished_or_pinned_on_origin(executor_repos: tuple[Path, Path]) -> None:
    host, origin = executor_repos
    forged = _commit(host, _append_row(host, PLANS, FORGED_ROW), "agent row")
    context = FlowContext(target_worktree=str(host))

    branch, error = _push_reusable_execution(context, EXECUTION_BRANCH, f"refs/heads/{EXECUTION_BRANCH}", "local")
    kept = _pin(str(host), EXECUTION_BRANCH)

    assert branch == EXECUTION_BRANCH and error is not None and PLAN_LEDGER_AGENT_EDIT in error
    assert kept is not None and kept.sha == forged and kept.remote_branch is None
    assert _remote_head(origin, EXECUTION_BRANCH) == ""
    assert _remote_head(origin, f"{RECOVERY_BRANCH_PREFIX}E-1-exec") == ""


def test_a_partial_salvage_first_push_refuses_a_forged_plan_row(executor_repos: tuple[Path, Path]) -> None:
    host, origin = executor_repos
    _commit(host, _append_row(host, PENDING_PLANS, FORGED_ROW), "agent row")
    context = FlowContext(target_worktree=str(host))

    error = publish_with_first_row(context, EXECUTION_BRANCH, lambda: {"execution_id": "E-1-exec"})

    assert error is not None and PLAN_LEDGER_AGENT_EDIT in error
    assert _remote_head(origin, EXECUTION_BRANCH) == ""


def _continued_branch_on_origin(host: Path, engine_rows: dict[str, str]) -> str:
    if engine_rows:
        _commit(host, engine_rows, "engine row")
    _git(host, "push", "-q", "origin", f"{EXECUTION_BRANCH}:{EXECUTION_BRANCH}")
    _git(host, "fetch", "-q", "origin", f"+refs/heads/{EXECUTION_BRANCH}:refs/remotes/origin/{EXECUTION_BRANCH}")
    return _git(host, "rev-parse", EXECUTION_BRANCH)


def test_a_continued_branch_push_refuses_a_forged_plan_row(executor_repos: tuple[Path, Path]) -> None:
    host, origin = executor_repos
    published = _continued_branch_on_origin(host, {})
    _commit(
        host,
        {**_append_row(host, PLANS, FORGED_ROW), **_append_row(host, EXECUTIONS, AMENDED_SUMMARY)},
        "amended run with an agent row",
    )

    error = _push_continued_branch(FlowContext(target_worktree=str(host)), str(host), EXECUTION_BRANCH)

    assert error is not None and f"refusing to push: {PLAN_LEDGER_AGENT_EDIT}" in error
    assert _remote_head(origin, EXECUTION_BRANCH) == published


def test_a_continued_branch_push_over_an_engine_row_on_origin_publishes(executor_repos: tuple[Path, Path]) -> None:
    host, origin = executor_repos
    engine_row = {**PLAN_ROW, "ledger_revision": 2, "touch_set": ["src/app.py", "tests/test_app.py"]}
    _continued_branch_on_origin(host, _append_row(host, PLANS, engine_row))
    amended = _commit(
        host,
        {"tests/test_app.py": "def test_x():\n    pass\n", **_append_row(host, EXECUTIONS, AMENDED_SUMMARY)},
        "amended run",
    )

    assert _push_continued_branch(FlowContext(target_worktree=str(host)), str(host), EXECUTION_BRANCH) is None
    assert _remote_head(origin, EXECUTION_BRANCH) == amended


def test_a_partial_salvage_of_a_published_branch_refuses_a_forged_plan_row(executor_repos: tuple[Path, Path]) -> None:
    host, origin = executor_repos
    published = _continued_branch_on_origin(host, {})
    salvaged = _commit(host, _append_row(host, PENDING_PLANS, FORGED_ROW), "execute: E-1-exec partial work")
    context = FlowContext(target_worktree=str(host))

    with pytest.raises(SalvageError) as refused:
        _publish_partial(context, (EXECUTION_BRANCH, "E-1-exec"), salvaged, PLAN_PREFIX, lambda: AMENDED_SUMMARY)

    assert PLAN_LEDGER_AGENT_EDIT in str(refused.value)
    assert _remote_head(origin, EXECUTION_BRANCH) == published


def test_a_local_plan_ref_moved_onto_a_forged_row_does_not_publish_it(executor_repos: tuple[Path, Path]) -> None:
    host, origin = executor_repos
    forged = _commit(host, _append_row(host, PENDING_PLANS, FORGED_ROW), "agent row")
    _git(host, "update-ref", f"refs/heads/{PLAN_BRANCH}", forged)

    with pytest.raises(HostRemoteError) as refused:
        publish_new_child_branches(str(host), PLAN_PREFIX, "E", set())

    assert PLAN_LEDGER_AGENT_EDIT in refused.value.detail
    assert _remote_head(origin, EXECUTION_BRANCH) == ""


def test_a_transient_origin_listing_failure_is_retried_not_refused(
    executor_repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    host, origin = executor_repos
    listings: list[str] = []

    def flaky_listing(args: list[str], **kwargs: object) -> object:
        if args[0] == "ls-remote":
            listings.append(args[0])
            if len(listings) == 1:
                raise TimeoutError("git ls-remote timed out")
        return run_git(args, **kwargs)

    monkeypatch.setattr(host_remote, "run_git", flaky_listing)
    monkeypatch.setattr(host_remote, "time", time_with_sleep(lambda _seconds: None))

    assert publish_new_child_branches(str(host), PLAN_PREFIX, "E", set()) == [EXECUTION_BRANCH]
    assert len(listings) == 2 and _remote_head(origin, EXECUTION_BRANCH) == _git(host, "rev-parse", EXECUTION_BRANCH)


def test_an_origin_listing_that_keeps_failing_is_a_remote_error_not_a_refusal(
    executor_repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    host, origin = executor_repos

    def failing_listing(args: list[str], **kwargs: object) -> object:
        listed = ["ls-remote", "--heads", "--", "nowhere"] if args[0] == "ls-remote" else args
        return run_git(listed, **kwargs)

    monkeypatch.setattr(host_remote, "run_git", failing_listing)

    with pytest.raises(HostRemoteError) as failed:
        publish_new_child_branches(str(host), PLAN_PREFIX, "E", set())

    assert failed.value.operation == "ls-remote" and "refusing to push" not in failed.value.detail
    assert _remote_head(origin, EXECUTION_BRANCH) == ""
