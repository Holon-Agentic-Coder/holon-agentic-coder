from __future__ import annotations

import json
import logging
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath

from sandbox_executor.entrypoint.executor_impacted_tests import (
    TARGETED_COMMAND_PREFIX as _CMD_PREFIX,
)
from sandbox_executor.entrypoint.failure_comparison import (
    initial_session_clearable,
    replace_checkout_root,
)
from sandbox_executor.entrypoint.resolver_doc_only import _register_untracked
from sandbox_executor.entrypoint.targeted_test_mode import (
    TEST_MODE_TARGETED,
    UNIT_TEST_MARKER_SELECTION,
)
from sandbox_executor.entrypoint.test_failure_classify import (
    BaseRerun,
    BaseSnapshot,
    RerunResult,
    ShortSummaryRunner,
    base_check_of,
)
from sandbox_executor.entrypoint.test_failure_record import (
    excerpts_by_test,
    failure_signature,
    recorded_failures,
)
from sandbox_executor.entrypoint.test_measurement import (
    Runner,
    TestMeasurement,
    checkout_identity,
    configured_timeout,
    measure_command,
    record_finished_run,
)

logger = logging.getLogger("holon.entrypoint.whole_tree_tests")

WHOLE_TREE_TESTS_RELPATH = ("holon-config", "hygiene", "whole_tree_tests.json")
WHOLE_TREE_PARALLEL_ARGS = ("-n", "auto", "--dist", "worksteal")

STATUS_ABSENT = "absent"
STATUS_PASSED = "passed"
STATUS_CLEARED_PRE_EXISTING = "cleared_pre_existing"
STATUS_FAILED = "failed"

LogFn = Callable[[str], None]
GitCmd = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class WholeTreeTestResult:
    status: str
    measurement: TestMeasurement | None = None
    output: str = ""
    failing_ids: tuple[str, ...] = ()
    excerpts: dict[str, str] = field(default_factory=dict)
    pre_existing_ids: tuple[str, ...] = ()
    file_count: int = 0
    seconds: float = 0.0
    error_reason: str | None = None

    @property
    def blocks_push(self) -> bool:
        return self.status == STATUS_FAILED


class _CapturingRunner:
    def __init__(self, runner: Runner) -> None:
        self._runner = runner
        self.last_output = ""

    def __call__(self, argv: list[str], cwd: str, timeout: float) -> subprocess.CompletedProcess[str]:
        self.last_output = ""
        result = self._runner(argv, cwd, timeout)
        self.last_output = "\n".join(part for part in (result.stdout, result.stderr) if part)
        return result


def _is_valid_relpath(raw: str) -> bool:
    if not raw or "\\" in raw:
        return False
    pure = PurePosixPath(raw)
    return bool(pure.parts) and not pure.is_absolute() and ".." not in pure.parts and not pure.parts[0].startswith("-")


def _validate_entries(
    raw_entries: object, repo_root: Path, rel_display: str
) -> tuple[tuple[str, ...] | None, str | None]:
    if not isinstance(raw_entries, list) or not raw_entries or not all(isinstance(item, str) for item in raw_entries):
        return None, f"{rel_display} must contain a non-empty 'tests' list of paths"
    seen: set[str] = set()
    validated: list[str] = []
    for entry in raw_entries:
        if not _is_valid_relpath(entry):
            return None, f"{rel_display} contains an invalid path entry: {entry!r}"
        if entry in seen:
            return None, f"{rel_display} lists a duplicate entry: {entry}"
        if not (repo_root / entry).is_file():
            return None, f"{rel_display} names a missing test file: {entry}"
        seen.add(entry)
        validated.append(entry)
    return tuple(validated), None


def load_whole_tree_tests(repo_dir: str) -> tuple[tuple[str, ...] | None, str | None]:
    repo_root = Path(repo_dir)
    registry = repo_root.joinpath(*WHOLE_TREE_TESTS_RELPATH)
    rel_display = "/".join(WHOLE_TREE_TESTS_RELPATH)
    if not registry.exists() and not registry.is_symlink():
        return None, None
    try:
        payload = json.loads(registry.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"could not read {rel_display}: {type(exc).__name__}: {exc}"
    if not isinstance(payload, dict):
        return None, f"{rel_display} must be a JSON object with a 'tests' list"
    return _validate_entries(payload.get("tests"), repo_root, rel_display)


def whole_tree_test_command(files: Sequence[str]) -> tuple[str, ...]:
    return (*_CMD_PREFIX, *WHOLE_TREE_PARALLEL_ARGS, *UNIT_TEST_MARKER_SELECTION, *files)


def _normalised_excerpts(output: str, failing_ids: tuple[str, ...], root: str) -> dict[str, str]:
    raw = excerpts_by_test(output, failing_ids)
    return {test_id: replace_checkout_root(text, root) for test_id, text in raw.items()}


def _matches_base_failure(
    repo_dir: str,
    failing_ids: tuple[str, ...],
    output: str,
    base: RerunResult,
) -> bool:
    if base_check_of(base) != "failed":
        return False
    if not failing_ids or not set(failing_ids) <= set(base.failing_ids):
        return False
    same_excerpts = _normalised_excerpts(output, failing_ids, repo_dir)
    base_excerpts = _normalised_excerpts(base.output, failing_ids, base.cwd)
    if any(not same_excerpts.get(test_id) or not base_excerpts.get(test_id) for test_id in failing_ids):
        return False
    return failure_signature(failing_ids, same_excerpts) == failure_signature(failing_ids, base_excerpts)


def _failed_config_result(reason: str) -> WholeTreeTestResult:
    measurement = TestMeasurement(None, None, None, None, 1, reason, reason, mode=TEST_MODE_TARGETED, seconds=0.0)
    return WholeTreeTestResult(
        status=STATUS_FAILED,
        measurement=measurement,
        output=reason,
        error_reason=reason,
    )


def format_whole_tree_failure(result: WholeTreeTestResult) -> str:
    if result.error_reason and not result.failing_ids:
        return f"Whole-tree tests failed: {result.error_reason}"
    parts: list[str] = ["Whole-tree tests failed."]
    if result.failing_ids:
        parts.append("Failing tests:\n" + "\n".join(f"- {test_id}" for test_id in result.failing_ids))
    if result.excerpts:
        blocks = [f"[{test_id}]\n{excerpt}" for test_id, excerpt in result.excerpts.items() if excerpt]
        if blocks:
            parts.append("Failure messages:\n" + "\n\n".join(blocks))
    elif result.output:
        parts.append(result.output)
    return "\n\n".join(parts)


@dataclass(frozen=True)
class WholeTreeRunOptions:
    target_ref: str = "main"
    runner: Runner | None = None
    base_rerun: BaseRerun | None = None
    register_untracked: bool = False
    git_cmd: GitCmd | None = None
    untracked_pathspec: Sequence[str] = ()
    timeout: float | None = None
    log_fn: LogFn | None = None


def _resolve_runner(runner: Runner | None) -> ShortSummaryRunner | _CapturingRunner:
    if isinstance(runner, ShortSummaryRunner):
        return runner
    if runner is not None:
        return _CapturingRunner(runner)
    return ShortSummaryRunner()


def _register_repo_untracked(repo_dir: str, git_cmd: GitCmd | None, pathspec: Sequence[str] = ()) -> str | None:
    git_runner: GitCmd = git_cmd or (
        lambda args, *, cwd, check=False: subprocess.run(
            list(args), cwd=cwd, capture_output=True, text=True, check=check
        )
    )
    return _register_untracked(repo_dir, git_runner, list(pathspec))


def _cleared_pre_existing_result(
    repo_dir: str,
    files: tuple[str, ...],
    measurement: TestMeasurement,
    output: str,
    opts: WholeTreeRunOptions,
) -> WholeTreeTestResult | None:
    failing_ids, excerpts = recorded_failures(output)
    if not failing_ids or not initial_session_clearable(measurement.exit_code, output, failing_ids):
        return None
    compare = opts.base_rerun or BaseSnapshot(repo_dir, opts.target_ref)
    if not _matches_base_failure(repo_dir, failing_ids, output, compare(failing_ids)):
        return None
    emit = opts.log_fn or logger.info
    emit(f"Whole-tree tests: cleared pre-existing failure(s) on {opts.target_ref}: {', '.join(failing_ids)}")
    record_finished_run(checkout_identity(repo_dir), True, "", files)
    return WholeTreeTestResult(
        status=STATUS_CLEARED_PRE_EXISTING,
        measurement=measurement,
        output=output,
        failing_ids=failing_ids,
        excerpts=excerpts,
        pre_existing_ids=failing_ids,
        file_count=len(files),
        seconds=measurement.seconds or 0.0,
    )


def _failed_or_cleared_result(
    repo_dir: str,
    files: tuple[str, ...],
    measurement: TestMeasurement,
    output: str,
    opts: WholeTreeRunOptions,
) -> WholeTreeTestResult:
    cleared = _cleared_pre_existing_result(repo_dir, files, measurement, output, opts)
    if cleared is not None:
        return cleared
    failing_ids, excerpts = recorded_failures(output)
    return WholeTreeTestResult(
        STATUS_FAILED,
        measurement,
        output,
        failing_ids,
        excerpts,
        file_count=len(files),
        seconds=measurement.seconds or 0.0,
        error_reason=measurement.run_error,
    )


def run_whole_tree_tests(
    repo_dir: str,
    *,
    target_ref: str | None = None,
    register_untracked: bool = False,
    options: WholeTreeRunOptions | None = None,
) -> WholeTreeTestResult:
    opts = options or WholeTreeRunOptions()
    if target_ref is not None:
        opts = replace(opts, target_ref=target_ref)
    emit = opts.log_fn or logger.info
    files, load_error = load_whole_tree_tests(repo_dir)
    if load_error is not None:
        emit(f"Whole-tree tests: {load_error}")
        return _failed_config_result(load_error)
    if not files:
        return WholeTreeTestResult(status=STATUS_ABSENT)

    if register_untracked or opts.register_untracked:
        reg_error = _register_repo_untracked(repo_dir, opts.git_cmd, opts.untracked_pathspec)
        if reg_error is not None:
            reason = f"could not register untracked files before whole-tree tests: {reg_error}"
            emit(f"Whole-tree tests: {reason}")
            return _failed_config_result(reason)

    limit = opts.timeout if opts.timeout is not None else configured_timeout()
    active_runner = _resolve_runner(opts.runner)
    measurement = replace(
        measure_command(whole_tree_test_command(files), repo_dir, limit, active_runner),
        mode=TEST_MODE_TARGETED,
    )
    seconds = measurement.seconds or 0.0
    output = active_runner.last_output or measurement.output_excerpt
    emit(f"Whole-tree tests: {len(files)} file(s) in {seconds:.1f}s")

    if measurement.exit_code == 0 and (measurement.rate is None or measurement.rate >= 1.0):
        return WholeTreeTestResult(STATUS_PASSED, measurement, output, file_count=len(files), seconds=seconds)

    return _failed_or_cleared_result(repo_dir, files, measurement, output, opts)
