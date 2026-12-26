from __future__ import annotations

import glob
import logging
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass, field, replace

from sandbox_executor.entrypoint.failure_records import (
    RERUN_BASE_COMMAND,
    RunRecords,
    SessionRun,
    extract_failing_ids,
    run_with_records,
)
from sandbox_executor.entrypoint.test_measurement import configured_timeout, run_in_process_group
from sandbox_executor.entrypoint.uv_lock import frozen_env
from sandbox_executor.git import run_git

logger = logging.getLogger(__name__)

RERUN_COMMAND = RERUN_BASE_COMMAND

_GIT_REPO_ENV_NAMES = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)


@dataclass(frozen=True)
class RerunResult:
    passed: bool
    failing_ids: tuple[str, ...] = ()
    ran: bool = True
    output: str = ""
    exit_code: int = 0
    seconds: float | None = field(default=None, compare=False)
    cwd: str = field(default="", compare=False)
    root: str = field(default="", compare=False)
    records: RunRecords | None = field(default=None, compare=False)


NOT_RUN = RerunResult(passed=False, ran=False)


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


def _snapshot_git_commands(root: str) -> list[list[str]]:
    entries = sorted(name for name in os.listdir(root) if name != ".git")
    commands: list[list[str]] = [["git", "init", "-q", "-b", "main"]]
    if entries:
        # why: stage extracted paths explicitly so host git guards forbidding add-all flags allow snapshot setup.
        commands.append(["git", "add", "--", *entries])
    commands.append(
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
            "--allow-empty",
            "-m",
            "base snapshot",
        ]
    )
    return commands


def _init_snapshot_git_repo(root: str, env: Mapping[str, str]) -> bool:
    # why: isolate git init/add/commit via stripped GIT_*, cwd, and -c config so snapshot setup never touches host git.
    try:
        commands = _snapshot_git_commands(root)
    except OSError as exc:
        logger.warning("Baseline snapshot git setup failed (%s): listdir", type(exc).__name__)
        return False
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


def _run_in_snapshot(
    failing_ids: tuple[str, ...], env: Mapping[str, str], root: str, session: SessionRun
) -> RerunResult:
    started = time.monotonic()
    try:
        result, records = run_with_records(failing_ids, env, root, session, configured_timeout())
    except (OSError, subprocess.SubprocessError):
        return replace(NOT_RUN, seconds=time.monotonic() - started)
    seconds = time.monotonic() - started
    output = "\n".join(part for part in (result.stdout, result.stderr) if part)
    ids = extract_failing_ids(output)
    return RerunResult(result.returncode == 0, ids, True, output, result.returncode, seconds, root, root, records)


class BaseSnapshot:
    def __init__(self, workspace: str, target_ref: str, session: SessionRun = run_in_process_group) -> None:
        self.workspace = workspace
        self.target_ref = target_ref
        self._session = session

    def environment(self, root: str) -> dict[str, str]:
        # why: isolate git init/add/commit, uv, python -m pytest, and test/fixture git/uv subprocesses in snapshot cwd.
        env = _strip_git_repo_env(frozen_env(cwd=self.workspace))
        env.setdefault("UV_PROJECT_ENVIRONMENT", os.path.join(self.workspace, ".venv"))
        env["PYTHONPATH"] = os.pathsep.join(sorted(glob.glob(os.path.join(root, "apps", "*", "src"))))
        return env

    def __call__(self, failing_ids: tuple[str, ...]) -> RerunResult:
        commit = _merge_base(self.workspace, self.target_ref)
        if commit is None:
            return NOT_RUN
        root = tempfile.mkdtemp(prefix="holon-test-base-")
        # why: callers in tests monkeypatch _extract_snapshot on test_failure_classify; look it up without a cycle.
        classify_mod = sys.modules.get("sandbox_executor.entrypoint.test_failure_classify")
        extractor = getattr(classify_mod, "_extract_snapshot", _extract_snapshot)
        try:
            if not extractor(self.workspace, commit, root):
                return NOT_RUN
            env = self.environment(root)
            if not _init_snapshot_git_repo(root, env):
                return NOT_RUN
            return _run_in_snapshot(failing_ids, env, root, self._session)
        except (OSError, subprocess.SubprocessError, tarfile.TarError, RuntimeError) as exc:
            logger.warning("Baseline failing-id rerun for %s failed (%s)", self.target_ref, type(exc).__name__)
            return NOT_RUN
        finally:
            shutil.rmtree(root, ignore_errors=True)
