from __future__ import annotations

import logging
import subprocess
import sys

from sandbox_executor.calibration_format import PRETTIER_PASSES, PRETTIER_TIMEOUT_SECONDS, resolve_prettier_command
from sandbox_executor.plan_artifact_format import (
    MARKDOWN_SUFFIX,
    WARNING_ERROR_TEXT_LIMIT,
    artifact_bytes,
    format_plan_artifact,
    is_markdown_file_inside,
)
from sandbox_executor.prettier_config_guard import config_isolation_flags
from sandbox_executor.redaction import redact_then_truncate
from sandbox_executor.ref_names import INTENT_SUFFIX

logger = logging.getLogger(__name__)

EXECUTIONS_DIR = "executions"
EXECUTION_SEGMENT_PREFIX = "E-"
PLAN_SEGMENT_PREFIX = "P-"
PRETTIER_OUTPUT_LINES = 5
_NO_PRETTIER_COMMAND = "no prettier binary found and npx is not on PATH"


def own_execution_notes_for_branch(flow_branch: str) -> str | None:
    segments = flow_branch.strip().removesuffix(INTENT_SUFFIX).strip("/").split("/")
    execution_segment = segments[-1]
    segment_is_safe = (
        bool(execution_segment)
        and "/" not in execution_segment
        and "\\" not in execution_segment
        and ".." not in execution_segment
    )
    if not execution_segment.startswith(EXECUTION_SEGMENT_PREFIX) or not segment_is_safe:
        return None
    if not any(segment.startswith(PLAN_SEGMENT_PREFIX) for segment in segments[:-1]):
        return None
    return f"{EXECUTIONS_DIR}/{execution_segment}{MARKDOWN_SUFFIX}"


def is_own_execution_notes(path: str, flow_branch: str) -> bool:
    own_notes = own_execution_notes_for_branch(flow_branch)
    return own_notes is not None and path.strip().removeprefix("./") == own_notes


def _repository_prettier(mode: str, notes_rel: str, repo_dir: str) -> subprocess.CompletedProcess[str]:
    cmd = resolve_prettier_command(repo_dir)
    if cmd is None:
        raise FileNotFoundError(_NO_PRETTIER_COMMAND)
    return subprocess.run(
        [*cmd, *config_isolation_flags(repo_dir, notes_rel), mode, notes_rel],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        timeout=PRETTIER_TIMEOUT_SECONDS,
        check=False,
    )


def _summarise(label: str, proc: subprocess.CompletedProcess[str]) -> str:
    output = f"{proc.stdout or ''}{proc.stderr or ''}".strip().splitlines()[:PRETTIER_OUTPUT_LINES]
    return f"{label} exited {proc.returncode}: " + " | ".join(output)


def _converge(notes_rel: str, repo_dir: str) -> str | None:
    reason = None
    for _ in range(PRETTIER_PASSES):
        write = _repository_prettier("--write", notes_rel, repo_dir)
        if write.returncode != 0:
            return _summarise("write", write)
        check = _repository_prettier("--check", notes_rel, repo_dir)
        if check.returncode == 0:
            return None
        reason = _summarise("check", check)
    return reason


def _prettier_failure(notes_rel: str, repo_dir: str) -> str | None:
    if resolve_prettier_command(repo_dir) is None:
        return _NO_PRETTIER_COMMAND
    try:
        return _converge(notes_rel, repo_dir)
    except (OSError, subprocess.TimeoutExpired) as could_not_run:
        return f"Prettier could not run: {could_not_run}"


def _warn_prettier_skipped(notes_rel: str, reason: str) -> None:
    bounded_reason = redact_then_truncate(reason, WARNING_ERROR_TEXT_LIMIT) or ""
    message = f"Warning: Prettier formatting skipped for {notes_rel}: {bounded_reason}"
    logger.warning(message)
    print(message, file=sys.stderr)


def format_execution_notes(notes_rel: str, repo_dir: str) -> bool:
    if not is_markdown_file_inside(notes_rel, repo_dir):
        return False
    bytes_before = artifact_bytes(notes_rel, repo_dir)
    format_plan_artifact(notes_rel, repo_dir)
    if reason := _prettier_failure(notes_rel, repo_dir):
        _warn_prettier_skipped(notes_rel, reason)
    return artifact_bytes(notes_rel, repo_dir) != bytes_before


def format_own_execution_notes(repo_dir: str, flow_branch: str) -> bool:
    own_notes = own_execution_notes_for_branch(flow_branch)
    if own_notes is None or not format_execution_notes(own_notes, repo_dir):
        return False
    logger.info("Formatted the flow's own execution notes: %s", own_notes)
    return True


def resolver_stage_pathspec(flow_branch: str, applied_any: bool, base_pathspec: list[str]) -> list[str]:
    own_notes = own_execution_notes_for_branch(flow_branch)
    if applied_any or own_notes is None:
        return base_pathspec
    return ["--", own_notes]
