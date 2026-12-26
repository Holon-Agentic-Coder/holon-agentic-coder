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

from sandbox_executor.entrypoint.base_snapshot import (
    NOT_RUN as NOT_RUN,
)
from sandbox_executor.entrypoint.base_snapshot import (
    RerunResult as RerunResult,
)
from sandbox_executor.entrypoint.base_snapshot import (
    _extract_snapshot as _extract_snapshot,
)
from sandbox_executor.entrypoint.base_snapshot import (
    _init_snapshot_git_repo,
    _strip_git_repo_env,
)
from sandbox_executor.entrypoint.base_snapshot import (
    _merge_base as _merge_base,
)
from sandbox_executor.entrypoint.failure_comparison import (
    failure_records_match,
    has_runner_setup_or_collection_error,
)
from sandbox_executor.entrypoint.failure_records import (
    FULL_TEXT_RECORD,
    RecordRequest,
    RunRecords,
    extract_failing_ids,
    run_with_records,
)
from sandbox_executor.entrypoint.failure_records import SessionRun as SessionRun
from sandbox_executor.entrypoint.review_failure_detail import with_short_summary
from sandbox_executor.entrypoint.test_failure_record import (
    IDENTITY_PREFIXES,
    excerpts_by_test,
    failure_signature,
)
from sandbox_executor.entrypoint.test_measurement import configured_timeout, run_in_process_group
from sandbox_executor.entrypoint.uv_lock import frozen_env
from sandbox_executor.git import run_git

logger = logging.getLogger(__name__)

PYTEST_NO_TESTS_COLLECTED = 5
PYTEST_USAGE_ERROR = 4
# why: a selected id missing on the merged base means the test is new there, not failing, whatever the exit code.
_PYTEST_NOT_FOUND = re.compile(r"^ERROR: not found: ", re.MULTILINE)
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


Rerun = Callable[[tuple[str, ...], Mapping[str, str]], RerunResult]
BaseRerun = Callable[[tuple[str, ...]], RerunResult]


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
    recorded = base.records is not None and base.records.readable and base.records.tests > 0
    if base.exit_code in (PYTEST_USAGE_ERROR, PYTEST_NO_TESTS_COLLECTED) or (
        not recorded and _PYTEST_NOT_FOUND.search(base.output)
    ):
        return "absent"
    if not base.passed and (base.exit_code != 1 or has_runner_setup_or_collection_error(base.records, base.output)):
        return "unmeasured"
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


def rerun_result(
    result: subprocess.CompletedProcess[str], seconds: float, cwd: str, records: RunRecords | None
) -> RerunResult:
    output = "\n".join(part for part in (result.stdout, result.stderr) if part)
    # why: a message can imitate the printed summary, so the printed ids serve only a run without a readable record.
    ids = records.failing_ids if records is not None and records.readable else extract_failing_ids(output)
    return RerunResult(result.returncode == 0, ids, True, output, result.returncode, seconds, cwd, records)


def run_failing_ids(
    failing_ids: tuple[str, ...],
    env: Mapping[str, str],
    cwd: str,
    session: SessionRun = run_in_process_group,
    *,
    records: RecordRequest | None = None,
) -> RerunResult:
    started = time.monotonic()
    try:
        if records is None:
            result, run_records = session(rerun_ids_command(failing_ids), cwd, configured_timeout(), env), None
        else:
            result, run_records = run_with_records(
                failing_ids,
                lambda argv, record_env: session(argv, cwd, configured_timeout(), record_env),
                env,
                records,
            )
    except (OSError, subprocess.SubprocessError):
        return replace(NOT_RUN, seconds=time.monotonic() - started)
    return rerun_result(result, time.monotonic() - started, cwd, run_records)


class BaseSnapshot:
    def __init__(
        self, workspace: str, target_ref: str, session: SessionRun = run_in_process_group, *, records: bool = False
    ) -> None:
        self.workspace = workspace
        self.target_ref = target_ref
        self._session = session
        self._records = FULL_TEXT_RECORD if records else None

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
        try:
            if not _extract_snapshot(self.workspace, commit, root):
                return NOT_RUN
            env = self.environment(root)
            if not _init_snapshot_git_repo(root, env):
                return NOT_RUN
            return run_failing_ids(failing_ids, env, root, self._session, records=self._records)
        except (OSError, subprocess.SubprocessError, tarfile.TarError, RuntimeError) as exc:
            logger.warning("Baseline failing-id rerun for %s failed (%s)", self.target_ref, type(exc).__name__)
            return NOT_RUN
        finally:
            shutil.rmtree(root, ignore_errors=True)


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


def signatures_match_base(failing_ids: tuple[str, ...], diagnosis: Diagnosis | None) -> bool:
    if not failing_ids or diagnosis is None:
        return False
    same_env, base = diagnosis.same_env, diagnosis.base
    if not same_env.ran or same_env.passed or not base.ran or base.passed:
        return False
    same_excerpts = excerpts_by_test(same_env.output, failing_ids)
    base_excerpts = excerpts_by_test(base.output, failing_ids)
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
    if not failure_records_match(failing_ids, diagnosis.same_env, diagnosis.base):
        return "failure records differ from the base"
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
    # why: a re-run that asked for no runner record carries none; a record run always carries one, unreadable or not.
    if diagnosis is not None and diagnosis.same_env.records is None and diagnosis.base.records is None:
        if classification != FailureClass.PRE_EXISTING or not failing_ids:
            return False
        if not diagnosis.base.ran or diagnosis.base.passed or not set(failing_ids) <= set(diagnosis.base.failing_ids):
            return False
        if not signatures_match_base(failing_ids, diagnosis):
            return False
        changed_paths = changed_paths_since_merge_base(workspace, target_ref)
        return changed_paths is not None and failing_files_untouched(failing_ids, changed_paths)
    return pre_existing_refusal_reason(workspace, target_ref, classification, failing_ids, diagnosis) is None
