from __future__ import annotations

import functools
import json
import logging
import subprocess
import time
from collections.abc import Callable, Iterable
from typing import Any

from sandbox_executor.flow.github import merge
from sandbox_executor.flow.github.adapter import _parse_positive_pr_number
from sandbox_executor.git import is_metadata_path
from sandbox_executor.pr_patch_paths import patch_paths
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.touch_set import normalise_touch_path
from sandbox_executor.transient_infra import retry_transient_infra

_LOGGER = logging.getLogger(__name__)
_DIFF_TOO_LARGE_MARKERS = ("http 406", "too_large")


def _normalise_changed_paths(raw_paths: Iterable[str]) -> tuple[str, ...]:
    normalised = (normalise_touch_path(path) for path in raw_paths)
    return tuple(dict.fromkeys(path for path in normalised if path and not is_metadata_path(path)))


def _format_command_failure(command: str, result: subprocess.CompletedProcess[str]) -> str:
    detail = redact_agent_secrets((result.stderr or "").strip())[:300]
    return f"'{command}' failed: {detail or 'no output'}"


def _gh_failure_detail(result: subprocess.CompletedProcess[str]) -> str:
    return "" if result.returncode == 0 else result.stderr or ""


def _is_diff_too_large(result: subprocess.CompletedProcess[str]) -> bool:
    output = ((result.stderr or "").strip() or (result.stdout or "")).lower()
    return any(marker in output for marker in _DIFF_TOO_LARGE_MARKERS)


def _extract_entry_paths(entry: Any, command: str) -> list[str] | str:
    if not isinstance(entry, dict):
        return f"'{command}' returned a non-object file entry"
    filename = entry.get("filename")
    if not isinstance(filename, str) or not filename.strip():
        return f"'{command}' returned a file entry without a valid filename"
    previous = entry.get("previous_filename")
    if previous is not None and not isinstance(previous, str):
        return f"'{command}' returned a file entry with a non-string previous_filename"
    return [filename, previous] if previous else [filename]


def _parse_slurped_pr_files(stdout: str, command: str) -> list[list[str]] | str:
    if not stdout.strip():
        return f"'{command}' returned empty output"
    try:
        pages = json.loads(stdout)
    except json.JSONDecodeError:
        return f"'{command}' returned output that is not JSON"
    if not isinstance(pages, list):
        return f"'{command}' returned JSON that is not a list of pages"
    names_by_file: list[list[str]] = []
    for page in pages:
        if not isinstance(page, list):
            return f"'{command}' returned a page that is not a list"
        for entry in page:
            extracted = _extract_entry_paths(entry, command)
            if isinstance(extracted, str):
                return extracted
            names_by_file.append(extracted)
    return names_by_file


def _pull_request_files_via_api(
    run_gh: merge.GhRunner, number: int, repo_dir: str, sleep_fn: Callable[[float], None] = time.sleep
) -> list[list[str]] | str:
    endpoint = f"repos/{{owner}}/{{repo}}/pulls/{number}/files"
    command = f"gh api {endpoint}"
    result = retry_transient_infra(
        functools.partial(run_gh, ["api", "--paginate", "--slurp", endpoint], repo_dir),
        _gh_failure_detail,
        _LOGGER.warning,
        sleep_fn=sleep_fn,
    )
    if result.returncode != 0:
        return _format_command_failure(command, result)
    return _parse_slurped_pr_files(result.stdout or "", command)


def _pull_request_changed_files(
    run_gh: merge.GhRunner, number: int, repo_dir: str, sleep_fn: Callable[[float], None] = time.sleep
) -> tuple[str, ...] | str:
    result = retry_transient_infra(
        functools.partial(run_gh, ["pr", "diff", str(number), "--color", "never"], repo_dir),
        _gh_failure_detail,
        _LOGGER.warning,
        sleep_fn=sleep_fn,
    )
    if result.returncode == 0:
        return _normalise_changed_paths(patch_paths(result.stdout or ""))
    if _is_diff_too_large(result):
        names_by_file = _pull_request_files_via_api(run_gh, number, repo_dir, sleep_fn)
        if isinstance(names_by_file, str):
            return names_by_file
        return _normalise_changed_paths(name for names in names_by_file for name in names)
    return _format_command_failure(f"gh pr diff {number}", result)


def read_head_changed_paths(
    run_gh: merge.GhRunner, pr_number: str, repo_dir: str, sleep_fn: Callable[[float], None] = time.sleep
) -> tuple[str, ...] | str:
    number = _parse_positive_pr_number(pr_number)
    if number is None:
        return "the pull request number is not a positive whole number"
    result = retry_transient_infra(
        functools.partial(run_gh, ["pr", "diff", str(number), "--name-only"], repo_dir),
        _gh_failure_detail,
        _LOGGER.warning,
        sleep_fn=sleep_fn,
    )
    if result.returncode == 0:
        return tuple(line.strip() for line in (result.stdout or "").splitlines() if line.strip())
    if _is_diff_too_large(result):
        names_by_file = _pull_request_files_via_api(run_gh, number, repo_dir, sleep_fn)
        if isinstance(names_by_file, str):
            return names_by_file
        return tuple(names[0] for names in names_by_file)
    return _format_command_failure(f"gh pr diff {number} --name-only", result)
