import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest
from sandbox_executor import git_flow
from sandbox_executor.agent_runner import SANDBOX_WORKSPACE_MOUNT
from sandbox_executor.git_flow import sandbox_worktree_mounts

from tests.hermetic_fixtures import DEFAULT_FIXTURE_IMAGE, IMAGE_UID

# why: Docker Desktop file sharing releases the read-only .git overlays a moment after `docker run --rm` exits
_MOUNT_RELEASE_TIMEOUT_SECONDS = 5.0
_MOUNT_RELEASE_POLL_SECONDS = 0.2

_PREPARE_THEN_CRASH_SNIPPET = (
    "import os, subprocess\n"
    "from sandbox_executor.entrypoint.review_loop_prepare import _prepare_workspace\n"
    "ws = os.environ['HOLON_TARGET_WORKTREE']\n"
    "target = _prepare_workspace(ws, 'feature')\n"
    "print('HEAD', target.head_sha, flush=True)\n"
    "status = subprocess.run(['git', 'status', '--porcelain'], cwd=ws, capture_output=True, text=True)\n"
    "print('STATUS', status.returncode, flush=True)\n"
    "with open(os.path.join(ws, 'crash-note.txt'), 'w') as f:\n"
    "    f.write('written in the container')\n"
    "common = subprocess.run(['git', 'rev-parse', '--git-common-dir'], cwd=ws, capture_output=True, text=True)\n"
    "hook = os.path.join(ws, common.stdout.strip(), 'hooks', 'post-checkout')\n"
    "try:\n"
    "    open(hook, 'w').close()\n"
    "    print('HOOK written', flush=True)\n"
    "except OSError:\n"
    "    print('HOOK refused', flush=True)\n"
    "os._exit(137)\n"
)


def _is_docker_available() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        res = subprocess.run(["docker", "info"], capture_output=True, timeout=5)
        return res.returncode == 0
    except Exception:
        return False


def _git(cwd: Path, *args: str) -> str:
    # why: checkout may belong to the image uid during the test (see _chown), so safe.directory=* is required
    res = subprocess.run(["git", "-c", "safe.directory=*", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return res.stdout.strip()


def _chown(root: Path, owner: str, *names: str) -> None:
    # why: the host user cannot chown to another uid, so ownership is changed via a root helper container
    subprocess.run(
        [
            "docker",
            "run",
            "--pull=never",
            "--rm",
            "--network",
            "none",
            "--user",
            "0",
            "-v",
            f"{root}:/fixture",
            "--entrypoint",
            "chown",
            DEFAULT_FIXTURE_IMAGE,
            "-R",
            owner,
            *(f"/fixture/{name}" for name in names),
        ],
        capture_output=True,
        timeout=120,
        check=True,
    )


def _remove_tree_once_mounts_release(root: Path) -> None:
    deadline = time.monotonic() + _MOUNT_RELEASE_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        try:
            shutil.rmtree(root)
            return
        except OSError:
            time.sleep(_MOUNT_RELEASE_POLL_SECONDS)
    shutil.rmtree(root)


@pytest.mark.integration_test
def test_container_works_in_place_and_its_edits_survive_a_crash(monkeypatch: pytest.MonkeyPatch) -> None:
    if not _is_docker_available():
        pytest.skip("Docker daemon is not available in test environment.")

    # why: Docker can bind-mount paths under the system temp root on every platform
    root = Path(tempfile.mkdtemp(prefix="holon-it-worktree-"))
    try:
        main = root / "repo"
        main.mkdir()
        _git(main, "init", "-q", "-b", "main")
        _git(main, "config", "user.email", "test@holon.com")
        _git(main, "config", "user.name", "Holon Test")
        (main / "README.md").write_text("seed\n", encoding="utf-8")
        _git(main, "add", "-A")
        _git(main, "commit", "-qm", "seed")
        worktree = root / "flow-demo"
        _git(main, "worktree", "add", "-q", "-b", "feature", str(worktree))
        head = _git(worktree, "rev-parse", "HEAD")

        hand_over = sys.platform.startswith("linux") and f"{os.getuid()}:{os.getgid()}" != IMAGE_UID
        # why: host builds mounts before chown to image uid, so let write preflight check as the host user
        with monkeypatch.context() as mp:
            mp.setattr(git_flow, "SANDBOX_CONTAINER_UID", os.getuid())
            mp.setattr(git_flow, "SANDBOX_CONTAINER_GID", os.getgid())
            mounts = sandbox_worktree_mounts(str(worktree), SANDBOX_WORKSPACE_MOUNT)
        chowned = False
        try:
            if hand_over:
                # why: Linux bind mounts keep host ownership and the image requires uid 1000; restore before cleanup
                _chown(root, IMAGE_UID, "repo", "flow-demo")
                chowned = True
            result = subprocess.run(
                [
                    "docker",
                    "run",
                    "--pull=never",
                    "--rm",
                    "--network",
                    "none",
                    "-e",
                    f"HOLON_TARGET_WORKTREE={SANDBOX_WORKSPACE_MOUNT}",
                    *mounts,
                    "--entrypoint",
                    "python3",
                    DEFAULT_FIXTURE_IMAGE,
                    "-c",
                    _PREPARE_THEN_CRASH_SNIPPET,
                ],
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
            output = f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"

            assert result.returncode == 137, output
            assert f"HEAD {head}" in result.stdout, output
            assert "STATUS 0" in result.stdout, output
            assert "HOOK refused" in result.stdout, output
            assert (worktree / "crash-note.txt").read_text(encoding="utf-8") == "written in the container"
            assert "?? crash-note.txt" in _git(worktree, "status", "--porcelain")
            assert _git(worktree, "rev-parse", "HEAD") == head
            assert not (main / ".git" / "hooks" / "post-checkout").exists()
            sources = [mounts[i + 1].split(":", 1)[0] for i in range(0, len(mounts), 2)]
            assert all(os.path.isabs(source) for source in sources), mounts
        finally:
            if chowned:
                _chown(root, f"{os.getuid()}:{os.getgid()}", "repo", "flow-demo")
    finally:
        _remove_tree_once_mounts_release(root)
