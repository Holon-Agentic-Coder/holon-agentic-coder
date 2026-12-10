from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.entrypoint import executor

from tests.executor_fixtures import (
    GitRemoteHarness,
    _agent_turns_use_run_cmd,  # noqa: F401  (autouse fixture)
    _cuts_branch,
    _fake_token,
    _remote_git_cmds,
    _validate_stub,
    _workspace_is_mounted,  # noqa: F401  (autouse fixture)
)

_PLAN_BRANCH = "I-456/P-123/_"


class _FakeRunner:
    def __init__(self, cmd: list[str] | None = None, version: str = "1.0.0") -> None:
        self._cmd = cmd or ["agy", "--model", "gemini-3.5-flash", "prompt"]
        self._version = version

    def get_version(self) -> str:
        return self._version

    def validate(self) -> None:
        return None

    def build_cmd(self, *_args: object, **_kwargs: object) -> list[str]:
        return list(self._cmd)


def _completed_process(returncode: int = 0, stdout: str = "", stderr: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def _create_workspace(tmp_path: Path, plan_branch: str = _PLAN_BRANCH) -> tuple[str, str, str]:
    harness = GitRemoteHarness()
    bare_dir, plan_tip = harness._create_bare_remote_with_plan(str(tmp_path), plan_branch)
    workspace_dir = harness._clone_workspace(str(tmp_path), bare_dir, plan_branch)
    return bare_dir, plan_tip, workspace_dir


def _git_stdout(cwd: str, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def _add_local_submodule(base_dir: str, workspace_dir: str, name: str = "holon-coherence") -> str:
    sub_src = os.path.join(base_dir, f"{name}_src")
    subprocess.run(["git", "init", "-q", "-b", "main", sub_src], check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=sub_src, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=sub_src, check=True)
    Path(sub_src, "README.md").write_text("submodule\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=sub_src, check=True)
    subprocess.run(["git", "commit", "-qm", "init submodule"], cwd=sub_src, check=True)
    subprocess.run(
        ["git", "-c", "protocol.file.allow=always", "submodule", "add", "-q", sub_src, name],
        cwd=workspace_dir,
        check=True,
    )
    subprocess.run(["git", "commit", "-qm", f"add {name} submodule"], cwd=workspace_dir, check=True)
    rel_mod = _git_stdout(workspace_dir, "rev-parse", "--git-path", f"modules/{name}")
    return rel_mod if os.path.isabs(rel_mod) else os.path.join(workspace_dir, rel_mod)


def test_main_unusable_repo_after_the_agent_is_an_error_not_a_rebuild(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    runner = _FakeRunner()
    called_cmds: list[list[str]] = []

    def fake_run_cmd(args: list[str], cwd: str | None = None, **_kwargs: object) -> SimpleNamespace:
        called_cmds.append(list(args))
        if _cuts_branch(args) and cwd is not None:
            ledger_dir = os.path.join(cwd, "holon-knowledge/ledger")
            os.makedirs(ledger_dir, exist_ok=True)
            with open(os.path.join(ledger_dir, "plans.jsonl"), "w", encoding="utf-8") as f:
                f.write(
                    json.dumps(
                        {
                            "plan_id": "P-123",
                            "intent_branch": "I-456/_",
                            "entropy": 2.0,
                            "entropy_budget": 5.0,
                        }
                    )
                    + "\n"
                )
            return _completed_process(0, "OK")
        if args == ["git", "rev-parse", "--is-inside-work-tree"]:
            return _completed_process(1, "", f"fatal: not a git repository: /work/{_fake_token('ghp_')}")
        return _completed_process(0, "OK")

    (tmp_path / ".git").mkdir(exist_ok=True)
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.run_cmd", fake_run_cmd)
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.get_runner", lambda *_args, **_kwargs: runner)
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.validate_mounted_workspace", _validate_stub)
    monkeypatch.setenv("HOLON_TARGET_WORKTREE", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["executor.py", _PLAN_BRANCH, "antigravity-agent", "gemini-3.5-flash"])

    with pytest.raises(RuntimeError) as raised:
        executor.main()

    stderr = capsys.readouterr().err
    assert "the mounted worktree's git repository is unusable after the agent ran" in str(raised.value)
    assert "Execution failed:" in stderr
    assert _fake_token("ghp_") not in stderr
    assert [d for d in os.listdir(tmp_path) if d.startswith(".git-unusable-")] == []
    assert ["git", "init"] not in called_cmds
    assert _remote_git_cmds(called_cmds) == []


def test_corrupted_git_after_the_agent_keeps_the_worktree_and_publishes_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    bare_dir, _plan_tip, workspace_dir = _create_workspace(tmp_path)
    origin_refs = subprocess.run(
        ["git", "for-each-ref"], cwd=bare_dir, capture_output=True, text=True, check=True
    ).stdout

    agent_script = (
        "import os, shutil; "
        "os.makedirs('src', exist_ok=True); "
        "open('src/agent_edit.py', 'w').write('# agent edit'); "
        "shutil.rmtree('.git/objects')"
    )
    runner = _FakeRunner(cmd=["python3", "-c", agent_script])
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.get_runner", lambda *_args, **_kwargs: runner)
    monkeypatch.setenv("HOLON_TARGET_WORKTREE", workspace_dir)
    monkeypatch.setattr(sys, "argv", ["executor.py", _PLAN_BRANCH, "antigravity-agent", "gemini-3.5-flash"])

    with pytest.raises(RuntimeError) as raised:
        executor.main()
    capsys.readouterr()

    assert "the mounted worktree's git repository is unusable after the agent ran" in str(raised.value)
    assert os.path.exists(os.path.join(workspace_dir, "src", "agent_edit.py"))
    assert [d for d in os.listdir(workspace_dir) if d.startswith(".git-unusable-")] == []
    assert not os.path.isdir(os.path.join(workspace_dir, ".git", "objects"))
    assert (
        subprocess.run(["git", "for-each-ref"], cwd=bare_dir, capture_output=True, text=True, check=True).stdout
        == origin_refs
    )


def test_benign_dubious_ownership_is_repaired_without_rebuild(tmp_path: Path) -> None:
    _, _, workspace_dir = _create_workspace(tmp_path)
    dubious_err = f"fatal: detected dubious ownership in repository at '{workspace_dir}'"
    assert executor._repair_git_repo(workspace_dir, dubious_err, "main") is True
    safe_dirs = executor._get_local_safe_directories(workspace_dir)
    assert workspace_dir in safe_dirs
    assert executor._probe_git_repo(workspace_dir)[0] is True
    assert [d for d in os.listdir(workspace_dir) if d.startswith(".git-unusable-")] == []


def test_safe_directory_probe_plumbing_and_realpath_normalization(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, _, workspace_dir = _create_workspace(tmp_path)
    canonical_path = os.path.realpath(workspace_dir)
    redundant_path = os.path.join(canonical_path, "sub", "..")
    subprocess.run(
        ["git", "config", "--local", "--add", "safe.directory", redundant_path],
        cwd=workspace_dir,
        check=True,
    )

    real_run = subprocess.run
    recorded_cmds: list[list[str]] = []

    def recording_run(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[object]:
        recorded_cmds.append(list(cmd))
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr("subprocess.run", recording_run)
    entries = executor._get_local_safe_directories(workspace_dir)
    assert redundant_path in entries
    assert recorded_cmds[-1][:3] == ["git", "-c", f"safe.directory={workspace_dir}"]

    monkeypatch.undo()
    healthy, _ = executor._probe_git_repo(workspace_dir)
    assert healthy is True


def _capture_run_cmd_subprocess(monkeypatch: pytest.MonkeyPatch, cmd: list[str], cwd: str) -> list[str]:
    recorded: list[list[str]] = []

    def fake_run(args: list[str], *_pos: object, **_kw: object) -> subprocess.CompletedProcess[str]:
        recorded.append(list(args))
        return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", fake_run)
    executor.run_cmd(cmd, cwd=cwd, check=False)
    return recorded[-1]


def test_safe_directory_fallback_on_unwritable_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _, _, workspace_dir = _create_workspace(tmp_path)
    canonical_path = os.path.realpath(workspace_dir)
    orig_run_cmd = executor.run_cmd

    def unwritable_run_cmd(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "config" in args and "--add" in args and "safe.directory" in args:
            return subprocess.CompletedProcess(args=args, returncode=1, stdout="", stderr="permission denied")
        return orig_run_cmd(args, **kwargs)

    try:
        with monkeypatch.context() as scoped:
            scoped.setattr("sandbox_executor.entrypoint.executor.seams.run_cmd", unwritable_run_cmd)
            executor._repair_git_repo(workspace_dir, "fatal: detected dubious ownership in repository", "main")

        assert canonical_path in executor._FALLBACK_SAFE_DIRECTORIES

        with monkeypatch.context() as scoped:
            called_args = _capture_run_cmd_subprocess(scoped, ["git", "status"], workspace_dir)
        assert called_args == ["git", "-c", f"safe.directory={workspace_dir}", "status"]

        with monkeypatch.context() as scoped:
            called_args = _capture_run_cmd_subprocess(
                scoped, ["git", "-c", "core.quotePath=false", "status"], workspace_dir
            )
        assert called_args == ["git", "-c", f"safe.directory={workspace_dir}", "-c", "core.quotePath=false", "status"]

        with monkeypatch.context() as scoped:
            called_args = _capture_run_cmd_subprocess(
                scoped, ["git", "-c", f"safe.directory={workspace_dir}", "status"], workspace_dir
            )
        assert called_args == ["git", "-c", f"safe.directory={workspace_dir}", "status"]

        local_safe_calls: list[object] = []
        with monkeypatch.context() as scoped:
            scoped.setattr(
                "sandbox_executor.entrypoint.executor.seams._get_local_safe_directories",
                lambda *args, **kwargs: local_safe_calls.append((args, kwargs)),
            )
            _capture_run_cmd_subprocess(scoped, ["git", "status"], workspace_dir)
        assert not local_safe_calls

        clean_dir = tmp_path / "clean_repo"
        clean_dir.mkdir()
        with monkeypatch.context() as scoped:
            called_args = _capture_run_cmd_subprocess(scoped, ["git", "status"], str(clean_dir))
        assert called_args == ["git", "status"]
    finally:
        executor._FALLBACK_SAFE_DIRECTORIES.discard(canonical_path)


def test_lock_repair_removes_only_abandoned_locks(tmp_path: Path) -> None:
    _, _, workspace_dir = _create_workspace(tmp_path)
    git_dir = os.path.join(workspace_dir, ".git")

    abandoned = os.path.join(git_dir, "index.lock")
    Path(abandoned).write_text("abandoned by a crashed agent", encoding="utf-8")
    stale_age = time.time() - 3600
    os.utime(abandoned, (stale_age, stale_age))
    young = os.path.join(git_dir, "refs", "heads", "in-flight.lock")
    Path(young).write_text("held by a running git process", encoding="utf-8")
    protected = os.path.join(git_dir, "config.lock")
    Path(protected).write_text("held by git config", encoding="utf-8")
    os.utime(protected, (stale_age, stale_age))

    healthy, err = executor._probe_git_repo(workspace_dir)
    assert healthy is False
    assert "index.lock" in err

    removed, still_held = executor._remove_abandoned_locks(workspace_dir)
    assert removed == [abandoned]
    assert young in still_held
    assert not os.path.exists(abandoned)
    assert os.path.exists(young)
    assert os.path.exists(protected)

    assert executor._repair_git_repo(workspace_dir, err, "main") is True
    assert executor._probe_git_repo(workspace_dir)[0] is True
    assert [d for d in os.listdir(workspace_dir) if d.startswith(".git-unusable-")] == []


def test_lock_repair_finds_an_abandoned_index_lock_in_a_linked_worktree(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, _, workspace_dir = _create_workspace(tmp_path)
    linked = str(tmp_path / "linked")
    _git_stdout(workspace_dir, "worktree", "add", "--detach", linked, "HEAD")
    abandoned = os.path.join(_git_stdout(linked, "rev-parse", "--absolute-git-dir"), "index.lock")
    Path(abandoned).write_text("abandoned by a timed-out git command", encoding="utf-8")
    stale_age = time.time() - 3600
    os.utime(abandoned, (stale_age, stale_age))

    healthy, err = executor._probe_git_repo(linked)
    assert healthy is False
    assert "index.lock" in err

    assert executor._repair_git_repo(linked, err, "main") is True
    assert not os.path.exists(abandoned)
    stderr = capsys.readouterr().err
    assert "removed abandoned git lock file" in stderr
    assert abandoned in stderr
    assert executor._probe_git_repo(linked)[0] is True


def test_missing_head_is_restored_on_the_execution_branch(tmp_path: Path) -> None:
    exec_branch = "I-456/P-123/E-1790000000-antigravity-agent-gemini-3.5-flash/_"
    _, plan_tip, workspace_dir = _create_workspace(tmp_path)
    os.remove(os.path.join(workspace_dir, ".git", "HEAD"))

    assert executor._probe_git_repo(workspace_dir)[0] is False
    assert (
        executor._repair_git_repo(
            workspace_dir,
            "dangling HEAD",
            default_branch=exec_branch,
            plan_branch=_PLAN_BRANCH,
        )
        is True
    )

    head_ref = _git_stdout(workspace_dir, "symbolic-ref", "HEAD")
    assert head_ref == f"refs/heads/{exec_branch}", (
        "HEAD was restored onto an arbitrary branch instead of the execution branch"
    )
    assert _git_stdout(workspace_dir, "rev-parse", "HEAD") == plan_tip
    assert [d for d in os.listdir(workspace_dir) if d.startswith(".git-unusable-")] == []


def test_submodule_gitfile_container_path_drift_is_probed_and_repaired(tmp_path: Path) -> None:
    _, _, workspace_dir = _create_workspace(tmp_path)
    module_git_dir = _add_local_submodule(str(tmp_path), workspace_dir)

    gitfile = Path(workspace_dir, "holon-coherence", ".git")
    gitfile.write_text(
        "gitdir: /nonexistent-container/workspace/.git/modules/holon-coherence\n",
        encoding="utf-8",
    )
    subprocess.run(
        [
            "git",
            "config",
            "--file",
            os.path.join(module_git_dir, "config"),
            "core.worktree",
            "/nonexistent-container/workspace/holon-coherence",
        ],
        cwd=workspace_dir,
        check=True,
    )

    healthy, err = executor._probe_git_repo(workspace_dir)
    assert healthy is False
    assert "holon-coherence/.git" in err

    assert executor._repair_git_repo(workspace_dir, err, "main") is True
    rewritten = gitfile.read_text(encoding="utf-8").strip()
    assert rewritten.startswith("gitdir: ")
    assert not os.path.isabs(rewritten.removeprefix("gitdir: "))

    worktree = _git_stdout(
        workspace_dir, "config", "--file", os.path.join(module_git_dir, "config"), "--get", "core.worktree"
    )
    assert not os.path.isabs(worktree)
    assert _git_stdout(os.path.join(workspace_dir, "holon-coherence"), "rev-parse", "--is-inside-work-tree") == "true"
    subprocess.run(["git", "checkout", "-q", "-b", "verify-repaired-checkout"], cwd=workspace_dir, check=True)


def test_submodule_gitfile_repair_in_linked_worktree(tmp_path: Path) -> None:
    _, _, workspace_dir = _create_workspace(tmp_path)
    _add_local_submodule(str(tmp_path), workspace_dir)

    wt_dir = str(tmp_path / "linked_wt")
    subprocess.run(["git", "worktree", "add", "-q", "-b", "linked", wt_dir], cwd=workspace_dir, check=True)
    subprocess.run(
        ["git", "-c", "protocol.file.allow=always", "submodule", "update", "--init", "-q"],
        cwd=wt_dir,
        check=True,
    )

    gitfile = Path(wt_dir, "holon-coherence", ".git")
    gitfile.write_text(
        "gitdir: /nonexistent-container/workspace/.git/modules/holon-coherence\n",
        encoding="utf-8",
    )

    healthy, err = executor._probe_git_repo(wt_dir)
    assert healthy is False
    assert "holon-coherence/.git" in err

    assert executor._repair_git_repo(wt_dir, err, "main") is True
    rewritten = gitfile.read_text(encoding="utf-8").strip()
    assert rewritten.startswith("gitdir: ")
    assert not os.path.isabs(rewritten.removeprefix("gitdir: "))
    assert _git_stdout(os.path.join(wt_dir, "holon-coherence"), "rev-parse", "--is-inside-work-tree") == "true"


def test_unrepairable_submodule_gitfile_fails_closed(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    _, _, workspace_dir = _create_workspace(tmp_path)
    module_git_dir = _add_local_submodule(str(tmp_path), workspace_dir)

    Path(workspace_dir, "holon-coherence", ".git").write_text(
        "gitdir: /nonexistent-container/workspace/.git/modules/holon-coherence\n",
        encoding="utf-8",
    )
    shutil.rmtree(module_git_dir)

    healthy, err = executor._probe_git_repo(workspace_dir)
    assert healthy is False
    assert "holon-coherence/.git" in err

    assert executor._repair_git_repo(workspace_dir, err, "main") is False
    assert "holon-coherence/.git" in capsys.readouterr().err


def test_unrepairable_submodule_gitfile_in_linked_worktree_fails_closed(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    _, _, workspace_dir = _create_workspace(tmp_path)
    main_module_git_dir = _add_local_submodule(str(tmp_path), workspace_dir)
    main_config = os.path.join(main_module_git_dir, "config")
    main_worktree_before = _git_stdout(workspace_dir, "config", "--file", main_config, "--get", "core.worktree")

    wt_dir = str(tmp_path / "linked_wt")
    subprocess.run(["git", "worktree", "add", "-q", "-b", "linked", wt_dir], cwd=workspace_dir, check=True)
    subprocess.run(
        ["git", "-c", "protocol.file.allow=always", "submodule", "update", "--init", "-q"],
        cwd=wt_dir,
        check=True,
    )
    wt_mod_rel = _git_stdout(wt_dir, "rev-parse", "--git-path", "modules/holon-coherence")
    wt_module_git_dir = wt_mod_rel if os.path.isabs(wt_mod_rel) else os.path.join(wt_dir, wt_mod_rel)
    shutil.rmtree(wt_module_git_dir)

    broken_pointer = "gitdir: /nonexistent-container/workspace/.git/modules/holon-coherence\n"
    wt_gitfile = Path(wt_dir, "holon-coherence", ".git")
    wt_gitfile.write_text(broken_pointer, encoding="utf-8")

    healthy, err = executor._probe_git_repo(wt_dir)
    assert healthy is False
    assert "holon-coherence/.git" in err

    assert executor._repair_git_repo(wt_dir, err, "main") is False
    assert "holon-coherence/.git" in capsys.readouterr().err
    assert wt_gitfile.read_text(encoding="utf-8") == broken_pointer

    main_worktree_after = _git_stdout(workspace_dir, "config", "--file", main_config, "--get", "core.worktree")
    assert main_worktree_after == main_worktree_before
    assert _git_stdout(os.path.join(workspace_dir, "holon-coherence"), "rev-parse", "--is-inside-work-tree") == "true"
