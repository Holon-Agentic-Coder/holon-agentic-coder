from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from enum import StrEnum

from sandbox_executor.plan_paths import (
    PLAN_FILE_PATTERN,
    PLAN_FILE_SUFFIX,
    calibration_report_for_branch,
    is_calibration_report_path,
    legacy_plan_file_rel,
    plan_file_for_branch,
    split_plan_branch,
)
from sandbox_executor.redaction import redact_then_truncate

logger = logging.getLogger(__name__)

RUFF_FORMAT_TIMEOUT_SECONDS = 120
PREVIEW_REFUSAL_MARKER = "enable preview mode"
MARKDOWN_SUFFIX = PLAN_FILE_SUFFIX
WARNING_ERROR_TEXT_LIMIT = 400
RUFF_NOT_FOUND_REASON = "ruff executable not found"


class FenceFormatStatus(StrEnum):
    FORMATTED = "formatted"
    UNCHANGED = "unchanged"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class FenceFormatOutcome:
    artifact: str
    status: FenceFormatStatus
    reason: str = ""


@dataclass(frozen=True)
class _RuffRun:
    succeeded: bool
    error_text: str = ""


def _ruff_command_prefix() -> tuple[str, ...]:
    ruff_on_path = shutil.which("ruff")
    if ruff_on_path:
        return (ruff_on_path,)
    uv_on_path = shutil.which("uv")
    if uv_on_path:
        return (uv_on_path, "run", "--frozen", "ruff")
    return ()


def _run_ruff_format(command_prefix: tuple[str, ...], artifact_rel: str, repo_dir: str, preview: bool) -> _RuffRun:
    preview_args = ("--preview",) if preview else ()
    try:
        completed = subprocess.run(
            [*command_prefix, "format", *preview_args, artifact_rel],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            timeout=RUFF_FORMAT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as could_not_run:
        return _RuffRun(succeeded=False, error_text=f"ruff could not run: {could_not_run}")
    if completed.returncode == 0:
        return _RuffRun(succeeded=True)
    output = f"{completed.stderr or ''}\n{completed.stdout or ''}".strip()
    return _RuffRun(succeeded=False, error_text=f"ruff exited {completed.returncode}: {output}")


def _run_ruff_format_on_markdown(command_prefix: tuple[str, ...], artifact_rel: str, repo_dir: str) -> _RuffRun:
    stable_run = _run_ruff_format(command_prefix, artifact_rel, repo_dir, preview=False)
    if stable_run.succeeded or PREVIEW_REFUSAL_MARKER not in stable_run.error_text:
        return stable_run
    # why: ruff 0.15 formats Markdown only in preview mode, ruff 0.16 and later format it without the flag
    return _run_ruff_format(command_prefix, artifact_rel, repo_dir, preview=True)


def is_markdown_file_inside(artifact_rel: str, repo_dir: str) -> bool:
    if os.path.isabs(artifact_rel) or os.pardir in artifact_rel.replace("\\", "/").split("/"):
        return False
    if not artifact_rel.endswith(MARKDOWN_SUFFIX):
        return False
    artifact_path = os.path.join(repo_dir, artifact_rel)
    if os.path.islink(artifact_path) or not os.path.isfile(artifact_path):
        return False
    resolved_repo_dir = os.path.realpath(repo_dir)
    return os.path.realpath(artifact_path).startswith(resolved_repo_dir + os.sep)


def artifact_bytes(artifact_rel: str, repo_dir: str) -> bytes | None:
    try:
        with open(os.path.join(repo_dir, artifact_rel), "rb") as artifact_file:
            return artifact_file.read()
    except OSError:
        return None


def _skipped_with_warning(artifact_rel: str, reason: str) -> FenceFormatOutcome:
    bounded_reason = redact_then_truncate(reason, WARNING_ERROR_TEXT_LIMIT) or ""
    message = f"Warning: python fence formatting skipped for {artifact_rel}: {bounded_reason}"
    logger.warning(message)
    return FenceFormatOutcome(artifact_rel, FenceFormatStatus.SKIPPED, bounded_reason)


def format_plan_artifact(artifact_rel: str, repo_dir: str) -> FenceFormatOutcome:
    if not is_markdown_file_inside(artifact_rel, repo_dir):
        return FenceFormatOutcome(artifact_rel, FenceFormatStatus.SKIPPED, "not a Markdown file inside the repository")
    command_prefix = _ruff_command_prefix()
    if not command_prefix:
        return _skipped_with_warning(artifact_rel, RUFF_NOT_FOUND_REASON)
    bytes_before = artifact_bytes(artifact_rel, repo_dir)
    if bytes_before is None:
        return _skipped_with_warning(artifact_rel, "the file could not be read")
    ruff_run = _run_ruff_format_on_markdown(command_prefix, artifact_rel, repo_dir)
    if not ruff_run.succeeded:
        return _skipped_with_warning(artifact_rel, ruff_run.error_text)
    if artifact_bytes(artifact_rel, repo_dir) == bytes_before:
        return FenceFormatOutcome(artifact_rel, FenceFormatStatus.UNCHANGED)
    return FenceFormatOutcome(artifact_rel, FenceFormatStatus.FORMATTED)


def _plan_artifacts_derived_from(flow_branch: str) -> tuple[str, str]:
    return plan_file_for_branch(flow_branch), calibration_report_for_branch(flow_branch)


def is_own_plan_artifact(path: str, flow_branch: str) -> bool:
    plan_file, calibration_report = _plan_artifacts_derived_from(flow_branch)
    candidate = path.strip().removeprefix("./")
    if candidate == plan_file:
        return re.fullmatch(PLAN_FILE_PATTERN, candidate) is not None
    return candidate == calibration_report and is_calibration_report_path(candidate)


def own_plan_artifacts_for_branch(flow_branch: str) -> tuple[str, ...]:
    return tuple(
        artifact
        for artifact in _plan_artifacts_derived_from(flow_branch)
        if artifact and is_own_plan_artifact(artifact, flow_branch)
    )


def is_own_plan_or_legacy_artifact(path: str, flow_branch: str) -> bool:
    if is_own_plan_artifact(path, flow_branch):
        return True
    _, plan_id = split_plan_branch(flow_branch)
    if not plan_id:
        return False
    return path.strip().removeprefix("./") == legacy_plan_file_rel(plan_id)


def format_own_plan_artifacts(repo_dir: str, flow_branch: str) -> tuple[FenceFormatOutcome, ...]:
    outcomes = tuple(
        format_plan_artifact(artifact, repo_dir)
        for artifact in _plan_artifacts_derived_from(flow_branch)
        if is_own_plan_artifact(artifact, flow_branch) and is_markdown_file_inside(artifact, repo_dir)
    )
    formatted = [outcome.artifact for outcome in outcomes if outcome.status is FenceFormatStatus.FORMATTED]
    if formatted:
        logger.info("Formatted python fences in the flow's own plan artifacts: %s", ", ".join(formatted))
    return outcomes
