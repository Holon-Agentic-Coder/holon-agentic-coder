from __future__ import annotations

import glob
import logging
import os
import shutil
import subprocess
import tarfile
import tempfile
from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING

from sandbox_executor.entrypoint.test_measurement import run_in_process_group
from sandbox_executor.entrypoint.uv_lock import frozen_env
from sandbox_executor.git import run_git

if TYPE_CHECKING:
    from sandbox_executor.entrypoint.test_failure_classify import RerunResult, SessionRun

logger = logging.getLogger(__name__)

_GIT_REPO_ENV_NAMES = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)


def _merge_base(workspace: str, target_ref: str) -> str | None:
    for ref in (f"origin/{target_ref}", target_ref):
        result = run_git(["merge-base", "HEAD", ref], cwd=workspace, check=False)
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    return None


def _extract_snapshot(workspace: str, commit: str, root: str) -> bool:
    archive_dir = tempfile.mkdtemp(prefix="holon-test-base-archive-")
    tar_path = os.path.join(archive_dir, "base.tar")
    try:
        # why: a streamed archive cannot be retried after a failed object read; a file archive is rewritten by a retry
        archive_command = ["archive", "--format=tar", "-o", tar_path, commit]
        archived = run_git(archive_command, cwd=workspace, check=False, timeout=None)
        if archived.returncode != 0:
            logger.warning("Baseline snapshot of %s could not be archived: %s", commit, archived.stderr.strip())
            return False
        with tarfile.open(tar_path) as archive:
            archive.extractall(root, filter="data")
        return True
    finally:
        shutil.rmtree(archive_dir, ignore_errors=True)


def _strip_git_repo_env(env: Mapping[str, str]) -> dict[str, str]:
    return {name: value for name, value in env.items() if name not in _GIT_REPO_ENV_NAMES}


def _init_snapshot_git_repo(root: str, env: Mapping[str, str]) -> bool:
    commands = (
        ["git", "init", "-q", "-b", "main"],
        ["git", "add", "-A"],
        [
            "git",
            "-c",
            "user.name=Holon",
            "-c",
            "user.email=holon@invalid",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-q",
            "--no-verify",
            "--allow-empty",
            "-m",
            "base snapshot",
        ],
    )
    clean_env = _strip_git_repo_env(env)
    for command in commands:
        try:
            res = subprocess.run(command, cwd=root, env=clean_env, capture_output=True, text=True, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("Baseline snapshot git setup failed (%s): %s", type(exc).__name__, command[1])
            return False
        if res.returncode != 0:
            logger.warning("Baseline snapshot git %s failed: %s", command[1], res.stderr.strip())
            return False
    return True


class BaseSnapshot:
    def __init__(self, workspace: str, target_ref: str, session: SessionRun = run_in_process_group) -> None:
        self.workspace = workspace
        self.target_ref = target_ref
        self._session = session

    def environment(self, root: str) -> dict[str, str]:
        env = _strip_git_repo_env(frozen_env(cwd=self.workspace))
        env.setdefault("UV_PROJECT_ENVIRONMENT", os.path.join(self.workspace, ".venv"))
        env["PYTHONPATH"] = os.pathsep.join(sorted(glob.glob(os.path.join(root, "apps", "*", "src"))))
        return env

    def __call__(self, failing_ids: tuple[str, ...]) -> RerunResult:
        # why: lazy import avoids circular dependency with test_failure_classify re-exporting BaseSnapshot.
        from sandbox_executor.entrypoint import test_failure_classify

        commit = _merge_base(self.workspace, self.target_ref)
        if commit is None:
            return test_failure_classify.NOT_RUN
        root = tempfile.mkdtemp(prefix="holon-test-base-")
        try:
            if not test_failure_classify._extract_snapshot(self.workspace, commit, root):
                return test_failure_classify.NOT_RUN
            env = self.environment(root)
            if not _init_snapshot_git_repo(root, env):
                return test_failure_classify.NOT_RUN
            result = test_failure_classify.run_failing_ids(failing_ids, env, root, self._session)
            return replace(result, root=root)
        except (OSError, subprocess.SubprocessError, tarfile.TarError, RuntimeError) as exc:
            logger.warning("Baseline failing-id rerun for %s failed (%s)", self.target_ref, type(exc).__name__)
            return test_failure_classify.NOT_RUN
        finally:
            shutil.rmtree(root, ignore_errors=True)
