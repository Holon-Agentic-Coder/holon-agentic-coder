from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys

# why: CI's lint-docs runs the unpinned repository Prettier, which wraps differently from the pinned prettier@3.8.4
from sandbox_executor.calibration_format import LINT_DOCS_PRETTIER, PRETTIER_PASSES, PRETTIER_TIMEOUT_SECONDS
from sandbox_executor.plan_artifact_format import MARKDOWN_SUFFIX, WARNING_ERROR_TEXT_LIMIT, format_plan_artifact
from sandbox_executor.redaction import redact_then_truncate
from sandbox_executor.ref_names import INTENT_SUFFIX

logger = logging.getLogger(__name__)

EXECUTIONS_DIR = "executions"
EXECUTION_SEGMENT_PREFIX = "E-"
PLAN_SEGMENT_PREFIX = "P-"
PRETTIER_OUTPUT_LINES = 5


def _is_safe_segment(segment: str) -> bool:
    return bool(segment) and "/" not in segment and "\\" not in segment and ".." not in segment


def own_execution_notes_for_branch(flow_branch: str) -> str | None:
    segments = flow_branch.strip().removesuffix(INTENT_SUFFIX).strip("/").split("/")
    execution_segment = segments[-1]
    if not execution_segment.startswith(EXECUTION_SEGMENT_PREFIX) or not _is_safe_segment(execution_segment):
        return None
    if not any(segment.startswith(PLAN_SEGMENT_PREFIX) for segment in segments[:-1]):
        return None
    return f"{EXECUTIONS_DIR}/{execution_segment}{MARKDOWN_SUFFIX}"


def is_own_execution_notes(path: str, flow_branch: str) -> bool:
    own_notes = own_execution_notes_for_branch(flow_branch)
    return own_notes is not None and path.strip().removeprefix("./") == own_notes


def _repository_prettier(mode: str, notes_rel: str, repo_dir: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*LINT_DOCS_PRETTIER, mode, notes_rel],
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
    if shutil.which("npx") is None:
        return "npx is not on PATH"
    try:
        return _converge(notes_rel, repo_dir)
    except (OSError, subprocess.TimeoutExpired) as could_not_run:
        return f"Prettier could not run: {could_not_run}"


def _warn_prettier_skipped(notes_rel: str, reason: str) -> None:
    bounded_reason = redact_then_truncate(reason, WARNING_ERROR_TEXT_LIMIT) or ""
    message = f"Warning: Prettier formatting skipped for {notes_rel}: {bounded_reason}"
    logger.warning(message)
    print(message, file=sys.stderr)


def _is_markdown_file_inside(notes_rel: str, repo_dir: str) -> bool:
    if os.path.isabs(notes_rel) or os.pardir in notes_rel.replace("\\", "/").split("/"):
        return False
    notes_path = os.path.join(repo_dir, notes_rel)
    if not notes_rel.endswith(MARKDOWN_SUFFIX) or os.path.islink(notes_path) or not os.path.isfile(notes_path):
        return False
    return os.path.realpath(notes_path).startswith(os.path.realpath(repo_dir) + os.sep)


def _notes_bytes(notes_rel: str, repo_dir: str) -> bytes | None:
    try:
        with open(os.path.join(repo_dir, notes_rel), "rb") as notes_file:
            return notes_file.read()
    except OSError:
        return None


def format_execution_notes(notes_rel: str, repo_dir: str) -> bool:
    if not _is_markdown_file_inside(notes_rel, repo_dir):
        return False
    bytes_before = _notes_bytes(notes_rel, repo_dir)
    format_plan_artifact(notes_rel, repo_dir)
    if reason := _prettier_failure(notes_rel, repo_dir):
        _warn_prettier_skipped(notes_rel, reason)
    return _notes_bytes(notes_rel, repo_dir) != bytes_before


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
