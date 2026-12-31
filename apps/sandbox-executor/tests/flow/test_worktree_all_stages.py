from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor import git_flow
from sandbox_executor.agent_runner import SANDBOX_UV_PROJECT_ENVIRONMENT, SANDBOX_WORKSPACE_MOUNT
from sandbox_executor.cli import run_docker_container
from sandbox_executor.flow import PipelineEngine, StageStatus
from sandbox_executor.flow.review.resolver import _push_resolver_head
from sandbox_executor.flow.stages.intent import run_intent_stage
from sandbox_executor.git_container_common_dir import LAUNCH_DIR_PREFIX
from sandbox_executor.intent_assumption_rules import default_assumptions_fields
from sandbox_executor.launcher import env_files as env_files_module
from sandbox_executor.launcher import mounts as mounts_module
from sandbox_executor.review_target import ReviewTarget

from tests.flow.helpers import FakeRoleAgents, _dispatch_context, _git, stage4_halts_at_consensus
from tests.git_global_isolation import isolate_git_global_config
from tests.test_host_worktree_sandbox import _host_writable, _mount_pairs
from tests.worktree_repo_templates import build_seeded_primary, copy_of

# why: production branches on the intent creator only, so the other three roles share one case
ROLE_GROUPS = [("intent-creator",), ("planner", "executor", "review-loop")]
ROLE_GROUP_IDS = ["intent-creator", "planner+executor+review-loop"]
SSH_ORIGIN = "git@example.com:org/repo.git"
REMOTE_VERBS = {"clone", "fetch", "pull", "push", "ls-remote", "remote"}
REMOTE_GIT_REPOSITORY_METHODS = {"fetch", "push", "pull", "clone"}
ENTRYPOINT_DIR = Path(git_flow.__file__).parent / "entrypoint"
APP_DIR = Path(__file__).resolve().parents[2]


@pytest.fixture
def sandbox_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> tuple[Path, Path]:
    monkeypatch.setattr(git_flow, "SANDBOX_CONTAINER_UID", os.getuid())
    monkeypatch.setattr(git_flow, "SANDBOX_CONTAINER_GID", os.getgid())
    main = copy_of(tmp_path_factory, tmp_path, "worktree-all-stages-repo", build_seeded_primary) / "repo"
    flow = tmp_path / "flow-demo"
    _git(main, "worktree", "add", "-q", "-b", "flow-demo", str(flow))
    _git(main, "worktree", "add", "-q", "-b", "sibling", str(tmp_path / "sibling"))
    return main.resolve(), flow.resolve()


def _docker_run(role: str, worktree: Path, tmp_path: Path, env: dict[str, str] | None = None) -> tuple[list[str], dict]:
    argvs: list[list[str]] = []
    secrets: dict[str, str] = {}
    intent_file = tmp_path / "intent.json"
    intent_file.write_text("{}", encoding="utf-8")

    real_run = subprocess.run

    def record(cmd: list[str], *args: Any, **kwargs: Any) -> Any:
        if cmd[:1] != ["docker"]:
            return real_run(cmd, *args, **kwargs)
        argvs.append(list(cmd))
        return SimpleNamespace(returncode=0)

    def record_env(values: dict[str, str]) -> str:
        secrets.update(values)
        return str(tmp_path / "env-file")

    base_env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], **(env or {})}
    with pytest.MonkeyPatch.context() as mp:
        for key in list(os.environ):
            mp.delenv(key, raising=False)
        for key, value in base_env.items():
            mp.setenv(key, value)
        mp.setattr(mounts_module, "get_agent_session_mounts", lambda *args, **kwargs: [])
        mp.setattr(env_files_module, "write_env_file", record_env)
        mp.setattr(subprocess, "run", record)
        mp.setattr(shutil, "which", lambda *args, **kwargs: "/usr/bin/docker")
        code = run_docker_container(
            role,
            "holon/agent-claude",
            ["branch", "agent", "model"],
            agent_id="claude",
            intent_file=str(intent_file) if role == "intent-creator" else None,
            target_worktree=str(worktree),
        )
    assert code == 0
    docker = [argv for argv in argvs if argv[:2] == ["docker", "run"]]
    assert len(docker) == 1
    return docker[0], secrets


def _launch_dir_sources(arguments: list[str]) -> set[str]:
    return {source for source in (argument.split(":")[0] for argument in arguments) if LAUNCH_DIR_PREFIX in source}


def _without_launch_dir_sources(arguments: list[str]) -> list[str]:
    launch_sources = _launch_dir_sources(arguments)
    return [
        target if source in launch_sources else argument
        for argument in arguments
        for source, _, target in [argument.partition(":")]
    ]


@pytest.mark.parametrize("role", ["intent-creator", "planner"])
def test_the_intent_and_plan_containers_mount_the_worktree_exactly_as_the_executor_does(role, sandbox_repo, tmp_path):
    _main, flow = sandbox_repo
    executor_mounts = git_flow.sandbox_worktree_mounts(str(flow), SANDBOX_WORKSPACE_MOUNT, "executor")

    argv, env_file = _docker_run(role, flow, tmp_path)

    role_mounts = git_flow.sandbox_worktree_mounts(str(flow), SANDBOX_WORKSPACE_MOUNT, role)
    assert _without_launch_dir_sources(role_mounts) == _without_launch_dir_sources(executor_mounts)
    for pair in _without_launch_dir_sources(_mount_pairs(executor_mounts)):
        assert pair in _without_launch_dir_sources(argv)
    # why: every container has its own configuration copy, so only the host side of these two mounts differs
    launch_sources = [_launch_dir_sources(arguments) for arguments in (executor_mounts, role_mounts, argv)]
    assert [len(sources) for sources in launch_sources] == [2, 2, 2]
    assert len(set.union(*launch_sources)) == 6
    # why: the workspace pin travels in the env-file with every other HOLON_* item, never on the argv
    assert env_file["HOLON_TARGET_WORKTREE"] == SANDBOX_WORKSPACE_MOUNT
    assert not any(a.startswith("HOLON_") for a in argv)
    assert f"UV_PROJECT_ENVIRONMENT={SANDBOX_UV_PROJECT_ENVIRONMENT}" in argv
    assert "clone" not in argv


@pytest.mark.parametrize("roles", ROLE_GROUPS, ids=ROLE_GROUP_IDS)
def test_no_container_gets_an_ssh_agent_a_credential_helper_or_a_repository_url(roles, sandbox_repo, tmp_path):
    _main, flow = sandbox_repo

    for role in roles:
        argv, secrets = _docker_run(role, flow, tmp_path, env={"SSH_AUTH_SOCK": "/tmp/ssh-agent.sock"})

        joined = " ".join(argv) + " " + " ".join(secrets)
        assert "SSH_AUTH_SOCK" not in joined and "ssh-agent" not in joined and "ssh-auth.sock" not in joined, role
        assert "GIT_CONFIG" not in joined, role
        assert "REPO_URL" not in joined and "GH_REPO" not in joined, role


@pytest.mark.parametrize("role", ["intent-creator", "planner"])
def test_the_sibling_worktree_protections_hold_for_the_intent_and_plan_mounts(role, sandbox_repo):
    main, flow = sandbox_repo
    args = git_flow.sandbox_worktree_mounts(str(flow), SANDBOX_WORKSPACE_MOUNT, role)
    common = main / ".git"

    for sibling_file in ("HEAD", "gitdir", "commondir", "config.worktree"):
        assert not _host_writable(args, str(common / "worktrees" / "sibling" / sibling_file))
    assert not _host_writable(args, str(common / "worktrees" / "new-entry" / "HEAD"))
    assert not _host_writable(args, str(common / "config"))
    assert not _host_writable(args, str(common / "hooks" / "pre-commit"))
    # why: the mounted worktree's own administrative directory stays writable, so its commits work
    assert _host_writable(args, str(common / "worktrees" / "flow-demo" / "HEAD"))
    assert _host_writable(args, str(flow / "README.md"))
    sibling = str(main.parent / "sibling")
    assert not any(pair.split(":")[0] == sibling or pair.startswith(sibling + os.sep) for pair in _mount_pairs(args))
    assert not _host_writable(args, sibling + "/README.md")


def _git_verbs(tree: ast.AST) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.List) and node.elts and all(isinstance(e, ast.Constant) for e in node.elts[:1]):
            first = node.elts[0].value if isinstance(node.elts[0], ast.Constant) else None
            if first == "git" and len(node.elts) > 1 and isinstance(node.elts[1], ast.Constant):
                found.append((node.lineno, str(node.elts[1].value)))
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "run"
            and node.args
            and isinstance(node.args[0], ast.List)
            and node.args[0].elts
            and isinstance(node.args[0].elts[0], ast.Constant)
        ):
            found.append((node.lineno, str(node.args[0].elts[0].value)))
    return found


@pytest.mark.parametrize("path", sorted(ENTRYPOINT_DIR.glob("*.py")), ids=lambda p: p.name)
def test_no_entrypoint_names_a_remote_git_verb_or_method(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))

    remote_verbs = [(line, verb) for line, verb in _git_verbs(tree) if verb in REMOTE_VERBS]
    remote_calls = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in REMOTE_GIT_REPOSITORY_METHODS
    ]

    assert remote_verbs == [], f"{path.name} issues remote git verbs: {remote_verbs}"
    assert remote_calls == [], f"{path.name} calls a remote GitRepository method at lines {remote_calls}"


def test_the_role_dispatcher_script_runs_no_git():
    script = (APP_DIR / "entrypoint" / "role_dispatcher.sh").read_text(encoding="utf-8")

    assert not re.search(r"\bgit\s+(clone|fetch|pull|push|ls-remote|remote)\b", script)


def test_the_intent_creator_issues_no_remote_git_command_when_it_runs(sandbox_repo, monkeypatch, tmp_path):
    from sandbox_executor.entrypoint import execution_workspace, intent_creator

    _main, flow = sandbox_repo
    _git(flow, "update-ref", "refs/remotes/origin/main", "main")
    issued: list[list[str]] = []
    real_run = intent_creator.run_cmd

    def recording(args: list[str], **kwargs: Any) -> Any:
        issued.append(list(args))
        return real_run(args, **kwargs)

    monkeypatch.setattr(execution_workspace, "SANDBOX_WORKSPACE_MOUNT", str(flow))
    monkeypatch.setenv("HOLON_TARGET_WORKTREE", str(flow))
    monkeypatch.setattr(intent_creator, "run_cmd", recording)
    isolate_git_global_config(monkeypatch, tmp_path / "git-global")
    intent_json = Path("/tmp/intent.json")
    if intent_json.exists():
        pytest.skip("/tmp/intent.json belongs to someone else")
    intent_json.write_text(
        json.dumps(
            {**default_assumptions_fields(), "slug": "demo", "goal": "g", "description": "d", "branch": "I-1-demo"}
        ),
        encoding="utf-8",
    )
    try:
        intent_creator.main()
    finally:
        intent_json.unlink(missing_ok=True)

    assert issued, "the entrypoint ran no git command at all"
    assert not [cmd for cmd in issued if cmd[:1] == ["git"] and set(cmd[1:3]) & REMOTE_VERBS]
    assert _git(flow, "rev-parse", "--abbrev-ref", "HEAD") == "I-1-demo/_"


@pytest.fixture
def ssh_origin_host(flow_repos):
    host, origin = flow_repos
    _git(host, "remote", "set-url", "origin", SSH_ORIGIN)
    _git(host, "config", f"url.{origin}.insteadOf", SSH_ORIGIN)
    assert _git(host, "config", "--get", "remote.origin.url") == SSH_ORIGIN
    return host, origin


def test_every_stage_completes_when_the_worktrees_origin_is_an_ssh_url(ssh_origin_host, tmp_path):
    host, origin = ssh_origin_host
    agents = FakeRoleAgents(tmp_path, origin)
    ctx = _dispatch_context(host, agents)

    with stage4_halts_at_consensus():
        results = PipelineEngine(ctx).run()

    for stage in ("intent", "plan", "execute"):
        assert results[stage].status == StageStatus.SUCCESS, results[stage].error
    assert agents.roles() == ["intent-creator", "planner", "executor"]
    for branch in (ctx.intent_branch, ctx.plan_branch, ctx.execution_branch):
        assert _git(origin, "rev-parse", f"refs/heads/{branch}") == _git(host, "rev-parse", f"refs/heads/{branch}")
    # why: the fake containers contacted no remote, so the SSH URL is untouched
    assert _git(host, "config", "--get", "remote.origin.url") == SSH_ORIGIN


def test_the_review_resolver_head_is_pushed_by_the_host_through_an_ssh_origin(ssh_origin_host, tmp_path):
    host, origin = ssh_origin_host
    agents = FakeRoleAgents(tmp_path, origin)
    ctx = _dispatch_context(host, agents)
    with stage4_halts_at_consensus():
        assert PipelineEngine(ctx).run()["execute"].status == StageStatus.SUCCESS
    branch = ctx.execution_branch
    old_sha = _git(host, "rev-parse", f"refs/heads/{branch}")
    (host / "src" / "app.py").write_text("print('fixed')\n", encoding="utf-8")
    _git(host, "add", "-A")
    _git(host, "commit", "-qm", "fix(review): resolve findings")
    new_sha = _git(host, "rev-parse", "HEAD")
    target = ReviewTarget(raw=branch, head_branch=branch, head_sha=old_sha)

    pushed, error = _push_resolver_head(ctx, target, new_sha, None)

    assert (pushed, error) == (True, None)
    assert _git(origin, "rev-parse", f"refs/heads/{branch}") == new_sha


def test_a_hostile_resolver_head_sha_is_refused_and_a_diverged_one_is_never_forced(ssh_origin_host, tmp_path):
    host, origin = ssh_origin_host
    agents = FakeRoleAgents(tmp_path, origin)
    ctx = _dispatch_context(host, agents)
    with stage4_halts_at_consensus():
        assert PipelineEngine(ctx).run()["execute"].status == StageStatus.SUCCESS
    branch = ctx.execution_branch
    old_sha = _git(host, "rev-parse", f"refs/heads/{branch}")
    target = ReviewTarget(raw=branch, head_branch=branch, head_sha=old_sha)

    for hostile in ("--receive-pack=touch /tmp/pwned", f"+{old_sha}", "HEAD"):
        pushed, error = _push_resolver_head(ctx, target, hostile, None)
        assert pushed is False
        assert error is not None and "refusing to push" in error

    # why: a head that does not descend from the pushed tip is a non-fast-forward and must be refused
    _git(host, "checkout", "-q", "--detach", "main")
    (host / "diverged.txt").write_text("x", encoding="utf-8")
    _git(host, "add", "-A")
    _git(host, "commit", "-qm", "diverged")
    pushed, error = _push_resolver_head(ctx, target, _git(host, "rev-parse", "HEAD"), None)
    assert pushed is False
    assert error is not None and error.startswith("Resolver push failed")
    assert _git(origin, "rev-parse", f"refs/heads/{branch}") == old_sha


@pytest.mark.parametrize("roles", ROLE_GROUPS, ids=ROLE_GROUP_IDS)
def test_a_stale_repository_url_in_the_environment_changes_nothing(roles, sandbox_repo, tmp_path):
    _main, flow = sandbox_repo
    stale = {"HOLON_REPO_URL": "https://ci-user:stale-secret-value@github.com/old/repo.git"}

    for role in roles:
        clean_argv, clean_secrets = _docker_run(role, flow, tmp_path)
        stale_argv, stale_secrets = _docker_run(role, flow, tmp_path, env=stale)

        assert _without_launch_dir_sources(stale_argv) == _without_launch_dir_sources(clean_argv), role
        assert stale_secrets == clean_secrets, role
        assert "stale-secret-value" not in " ".join(stale_argv) + " ".join(stale_secrets.values()), role


def test_a_stale_repository_url_leaves_the_intent_stage_outcome_unchanged(flow_repos, tmp_path, monkeypatch):
    host, origin = flow_repos
    clean = run_intent_stage(_dispatch_context(host, FakeRoleAgents(tmp_path / "a", origin)))
    assert clean.status == StageStatus.SUCCESS
    host2, origin2 = host, origin
    _git(host2, "checkout", "-q", "main")
    monkeypatch.setenv("HOLON_REPO_URL", "git@github.com:stale/repo.git")
    intent = {
        **default_assumptions_fields(),
        "slug": "dispatch-test-2",
        "goal": "Change the application",
        "labels": ["flow"],
    }

    stale = run_intent_stage(_dispatch_context(host2, FakeRoleAgents(tmp_path / "b", origin2), intent_data=intent))

    assert stale.status == StageStatus.SUCCESS, stale.error
    assert stale.payload["dispatched"] is True


def test_a_failed_host_push_fails_the_intent_stage_with_the_named_error(
    flow_repos, tmp_path, monkeypatch: pytest.MonkeyPatch, host_push_waits
):
    host, origin = flow_repos
    secret = "s3cretTOKENvalue99"
    _git(host, "config", "remote.origin.pushurl", f"https://ci-user:{secret}@127.0.0.1:9/acme/widgets.git")
    agents = FakeRoleAgents(tmp_path, origin)
    ctx = _dispatch_context(host, agents)

    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    result = run_intent_stage(ctx)

    assert result.status == StageStatus.FAILED
    assert f"host push of '{ctx.intent_branch}' through remote 'origin' failed" in (result.error or "")
    assert secret not in (result.error or "")
    assert host_push_waits == [1.0, 2.0]
    assert "Permission denied" not in (result.error or "")


def test_a_failed_host_fetch_fails_the_intent_stage_with_the_named_error(flow_repos, tmp_path):
    host, origin = flow_repos
    ctx = _dispatch_context(
        host,
        FakeRoleAgents(tmp_path, origin),
        intent_data={
            **default_assumptions_fields(),
            "slug": "fetch-fail",
            "goal": "g",
            "target_branch": "no-such-base",
        },
    )

    result = run_intent_stage(ctx)

    assert result.status == StageStatus.FAILED
    assert "host fetch of 'no-such-base' through remote 'origin' failed" in (result.error or "")
