from __future__ import annotations

import glob
import logging
import os
import posixpath
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum

from sandbox_executor.entrypoint.review_failure_detail import with_short_summary
from sandbox_executor.entrypoint.test_failure_record import (
    IDENTITY_PREFIXES,
    excerpts_by_test,
    failure_signature,
    normalise_tree_root,
    recorded_failures,
)
from sandbox_executor.entrypoint.test_measurement import configured_timeout, run_in_process_group
from sandbox_executor.entrypoint.uv_lock import frozen_env
from sandbox_executor.git import run_git

logger = logging.getLogger(__name__)

PYTEST_NO_TESTS_COLLECTED = 5
PYTEST_USAGE_ERROR = 4
# why: a selected id missing on the merged base means the test is new there, not failing, whatever the exit code.
_PYTEST_NOT_FOUND = re.compile(r"^ERROR: not found: ", re.MULTILINE)
_BASE_SNAPSHOT_PREFIX = re.compile(r"(?:/private)?/(?:tmp|var/folders)/(?:[^/\s]+/)*holon-test-base-[^/\s]*")
# why: xdist start-up dominates for a handful of ids, and a serial run keeps each excerpt readable.
RERUN_COMMAND = (
    "uv",
    "run",
    "--no-sync",
    "python",
    "-m",
    "pytest",
    "-p",
    "no:cacheprovider",
    "-q",
    "-rfE",
    "--tb=short",
)


class FailureClass(StrEnum):
    INTRODUCED = "introduced"
    FLAKY = "flaky"
    ENVIRONMENT = "environment"
    PRE_EXISTING = "pre-existing"


@dataclass(frozen=True)
class RerunResult:
    passed: bool
    failing_ids: tuple[str, ...] = ()
    ran: bool = True
    output: str = ""
    exit_code: int = 0
    seconds: float | None = field(default=None, compare=False)
    cwd: str = field(default="", compare=False)


NOT_RUN = RerunResult(passed=False, ran=False)

Rerun = Callable[[tuple[str, ...], Mapping[str, str]], RerunResult]
BaseRerun = Callable[[tuple[str, ...]], RerunResult]
SessionRun = Callable[[list[str], str, float, Mapping[str, str]], "subprocess.CompletedProcess[str]"]


@dataclass(frozen=True)
class Diagnosis:
    classification: FailureClass
    same_env: RerunResult = NOT_RUN
    scrubbed: RerunResult = NOT_RUN
    base: RerunResult = NOT_RUN
    base_check: str = "not_run"
    environment_suspects: tuple[str, ...] = field(default_factory=tuple)


def scrubbed_environment(env: Mapping[str, str], home: str, tmpdir: str) -> dict[str, str]:
    scrubbed = {name: value for name, value in env.items() if not name.startswith(IDENTITY_PREFIXES)}
    original_home = env.get("HOME") or os.path.expanduser("~")
    # why: a clean HOME must not send uv to an empty cache, which would need the network the container lacks.
    scrubbed["UV_CACHE_DIR"] = env.get("UV_CACHE_DIR") or os.path.join(original_home, ".cache", "uv")
    scrubbed["HOME"] = home
    scrubbed["TMPDIR"] = tmpdir
    return scrubbed


def base_check_of(base: RerunResult) -> str:
    if not base.ran:
        return "unavailable"
    if base.exit_code in (PYTEST_USAGE_ERROR, PYTEST_NO_TESTS_COLLECTED) or _PYTEST_NOT_FOUND.search(base.output):
        return "absent"
    return "passed" if base.passed else "failed"


def classify(
    same_env: RerunResult, scrubbed: RerunResult, base: RerunResult, failing_ids: tuple[str, ...]
) -> FailureClass:
    if same_env.ran and same_env.passed:
        return FailureClass.FLAKY
    if scrubbed.ran and scrubbed.passed:
        return FailureClass.ENVIRONMENT
    base_check = base_check_of(base)
    if base_check == "failed" and failing_ids and set(failing_ids) <= set(base.failing_ids):
        return FailureClass.PRE_EXISTING
    return FailureClass.INTRODUCED


def _scrubbed_rerun(failing_ids: tuple[str, ...], rerun: Rerun, env: Mapping[str, str]) -> RerunResult:
    with tempfile.TemporaryDirectory(prefix="holon-scrubbed-env-") as root:
        home, tmpdir = os.path.join(root, "home"), os.path.join(root, "tmp")
        os.makedirs(home)
        os.makedirs(tmpdir)
        return rerun(failing_ids, scrubbed_environment(env, home, tmpdir))


def diagnose(failing_ids: tuple[str, ...], rerun: Rerun, base_rerun: BaseRerun, env: Mapping[str, str]) -> Diagnosis:
    suspects = tuple(sorted(name for name in env if name.startswith(IDENTITY_PREFIXES)))
    if not failing_ids:
        return Diagnosis(FailureClass.INTRODUCED, environment_suspects=suspects)
    same_env = rerun(failing_ids, env)
    if same_env.ran and same_env.passed:
        return Diagnosis(FailureClass.FLAKY, same_env=same_env, environment_suspects=suspects)
    scrubbed = _scrubbed_rerun(failing_ids, rerun, env)
    if scrubbed.ran and scrubbed.passed:
        return Diagnosis(FailureClass.ENVIRONMENT, same_env, scrubbed, environment_suspects=suspects)
    base = base_rerun(failing_ids)
    return Diagnosis(
        classify(same_env, scrubbed, base, failing_ids),
        same_env,
        scrubbed,
        base,
        base_check_of(base),
        suspects,
    )


class ShortSummaryRunner:
    def __init__(self, session: SessionRun = run_in_process_group) -> None:
        self._session = session
        self.last_output = ""

    def __call__(self, argv: list[str], cwd: str, timeout: float) -> subprocess.CompletedProcess[str]:
        self.last_output = ""
        result = self._session(argv, cwd, timeout, with_short_summary(frozen_env(cwd=cwd)))
        self.last_output = "\n".join(part for part in (result.stdout, result.stderr) if part)
        return result


def rerun_ids_command(failing_ids: tuple[str, ...]) -> list[str]:
    return [*RERUN_COMMAND, *failing_ids]


def run_failing_ids(
    failing_ids: tuple[str, ...], env: Mapping[str, str], cwd: str, session: SessionRun = run_in_process_group
) -> RerunResult:
    started = time.monotonic()
    try:
        result = session(rerun_ids_command(failing_ids), cwd, configured_timeout(), env)
    except (OSError, subprocess.SubprocessError):
        return replace(NOT_RUN, seconds=time.monotonic() - started)
    seconds = time.monotonic() - started
    output = "\n".join(part for part in (result.stdout, result.stderr) if part)
    ids, _excerpts = recorded_failures(output)
    return RerunResult(result.returncode == 0, ids, True, output, result.returncode, seconds, cwd)


def _merge_base(workspace: str, target_ref: str) -> str | None:
    for ref in (f"origin/{target_ref}", target_ref):
        result = run_git(["merge-base", "HEAD", ref], cwd=workspace, check=False)
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    return None


def file_of_test_node(node_id: str) -> str | None:
    if "::" not in node_id:
        return None
    raw = node_id.split("::", 1)[0].strip().replace("\\", "/")
    if not raw or raw.startswith("/"):
        return None
    normalised = posixpath.normpath(raw)
    if normalised in ("", ".", "..") or normalised.startswith("../") or normalised.startswith("/"):
        return None
    return normalised


def changed_paths_since_merge_base(workspace: str, target_ref: str) -> frozenset[str] | None:
    commit = _merge_base(workspace, target_ref)
    if commit is None:
        return None
    diff = run_git(["diff", "--name-only", "-z", "--no-renames", commit], cwd=workspace, check=False)
    untracked = run_git(["ls-files", "--others", "--exclude-standard", "-z"], cwd=workspace, check=False)
    if diff.returncode != 0 or untracked.returncode != 0:
        return None
    paths = (*diff.stdout.split("\0"), *untracked.stdout.split("\0"))
    return frozenset(path for path in paths if path)


def failing_files_untouched(failing_ids: tuple[str, ...], changed_paths: frozenset[str] | None) -> bool:
    if not failing_ids or changed_paths is None:
        return False
    for test_id in failing_ids:
        test_file = file_of_test_node(test_id)
        if test_file is None or test_file in changed_paths:
            return False
    return True


def _normalised_output(result: RerunResult, root: str, *, fallback_snapshot: bool = False) -> str:
    if root:
        return normalise_tree_root(result.output, root)
    if fallback_snapshot:
        return _BASE_SNAPSHOT_PREFIX.sub("<repo>", result.output)
    return result.output


def signatures_match_base(failing_ids: tuple[str, ...], diagnosis: Diagnosis | None, *, workspace: str = "") -> bool:
    if not failing_ids or diagnosis is None:
        return False
    same_env, base = diagnosis.same_env, diagnosis.base
    if not same_env.ran or same_env.passed or not base.ran or base.passed:
        return False
    same_output = _normalised_output(same_env, same_env.cwd or workspace)
    base_output = _normalised_output(base, base.cwd, fallback_snapshot=True)
    same_excerpts = excerpts_by_test(same_output, failing_ids)
    base_excerpts = excerpts_by_test(base_output, failing_ids)
    if any(not same_excerpts.get(test_id) or not base_excerpts.get(test_id) for test_id in failing_ids):
        return False
    return failure_signature(failing_ids, same_excerpts) == failure_signature(failing_ids, base_excerpts)


def pre_existing_refusal_reason(
    workspace: str,
    target_ref: str,
    classification: str | None,
    failing_ids: tuple[str, ...],
    diagnosis: Diagnosis | None,
) -> str | None:
    if classification != FailureClass.PRE_EXISTING:
        return "failure was not classified as pre-existing"
    if (
        not failing_ids
        or diagnosis is None
        or not diagnosis.base.ran
        or diagnosis.base.passed
        or not set(failing_ids) <= set(diagnosis.base.failing_ids)
    ):
        return "tests did not all fail on the base"
    if not signatures_match_base(failing_ids, diagnosis, workspace=workspace):
        return "failure signatures differ from the base"
    changed_paths = changed_paths_since_merge_base(workspace, target_ref)
    if changed_paths is None:
        return "changed files could not be read"
    if not failing_files_untouched(failing_ids, changed_paths):
        return "a failing test file was changed"
    return None


def pre_existing_untouched(
    workspace: str,
    target_ref: str,
    classification: str | None,
    failing_ids: tuple[str, ...],
    diagnosis: Diagnosis | None,
) -> bool:
    return pre_existing_refusal_reason(workspace, target_ref, classification, failing_ids, diagnosis) is None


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


class BaseSnapshot:
    def __init__(self, workspace: str, target_ref: str, session: SessionRun = run_in_process_group) -> None:
        self.workspace = workspace
        self.target_ref = target_ref
        self._session = session

    def environment(self, root: str) -> dict[str, str]:
        env = dict(os.environ)
        env.setdefault("UV_PROJECT_ENVIRONMENT", os.path.join(self.workspace, ".venv"))
        env["PYTHONPATH"] = os.pathsep.join(sorted(glob.glob(os.path.join(root, "apps", "*", "src"))))
        return env

    def __call__(self, failing_ids: tuple[str, ...]) -> RerunResult:
        commit = _merge_base(self.workspace, self.target_ref)
        if commit is None:
            return NOT_RUN
        root = tempfile.mkdtemp(prefix="holon-test-base-")
        try:
            if not _extract_snapshot(self.workspace, commit, root):
                return NOT_RUN
            return run_failing_ids(failing_ids, self.environment(root), root, self._session)
        except Exception as exc:
            logger.warning("Baseline failing-id rerun for %s failed (%s)", self.target_ref, type(exc).__name__)
            return NOT_RUN
        finally:
            shutil.rmtree(root, ignore_errors=True)
