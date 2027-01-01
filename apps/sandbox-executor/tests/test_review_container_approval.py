from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor import workspace_mount
from sandbox_executor.agent_runner import SANDBOX_WORKSPACE_MOUNT
from sandbox_executor.entrypoint import review_loop as review_loop_entrypoint
from sandbox_executor.entrypoint import review_loop_prepare
from sandbox_executor.entrypoint.review_loop_args import HOST_RESULT_FILE_FLAG
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.review import local_tests, loop_iteration
from sandbox_executor.flow.review import loop as review_loop_mod
from sandbox_executor.launcher.containers import _RESULT_CONTAINER_PATH

from tests.review_fakes import FakeEnsemble, objecting_reviewer, with_clean_peers

BRANCH = "feature/container-approval"
_SRC_ROOT = Path(__file__).resolve().parents[1] / "src"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(tmp_path: Path, *, with_work_item: bool = False) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "base.py").write_text("value = 1\n", encoding="utf-8")
    _git(repo, "add", "base.py")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", BRANCH)
    (repo / "feature.py").write_text("value = 2\n", encoding="utf-8")
    (repo / "holon-knowledge" / "ledger").mkdir(parents=True, exist_ok=True)
    if with_work_item:
        intent_row = {"branch": BRANCH, "slug": "container-approval", "target_branch": "main", "work_item": 42}
        (repo / "holon-knowledge" / "ledger" / "intents.jsonl").write_text(
            json.dumps(intent_row) + "\n", encoding="utf-8"
        )
        _git(repo, "add", "holon-knowledge/ledger/intents.jsonl")
    _git(repo, "add", "feature.py")
    _git(repo, "commit", "-q", "-m", "feature")
    return repo, _git(repo, "rev-parse", "HEAD")


def _recording_forge(repo: Path, head_sha: str, calls: list[list[str]]) -> GitHubAdapter:
    pr_payload = {
        "number": 99,
        "url": "https://github.com/org/repo/pull/99",
        "state": "OPEN",
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "headRefOid": head_sha,
        "statusCheckRollup": [{"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}],
    }
    checks_payload = [
        {
            "name": "unit (ubuntu-latest)",
            "state": "SUCCESS",
            "bucket": "pass",
            "link": "https://github.com/org/repo/actions/runs/100/job/200",
        }
    ]
    job_payload = {
        "name": "unit (ubuntu-latest)",
        "head_sha": head_sha,
        "conclusion": "success",
        "steps": [{"name": "Run unit tests", "conclusion": "success"}],
    }

    def _run(cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        calls.append(list(cmd))
        sub = cmd[1:3]
        if sub == ["pr", "view"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps(pr_payload), stderr="")
        if sub == ["pr", "checks"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps(checks_payload), stderr="")
        if sub == ["run", "view"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps({"jobs": [job_payload]}), stderr="")
        if cmd[1:2] == ["api"]:
            path_arg = next((arg for arg in cmd[2:] if not arg.startswith("-")), "")
            if "/jobs" in path_arg and not path_arg.endswith("/jobs"):
                return SimpleNamespace(returncode=0, stdout=json.dumps(job_payload), stderr="")
            return SimpleNamespace(returncode=0, stdout=json.dumps({"jobs": [job_payload]}), stderr="")
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    return GitHubAdapter(str(repo), run=_run, which=lambda _: "/usr/bin/gh")


def _run_entrypoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    ensemble: FakeEnsemble,
    mounted: bool,
    host_result_file: Path,
) -> tuple[int, list[list[str]], dict[str, Any]]:
    repo, head_sha = _init_repo(tmp_path)
    gh_calls: list[list[str]] = []
    forge = _recording_forge(repo, head_sha, gh_calls)
    captured_loop_kwargs: dict[str, Any] = {}
    real_run_review_loop = review_loop_entrypoint.run_review_loop

    def _spy_run_review_loop(*args: Any, **kwargs: Any) -> dict[str, Any]:
        captured_loop_kwargs.update(kwargs)
        return real_run_review_loop(*args, **kwargs)

    monkeypatch.setenv("HOLON_IN_SANDBOX", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setattr(workspace_mount, "workspace_mounted", lambda *_a, **_k: mounted)
    monkeypatch.setattr(loop_iteration, "run_ensemble", ensemble)
    monkeypatch.setattr(local_tests, "run_git", lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=f"{head_sha}\n"))
    monkeypatch.setattr(local_tests, "run_measurement", lambda *_a, **_k: TestMeasurement(1.0, 1, 0, 0, 0, None, ""))
    monkeypatch.setattr(review_loop_mod, "GitHubAdapter", lambda *_a, **_k: forge)
    monkeypatch.setattr(review_loop_entrypoint, "run_review_loop", _spy_run_review_loop)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "review_loop",
            BRANCH,
            "claude",
            "opus",
            "--max-iterations=1",
            "--ensemble-size=3",
            "--targeted-review-tests",
            f"{HOST_RESULT_FILE_FLAG}={host_result_file}",
            "--no-auto-pr",
            "--skip-push",
            f"--target-worktree={repo}",
        ],
    )
    with pytest.raises(SystemExit) as exc_info:
        review_loop_entrypoint.main()
    code = int(exc_info.value.code) if isinstance(exc_info.value.code, int) else 1
    return code, gh_calls, captured_loop_kwargs


def test_container_entrypoint_holds_back_approval_and_writes_host_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    host_result = tmp_path / "host_result.json"
    exit_code, gh_calls, loop_kwargs = _run_entrypoint(
        tmp_path,
        monkeypatch,
        ensemble=FakeEnsemble(lambda _size: with_clean_peers([])),
        mounted=True,
        host_result_file=host_result,
    )
    out = capsys.readouterr().out

    assert exit_code == 0, f"{out}\nCI={json.loads(host_result.read_text())['ci_checks']!r}\nGH_CALLS={gh_calls!r}"
    assert host_result.exists()
    payload = json.loads(host_result.read_text(encoding="utf-8"))
    assert payload["approved"] is True
    assert payload["consensus"]["approved"] is True
    assert not any(cmd[1:3] == ["pr", "review"] for cmd in gh_calls)
    assert "[REVIEW APPROVED]" not in out
    assert "acceptance criteria" in out
    assert loop_kwargs["ledger_file"] is None
    assert loop_kwargs["ledger_file"] != review_loop_prepare._SCRATCH_LEDGER
    assert loop_kwargs["skip_post"] is False
    assert loop_kwargs["defer_ci_settle"] is False


def test_container_entrypoint_still_posts_open_findings_at_iteration_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host_result = tmp_path / "host_result.json"
    exit_code, gh_calls, _ = _run_entrypoint(
        tmp_path,
        monkeypatch,
        ensemble=FakeEnsemble(lambda _size: with_clean_peers([objecting_reviewer(1)])),
        mounted=True,
        host_result_file=host_result,
    )

    assert exit_code == 1
    review_posts = [cmd for cmd in gh_calls if cmd[1:3] == ["pr", "review"]]
    assert len(review_posts) == 1
    assert "--comment" in review_posts[0]
    assert "--approve" not in review_posts[0]


def _write_executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _install_capture_docker(bin_dir: Path, capture_file: Path) -> None:
    script = f"""#!{sys.executable}
import json, pathlib, sys
args = sys.argv[1:]
if args[:2] == ["image", "inspect"]:
    sys.exit(0)
if args[:1] != ["run"]:
    sys.exit(0)
env_vars = {{}}
for i, tok in enumerate(args):
    if tok == "--env-file" and i + 1 < len(args):
        for line in pathlib.Path(args[i + 1]).read_text(encoding="utf-8").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                env_vars[k] = v
    elif tok == "-e" and i + 1 < len(args) and "=" in args[i + 1]:
        k, v = args[i + 1].split("=", 1)
        env_vars[k] = v
image_idx = next((idx for idx, tok in enumerate(args) if tok.startswith("holon/agent-")), len(args))
container_args = args[image_idx + 1:]
pathlib.Path({str(capture_file)!r}).write_text(
    json.dumps({{"argv": args, "env": env_vars, "container_args": container_args}}),
    encoding="utf-8",
)
sys.exit(1)
"""
    _write_executable(bin_dir / "docker", script)


def _install_fake_gh(bin_dir: Path, head_sha: str, log_file: Path) -> None:
    pr_payload = {
        "number": 99,
        "url": "https://github.com/org/repo/pull/99",
        "state": "OPEN",
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "headRefOid": head_sha,
        "statusCheckRollup": [{"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}],
    }
    checks_payload = [
        {
            "name": "unit (ubuntu-latest)",
            "state": "SUCCESS",
            "bucket": "pass",
            "link": "https://github.com/org/repo/actions/runs/100/job/200",
        }
    ]
    job_payload = {
        "name": "unit (ubuntu-latest)",
        "head_sha": head_sha,
        "conclusion": "success",
        "steps": [{"name": "Run unit tests", "conclusion": "success"}],
    }
    script = f"""#!{sys.executable}
import json, pathlib, sys
args = sys.argv[1:]
with pathlib.Path({str(log_file)!r}).open("a", encoding="utf-8") as handle:
    handle.write(json.dumps(args) + "\\n")
if args[:2] == ["pr", "view"]:
    print(json.dumps({pr_payload!r}))
    sys.exit(0)
if args[:2] == ["pr", "checks"]:
    print(json.dumps({checks_payload!r}))
    sys.exit(0)
if args[:2] == ["run", "view"]:
    print(json.dumps({{"jobs": [{job_payload!r}]}}))
    sys.exit(0)
if args[:1] == ["api"]:
    path_arg = next((arg for arg in args[1:] if not arg.startswith("-")), "")
    if "/jobs" in path_arg and not path_arg.endswith("/jobs"):
        print(json.dumps({job_payload!r}))
    else:
        print(json.dumps({{"jobs": [{job_payload!r}]}}))
    sys.exit(0)
print("ok")
sys.exit(0)
"""
    _write_executable(bin_dir / "gh", script)


def _install_ensemble_sitecustomize(stub_dir: Path) -> None:
    stub_dir.mkdir(parents=True, exist_ok=True)
    code = """from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow.review import local_tests, loop_iteration
from sandbox_executor.review_ensemble import ParsedTrailer, ReviewCounts, ReviewerResult, ReviewerVerdict

def _clean_ensemble(request, **_kwargs):
    parsed = ParsedTrailer(ReviewerVerdict.APPROVED, ReviewCounts(), ())
    return [
        ReviewerResult.completed(idx, "claude-agent", "claude-opus-5-6", f"ok-{idx}.md", "", parsed)
        for idx in range(1, 4)
    ]

loop_iteration.run_ensemble = _clean_ensemble
local_tests.run_measurement = lambda *_a, **_k: TestMeasurement(1.0, 1, 0, 0, 0, None, "")
"""
    (stub_dir / "sitecustomize.py").write_text(code, encoding="utf-8")


def _install_host_uid_sitecustomize(stub_dir: Path) -> None:
    stub_dir.mkdir(parents=True, exist_ok=True)
    code = "import os\nfrom sandbox_executor import git_flow\ngit_flow.SANDBOX_CONTAINER_UID = os.getuid()\n"
    (stub_dir / "sitecustomize.py").write_text(code, encoding="utf-8")


def _clean_host_env(bin_dir: Path, git_config: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("HOLON_") and k != "PYTHONPATH"}
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    env["GIT_CONFIG_GLOBAL"] = str(git_config)
    env["PYTHONPATH"] = str(_SRC_ROOT)
    return env


def _run_child_review_loop(
    child_env: dict[str, str],
    container_args: list[str],
    repo: Path,
    host_result: Path,
) -> subprocess.CompletedProcess[str]:
    replaced = [
        f"{HOST_RESULT_FILE_FLAG}={host_result}" if arg.startswith(f"{HOST_RESULT_FILE_FLAG}=") else arg
        for arg in container_args
    ]
    cmd = [sys.executable, "-m", "sandbox_executor.entrypoint.review_loop", *replaced, f"--target-worktree={repo}"]
    return subprocess.run(cmd, env=child_env, capture_output=True, text=True, check=False)


def test_real_launcher_environment_triggers_workspace_mounted_holdback(tmp_path: Path) -> None:
    repo, head_sha = _init_repo(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    capture_file = tmp_path / "docker_capture.json"
    gh_log = tmp_path / "gh_log.jsonl"
    git_config = tmp_path / "gitconfig"
    _install_capture_docker(bin_dir, capture_file)
    _install_fake_gh(bin_dir, head_sha, gh_log)
    host_stub_dir = tmp_path / "host_stub_site"
    _install_host_uid_sitecustomize(host_stub_dir)

    host_env = _clean_host_env(bin_dir, git_config)
    host_env["PYTHONPATH"] = f"{host_stub_dir}:{_SRC_ROOT}"
    launch = subprocess.run(
        [
            sys.executable,
            "-m",
            "sandbox_executor.cli",
            "review",
            BRANCH,
            "--agent",
            "claude",
            "--model",
            "opus",
            "--max-iterations=1",
            "--ensemble-size=3",
            "--no-auto-pr",
            "--skip-push",
            f"--target-worktree={repo}",
        ],
        env=host_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert launch.returncode == 1
    assert capture_file.exists(), launch.stderr
    captured = json.loads(capture_file.read_text(encoding="utf-8"))
    docker_env: dict[str, str] = captured["env"]
    container_args: list[str] = captured["container_args"]
    assert docker_env.get("HOLON_TARGET_WORKTREE") == SANDBOX_WORKSPACE_MOUNT
    assert f"{HOST_RESULT_FILE_FLAG}={_RESULT_CONTAINER_PATH}" in container_args

    stub_dir = tmp_path / "stub_site"
    _install_ensemble_sitecustomize(stub_dir)
    child_env = {
        **host_env,
        **docker_env,
        "PYTHONPATH": f"{stub_dir}:{_SRC_ROOT}",
    }
    mounted_result = tmp_path / "mounted_result.json"
    mounted_proc = _run_child_review_loop(child_env, container_args, repo, mounted_result)

    assert mounted_proc.returncode == 0, f"STDOUT:\n{mounted_proc.stdout}\nSTDERR:\n{mounted_proc.stderr}"
    assert mounted_result.exists()
    assert json.loads(mounted_result.read_text(encoding="utf-8"))["approved"] is True
    assert "[REVIEW APPROVED]" not in mounted_proc.stdout
    assert "acceptance criteria" in mounted_proc.stdout
    mounted_gh = [json.loads(line) for line in gh_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert not any(args[:2] == ["pr", "review"] for args in mounted_gh)

    gh_log.write_text("", encoding="utf-8")
    _git(repo, "reset", "--hard", head_sha)
    _git(repo, "clean", "-fd")
    unmounted_env = {k: v for k, v in child_env.items() if k != "HOLON_TARGET_WORKTREE"}
    unmounted_result = tmp_path / "unmounted_result.json"
    unmounted_proc = _run_child_review_loop(unmounted_env, container_args, repo, unmounted_result)

    assert unmounted_proc.returncode == 0, unmounted_proc.stderr
    assert "[REVIEW APPROVED]" in unmounted_proc.stdout
    unmounted_gh = [json.loads(line) for line in gh_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(args[:2] == ["pr", "review"] and "--approve" in args for args in unmounted_gh)
