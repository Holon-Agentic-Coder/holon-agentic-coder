from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor import git_flow, git_flow_worktrees
from sandbox_executor.agent_runner import SANDBOX_WORKSPACE_MOUNT
from sandbox_executor.entrypoint.execution_workspace import validate_mounted_workspace
from sandbox_executor.entrypoint.executor import pre_push as executor_pre_push
from sandbox_executor.entrypoint.executor import seams
from sandbox_executor.git import GitRepository
from sandbox_executor.launcher import mounts as mounts_module

from tests.env_file_capture import DockerEnvFileRecorder
from tests.shallow_wrapper_helpers import checked_git
from tests.test_host_worktree_sandbox import _worktrees, create_flow_worktree, prepare_sandbox_repo

# why: a child process plays the review-loop container so it can die with the OOM-kill exit code before any cleanup
_OOM_KILLED_REVIEW_CONTAINER_SNIPPET = """
import os
from sandbox_executor.entrypoint.review_loop_prepare import _prepare_workspace
ws = os.environ["HOLON_TARGET_WORKTREE"]
print("HEAD", _prepare_workspace(ws, "flow-demo").head_sha, flush=True)
with open(os.path.join(ws, "README.md"), "a") as f:
    f.write("uncommitted edit\\n")
with open(os.path.join(ws, "notes.txt"), "w") as f:
    f.write("untracked scratch\\n")
os.makedirs(os.path.join(ws, "tmp", "review", "iter-1"), exist_ok=True)
with open(os.path.join(ws, "tmp", "review", "iter-1", "pytest.log"), "w") as f:
    f.write("1 passed\\n")
os._exit(137)
"""


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> Path:
    return prepare_sandbox_repo(tmp_path, monkeypatch, tmp_path_factory)


@pytest.fixture
def flow_worktree(repo: Path) -> Path:
    return create_flow_worktree(repo)


def test_b_entrypoint_prepares_the_mounted_worktree_without_any_destructive_git_command(
    flow_worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sandbox_executor.entrypoint import review_loop_prepare

    (flow_worktree / "README.md").write_text("dirty edit\n", encoding="utf-8")
    (flow_worktree / "untracked.txt").write_text("keep me\n", encoding="utf-8")
    calls: list[list[str]] = []
    real_run_cmd = review_loop_prepare.run_cmd

    def spy(args, *a, **k):
        calls.append(list(args))
        return real_run_cmd(args, *a, **k)

    with monkeypatch.context() as mp:
        mp.setattr(review_loop_prepare, "run_cmd", spy)
        target = review_loop_prepare._prepare_workspace(str(flow_worktree), "flow-demo")

    assert target.head_sha == checked_git(flow_worktree, "rev-parse", "HEAD")
    verbs = {c[1] for c in calls if c[0] == "git"}
    assert verbs.isdisjoint({"clone", "fetch", "reset", "clean", "checkout", "pull"}), calls
    assert (flow_worktree / "README.md").read_text(encoding="utf-8") == "dirty edit\n"
    assert (flow_worktree / "untracked.txt").read_text(encoding="utf-8") == "keep me\n"


def test_c_d_container_writes_are_on_the_host_at_once_and_survive_an_abrupt_exit(flow_worktree: Path) -> None:
    head = checked_git(flow_worktree, "rev-parse", "HEAD")
    env = {
        **os.environ,
        "HOLON_TARGET_WORKTREE": str(flow_worktree),
        "PYTHONPATH": os.pathsep.join(p for p in sys.path if p),
    }

    result = subprocess.run(
        [sys.executable, "-c", _OOM_KILLED_REVIEW_CONTAINER_SNIPPET],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    assert result.returncode == 137, result.stderr
    assert f"HEAD {head}" in result.stdout
    assert (flow_worktree / "README.md").read_text(encoding="utf-8") == "seed\nuncommitted edit\n"
    assert (flow_worktree / "notes.txt").read_text(encoding="utf-8") == "untracked scratch\n"
    assert (flow_worktree / "tmp" / "review" / "iter-1" / "pytest.log").read_text(encoding="utf-8") == "1 passed\n"
    assert checked_git(flow_worktree, "rev-parse", "HEAD") == head
    assert checked_git(flow_worktree, "diff", "--name-only") == "README.md"
    untracked = checked_git(flow_worktree, "ls-files", "--others").splitlines()
    assert sorted(untracked) == ["notes.txt", "tmp/review/iter-1/pytest.log"]


def test_e_reviewer_artifacts_live_under_the_git_ignored_tmp_review_root() -> None:
    from sandbox_executor.review_ensemble import REVIEW_ROOT_REL, reviewer_report_rel

    assert REVIEW_ROOT_REL == "tmp/review"
    assert reviewer_report_rel(4, 2) == "tmp/review/iter-4/reviewer-2/report.md"
    gitignore = Path(__file__).resolve().parents[3] / ".gitignore"
    assert "tmp/" in gitignore.read_text(encoding="utf-8").splitlines()


def test_f_review_loop_dispatch_runs_one_docker_run_with_no_volume_and_no_root_init(
    flow_worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sandbox_executor.cli import run_docker_container

    docker_calls: list[list[str]] = []
    real_run = subprocess.run
    real_which = shutil.which

    def record(cmd, *args, **kwargs):
        if cmd and cmd[0] == "docker":
            docker_calls.append(list(cmd))
            return SimpleNamespace(returncode=0)
        return real_run(cmd, *args, **kwargs)

    env = {key: value for key, value in os.environ.items() if key in ("PATH", "HOME") or key.startswith("GIT_")}
    with monkeypatch.context() as mp:
        for key in list(os.environ):
            if key not in env:
                mp.delenv(key, raising=False)
        mp.setattr(mounts_module, "get_agent_session_mounts", lambda *a, **k: [])
        mp.setattr(subprocess, "run", record)
        mp.setattr(shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else real_which(name))
        code = run_docker_container(
            "review-loop",
            "holon/agent-claude",
            ["flow-demo", "claude-agent", "opus"],
            agent_id="claude",
            target_worktree=str(flow_worktree),
        )

    assert code == 0
    (argv,) = docker_calls
    assert argv[:2] == ["docker", "run"]
    assert "volume" not in argv
    assert "chown" not in argv
    assert "root" not in argv
    assert f"{flow_worktree}:{SANDBOX_WORKSPACE_MOUNT}" in argv
    sources = [argv[i + 1].split(":", 1)[0] for i, token in enumerate(argv) if token == "-v"]
    assert sources and all(os.path.isabs(source) for source in sources), sources


def test_h_the_resolver_commits_its_fix_but_never_the_host_loops_uncommitted_ledger_rows(
    flow_worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sandbox_executor.entrypoint import review_loop
    from sandbox_executor.review_report import FindingDisposition

    ledger = flow_worktree / "holon-knowledge" / "ledger" / "executions.jsonl"
    ledger.parent.mkdir(parents=True)
    ledger.write_text('{"action_id": "ACT-1"}\n', encoding="utf-8")
    checked_git(flow_worktree, "add", "-A")
    checked_git(flow_worktree, "commit", "-qm", "seed ledger")
    uncommitted_host_loop_row = '{"action_id": "ACT-HOST"}\n'
    with ledger.open("a", encoding="utf-8") as f:
        f.write(uncommitted_host_loop_row)
    (flow_worktree / "fix.py").write_text("FIXED = True\n", encoding="utf-8")
    applied = FindingDisposition("R1-F1", "important", "fix.py", 1, "s", disposition="applied")

    with monkeypatch.context() as mp:
        mp.setattr(review_loop, "_verify_before_push", lambda *a, **k: (True, True, None))
        result = review_loop._commit_resolution(
            str(flow_worktree), "flow-demo", 1, (applied,), review_loop.CommitOptions()
        )

    assert result[4] is None, result
    assert checked_git(flow_worktree, "show", "--name-only", "--format=", "HEAD") == "fix.py"
    assert checked_git(flow_worktree, "status", "--porcelain") == "M holon-knowledge/ledger/executions.jsonl"


@pytest.mark.parametrize("dispatched", [True, False])
def test_h_a_host_dispatched_pass_appends_its_ledger_rows_to_container_scratch(
    flow_worktree: Path, tmp_path: Path, dispatched: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sandbox_executor.entrypoint import review_loop, review_loop_prepare
    from sandbox_executor.review_target import ReviewTarget

    runner_args = ["--agent=claude-agent", "--model=claude-fable-5-2"]
    argv = ["review_loop", "flow-demo", *runner_args, f"--target-worktree={flow_worktree}", "--skip-post", "--dry-run"]
    if dispatched:
        argv.append(f"--result-file={tmp_path / 'result.json'}")
    prepared = ReviewTarget(raw="flow-demo", head_branch="flow-demo", head_sha="a" * 40)
    captured_kwargs: list[dict[str, object]] = []

    def fake_run_review_loop(*args, **kwargs):
        captured_kwargs.append(kwargs)
        return {"consensus": {}}

    with monkeypatch.context() as mp:
        mp.setattr(sys, "argv", argv)
        mp.setattr(review_loop_prepare, "_prepare_workspace", lambda *a, **k: prepared)
        mp.setattr(review_loop, "check_and_resolve_stage_conflicts", lambda *a, **k: None)
        mp.setattr(review_loop, "run_review_loop", fake_run_review_loop)
        with pytest.raises(SystemExit):
            review_loop.main()

    assert len(captured_kwargs) == 1
    assert captured_kwargs[0]["ledger_file"] == ("/tmp/holon-review-executions.jsonl" if dispatched else None)


def _remove_argv_pair(argv: list[str], pair: list[str]) -> list[str]:
    for idx in range(len(argv) - 1):
        if argv[idx : idx + 2] == pair:
            return argv[:idx] + argv[idx + 2 :]
    raise AssertionError(f"expected pair {pair} in docker argv: {argv}")


_FAKE_WORKTREE_MOUNTS = ["-v", "/work/flow-demo:/sandbox", "-v", "/work/repo/.git/config:/work/repo/.git/config:ro"]


def _docker_runs(
    monkeypatch: pytest.MonkeyPatch,
    role: str,
    target_worktree: str | None,
    mounts: list[str] | Exception,
    intent_file: str | None = None,
) -> tuple[int, list[list[str]], list[dict[str, str]]]:
    from sandbox_executor.cli import run_docker_container

    docker = DockerEnvFileRecorder()

    def fake_mounts(*args, **kwargs):
        if isinstance(mounts, Exception):
            raise mounts
        return list(mounts)

    with monkeypatch.context() as mp:
        for key in list(os.environ):
            mp.delenv(key, raising=False)
        mp.setenv("HOLON_TARGET_WORKTREE", "/home/dev/own-checkout")
        mp.setattr(mounts_module, "get_agent_session_mounts", lambda *a, **k: ["-v", "/mock:/mock"])
        mp.setattr(subprocess, "run", docker)
        mp.setattr(shutil, "which", lambda name: "/usr/bin/docker")
        mp.setattr(git_flow, "sandbox_worktree_mounts", fake_mounts)
        code = run_docker_container(
            role,
            "holon/agent-claude",
            ["branch", "fake-agent", "fake-model"],
            agent_id="claude",
            target_worktree=target_worktree,
            intent_file=intent_file,
        )
    return code, docker.argvs, docker.env_files


ALL_WORKTREE_ROLES = ["intent-creator", "planner", "review-loop", "executor"]


@pytest.fixture
def intent_file(tmp_path: Path) -> str:
    path = tmp_path / "intent.json"
    path.write_text("{}", encoding="utf-8")
    return str(path)


@pytest.mark.parametrize("role", ALL_WORKTREE_ROLES)
def test_worktree_roles_add_only_the_worktree_mounts_and_pin_the_workspace(
    role: str, intent_file: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sandbox_executor.agent_runner import SANDBOX_UV_PROJECT_ENVIRONMENT, SANDBOX_WORKSPACE_MOUNT

    _code, (baseline,), (baseline_env,) = _docker_runs(monkeypatch, "unmounted-role", None, [], intent_file)
    code, (review,), (review_env,) = _docker_runs(
        monkeypatch, role, "/work/flow-demo", _FAKE_WORKTREE_MOUNTS, intent_file
    )

    assert code == 0
    reduced = review
    for pair in (_FAKE_WORKTREE_MOUNTS[:2], _FAKE_WORKTREE_MOUNTS[2:]):
        reduced = _remove_argv_pair(reduced, pair)
    reduced = _remove_argv_pair(reduced, ["-e", f"UV_PROJECT_ENVIRONMENT={SANDBOX_UV_PROJECT_ENVIRONMENT}"])
    reduced = _remove_argv_pair(reduced, ["-e", "UV_FROZEN=1"])
    if role == "intent-creator":
        reduced = _remove_argv_pair(reduced, ["-v", f"{intent_file}:/tmp/intent.json:ro"])
        baseline = _remove_argv_pair(baseline, ["-v", "/mock:/mock"])
        # why: the intent-creator never invokes a runner, so its launch argv carries no runner session mount.
        assert not any("/mock" in argument for argument in review)
    assert reduced == baseline
    assert not any(a.startswith("HOLON_") for a in review)
    baseline_pins = {"HOLON_TARGET_WORKTREE": "/home/dev/own-checkout", "HOLON_ROLE": "unmounted-role"}
    assert baseline_env == {**review_env, **baseline_pins}
    assert review_env["HOLON_ROLE"] == role
    assert "--cap-drop=ALL" in review and "--security-opt=no-new-privileges" in review
    assert review_env["HOLON_TARGET_WORKTREE"] == SANDBOX_WORKSPACE_MOUNT
    # why: 'uv run' in the container must not rebuild the host's .venv inside the shared worktree
    assert f"UV_PROJECT_ENVIRONMENT={SANDBOX_UV_PROJECT_ENVIRONMENT}" in review
    assert not SANDBOX_UV_PROJECT_ENVIRONMENT.startswith(SANDBOX_WORKSPACE_MOUNT)
    assert "UV_FROZEN=1" in review


@pytest.mark.parametrize("role", ["intent-creator", "planner", "review-loop"])
def test_every_role_mounts_the_worktree_exactly_as_the_executor_does(
    role: str, intent_file: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sandbox_executor.agent_runner import SANDBOX_UV_PROJECT_ENVIRONMENT, SANDBOX_WORKSPACE_MOUNT

    wanted = {
        f"UV_PROJECT_ENVIRONMENT={SANDBOX_UV_PROJECT_ENVIRONMENT}",
        "UV_FROZEN=1",
        *_FAKE_WORKTREE_MOUNTS[1::2],
    }

    def worktree_args(argv: list[str]) -> list[tuple[str, str]]:
        return [(argv[i], argv[i + 1]) for i in range(len(argv) - 1) if argv[i + 1] in wanted]

    _code, (executor_argv,), (executor_env,) = _docker_runs(
        monkeypatch, "executor", "/work/flow-demo", _FAKE_WORKTREE_MOUNTS
    )
    code, (argv,), (env,) = _docker_runs(monkeypatch, role, "/work/flow-demo", _FAKE_WORKTREE_MOUNTS, intent_file)

    assert code == 0
    assert len(worktree_args(argv)) == len(wanted)
    assert worktree_args(argv) == worktree_args(executor_argv)
    assert env["HOLON_TARGET_WORKTREE"] == executor_env["HOLON_TARGET_WORKTREE"] == SANDBOX_WORKSPACE_MOUNT


@pytest.mark.parametrize("role", ALL_WORKTREE_ROLES)
def test_worktree_role_without_a_valid_worktree_fails_before_any_docker_command(
    role: str, capsys: pytest.CaptureFixture[str], intent_file: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, captured, _env = _docker_runs(
        monkeypatch, role, None, RuntimeError("needs an explicit target worktree"), intent_file
    )

    assert code == 1
    assert captured == []
    assert "needs an explicit target worktree" in capsys.readouterr().err
    with pytest.raises(RuntimeError, match="needs an explicit target worktree"):
        git_flow.sandbox_worktree_mounts(None, "/sandbox")


_PLAN = "I-1-demo/P-1/_"


def _push_over_budget_plan(repo: Path, slug: str = "demo") -> str:
    # why: an over-budget plan makes the executor record a refusal without running an agent
    checked_git(repo, "checkout", "-q", "-b", "plan-seed")
    ledger = repo / "holon-knowledge" / "ledger"
    ledger.mkdir(parents=True)
    (ledger / "intents.jsonl").write_text(f'{{"branch": "I-1-demo/_", "slug": "{slug}"}}\n', encoding="utf-8")
    (ledger / "plans.jsonl").write_text(
        '{"plan_id": "P-1", "intent_branch": "I-1-demo/_", "entropy": 8.0, "entropy_budget": 5.0}\n', encoding="utf-8"
    )
    checked_git(repo, "add", "-A")
    checked_git(repo, "commit", "-qm", "plan")
    checked_git(repo, "push", "-q", str(repo.parent / "remote.git"), f"HEAD:refs/heads/{_PLAN}")
    # why: newer git records a remote-tracking ref even for a push by URL to origin; none may exist before the fetch
    checked_git(repo, "update-ref", "-d", f"refs/remotes/origin/{_PLAN}")
    tip = checked_git(repo, "rev-parse", "HEAD")
    checked_git(repo, "checkout", "-q", "main")
    return tip


def _install_executor_spy(monkeypatch: pytest.MonkeyPatch, calls: list[list[str]]) -> None:
    from sandbox_executor.entrypoint import executor

    real_run_cmd = executor.run_cmd

    def spy(args, *a, **k):
        calls.append(list(args))
        return real_run_cmd(args, *a, **k)

    monkeypatch.setattr(seams, "run_cmd", spy)


def test_b_executor_starts_from_the_host_fetched_plan_tip_without_cloning_or_fetching(
    repo: Path, flow_worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tip = _push_over_budget_plan(repo)
    git_flow_worktrees.fetch_origin_branch(str(flow_worktree), _PLAN)
    monkeypatch.setenv("HOLON_TARGET_WORKTREE", SANDBOX_WORKSPACE_MOUNT)
    calls: list[list[str]] = []

    with monkeypatch.context() as mp:
        _install_executor_spy(mp, calls)
        repo_at_worktree = GitRepository(str(flow_worktree), runner=seams.run_cmd)
        assert validate_mounted_workspace(repo_at_worktree, str(flow_worktree), _PLAN) == tip

    verbs = {c[1] for c in calls if c[0] == "git"}
    assert verbs.isdisjoint({"clone", "fetch", "reset", "clean", "checkout", "pull"}), calls
    # why: the mounted repository's config is the host's and read-only, so safe.directory goes in the global config
    assert str(flow_worktree) in checked_git(flow_worktree, "config", "--global", "--get-all", "safe.directory")


def test_b_executor_refuses_a_plan_branch_the_host_has_not_fetched(repo: Path, flow_worktree: Path) -> None:
    _push_over_budget_plan(repo)

    repo_at_worktree = GitRepository(str(flow_worktree), runner=seams.run_cmd)

    with pytest.raises(RuntimeError, match="the host fetches it before dispatch"):
        validate_mounted_workspace(repo_at_worktree, str(flow_worktree), _PLAN)


def test_d_executor_refuses_a_dirty_mounted_worktree_and_leaves_its_edits_on_the_host(
    repo: Path, flow_worktree: Path
) -> None:
    _push_over_budget_plan(repo)
    git_flow_worktrees.fetch_origin_branch(str(flow_worktree), _PLAN)
    (flow_worktree / "README.md").write_text("edit left by a crashed run\n", encoding="utf-8")

    repo_at_worktree = GitRepository(str(flow_worktree), runner=seams.run_cmd)

    with pytest.raises(RuntimeError, match="uncommitted changes, which are kept on the host"):
        validate_mounted_workspace(repo_at_worktree, str(flow_worktree), _PLAN)

    assert (flow_worktree / "README.md").read_text(encoding="utf-8") == "edit left by a crashed run\n"


def _run_executor_on_mounted_worktree(
    repo: Path, flow_worktree: Path, monkeypatch: pytest.MonkeyPatch, calls: list[list[str]]
) -> None:
    from sandbox_executor.entrypoint import executor

    monkeypatch.setenv("HOLON_TARGET_WORKTREE", SANDBOX_WORKSPACE_MOUNT)
    monkeypatch.setattr(seams, "get_workspace_dir", lambda: str(flow_worktree))
    monkeypatch.setattr(executor_pre_push, "sync_and_reconcile_pre_push", lambda *a, **k: (True, "ok"))
    monkeypatch.setattr(
        seams, "get_runner", lambda name: SimpleNamespace(validate=lambda: None, get_version=lambda: "1.0.0")
    )
    monkeypatch.setattr(sys, "argv", ["executor.py", _PLAN, "antigravity-agent", "gemini-3.5-flash"])

    with monkeypatch.context() as mp:
        _install_executor_spy(mp, calls)
        with pytest.raises(SystemExit) as exit_:
            executor.main()

    assert exit_.value.code == executor.OVER_BUDGET_EXIT_CODE


def test_c_executor_commits_its_execution_branch_in_the_mounted_worktree_and_leaves_the_push_to_the_host(
    repo: Path, flow_worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tip = _push_over_budget_plan(repo)
    git_flow_worktrees.fetch_origin_branch(str(flow_worktree), _PLAN)
    calls: list[list[str]] = []

    _run_executor_on_mounted_worktree(repo, flow_worktree, monkeypatch, calls)

    assert not any(c[:2] == ["git", "clone"] or c[:2] == ["git", "clean"] for c in calls), calls
    branch = checked_git(flow_worktree, "symbolic-ref", "--short", "HEAD")
    assert branch.startswith("I-1-demo/P-1/E-") and branch.endswith("/_")
    assert checked_git(flow_worktree, "rev-parse", "HEAD~1") == tip
    assert checked_git(flow_worktree, "status", "--porcelain") == ""
    # why: the host pushes after the container returns, so the container never publishes the branch
    remote = repo.parent / "remote.git"
    assert subprocess.run(["git", "rev-parse", "--verify", "-q", f"refs/heads/{branch}"], cwd=remote).returncode != 0
    host_config = (repo / ".git" / "config").read_text(encoding="utf-8")
    assert "Holon Executor Agent" not in host_config and f'branch "{branch}"' not in host_config


def test_c_executor_runs_no_remote_git_command_even_when_the_hosts_origin_is_unreachable(
    repo: Path, flow_worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _push_over_budget_plan(repo)
    git_flow_worktrees.fetch_origin_branch(str(flow_worktree), _PLAN)
    checked_git(repo, "remote", "set-url", "origin", "git@unreachable.invalid:holon/demo.git")
    calls: list[list[str]] = []

    _run_executor_on_mounted_worktree(repo, flow_worktree, monkeypatch, calls)

    remote_verbs = {"fetch", "push", "pull", "ls-remote", "clone"}
    assert not [c for c in calls if c[0] == "git" and remote_verbs & set(c[1:3])], calls


def test_g_holon_execute_provisions_the_plans_flow_worktree_off_a_default_branch_checkout(repo: Path) -> None:
    from sandbox_executor.cli.commands.execute import execution_worktree

    tip = _push_over_budget_plan(repo)

    worktree = execution_worktree(_PLAN, str(repo))

    assert worktree == str(repo.parent / "flow-demo")
    assert checked_git(worktree, "symbolic-ref", "--short", "HEAD") == "flow-demo"
    assert checked_git(worktree, "rev-parse", f"refs/remotes/origin/{_PLAN}") == tip
    assert checked_git(repo, "symbolic-ref", "--short", "HEAD") == "main"


def test_g_holon_execute_names_the_flow_worktree_after_the_intent_ledger_slug(repo: Path) -> None:
    from sandbox_executor.cli.commands.execute import execution_worktree

    # why: an intent given an explicit branch keeps its own slug, which holon flow named the flow worktree after
    _push_over_budget_plan(repo, slug="custom")

    assert execution_worktree(_PLAN, str(repo)) == str(repo.parent / "flow-custom")


def test_g_holon_execute_reuses_an_existing_flow_worktree(repo: Path, flow_worktree: Path) -> None:
    from sandbox_executor.cli.commands.execute import execution_worktree

    _push_over_budget_plan(repo)
    before = _worktrees(repo)

    assert execution_worktree(_PLAN, str(flow_worktree)) == str(flow_worktree)
    assert _worktrees(repo) == before


def test_d_executor_ignores_a_dirty_engine_owned_ledger(repo: Path, flow_worktree: Path) -> None:
    tip = _push_over_budget_plan(repo)
    git_flow_worktrees.fetch_origin_branch(str(flow_worktree), _PLAN)
    ledger = flow_worktree / "holon-knowledge" / "ledger" / "executions.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text('{"dirty": true}\n', encoding="utf-8")

    repo_at_worktree = GitRepository(str(flow_worktree), runner=seams.run_cmd)
    assert validate_mounted_workspace(repo_at_worktree, str(flow_worktree), _PLAN) == tip
