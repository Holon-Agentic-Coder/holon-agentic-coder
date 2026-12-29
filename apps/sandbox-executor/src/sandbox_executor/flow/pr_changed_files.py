from __future__ import annotations

import functools
import json
import logging
import subprocess
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from sandbox_executor.flow.github import merge
from sandbox_executor.flow.github.adapter import _parse_positive_pr_number
from sandbox_executor.flow.in_flight_rest import forget_refusals_answered_over_rest
from sandbox_executor.git import is_metadata_path
from sandbox_executor.github_rate_limit_wait import is_graphql_rate_limit_refusal
from sandbox_executor.pr_patch_paths import patch_paths
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.touch_set import normalise_touch_path
from sandbox_executor.transient_infra import retry_transient_infra

_LOGGER = logging.getLogger(__name__)
_DIFF_TOO_LARGE_MARKERS = ("http 406", "too_large")
_FILES_ENDPOINT = "repos/{{owner}}/{{repo}}/pulls/{number}/files"
_FAILURE_DETAIL_LIMIT = 300
# why: GitHub ends the files listing of a pull request at this many files without an error or a further page
_FILES_LISTING_LIMIT = 3000
_INVALID_NUMBER_FAILURE = "the pull request number is not a positive whole number"


@dataclass(frozen=True)
class PullRequestPatch:
    text: str
    unread_reason: str | None = None


@dataclass(frozen=True)
class _ListedFile:
    names: tuple[str, ...]
    patch: str | None


def _normalise_changed_paths(raw_paths: Iterable[str]) -> tuple[str, ...]:
    normalised = (normalise_touch_path(path) for path in raw_paths)
    return tuple(dict.fromkeys(path for path in normalised if path and not is_metadata_path(path)))


def _format_command_failure(command: str, result: subprocess.CompletedProcess[str]) -> str:
    detail = redact_agent_secrets((result.stderr or "").strip())[:_FAILURE_DETAIL_LIMIT]
    return f"'{command}' failed: {detail or 'no output'}"


def _gh_failure_detail(result: subprocess.CompletedProcess[str]) -> str:
    return "" if result.returncode == 0 else result.stderr or ""


def _is_diff_too_large(result: subprocess.CompletedProcess[str]) -> bool:
    output = ((result.stderr or "").strip() or (result.stdout or "")).lower()
    return any(marker in output for marker in _DIFF_TOO_LARGE_MARKERS)


def _entry_patch(entry: dict[str, Any]) -> str | None:
    patch = entry.get("patch")
    if isinstance(patch, str) and patch.strip():
        return patch
    renamed_without_changes = entry.get("status") == "renamed" and entry.get("changes") == 0
    return "" if renamed_without_changes else None


def _parse_listed_file(entry: Any, command: str) -> _ListedFile | str:
    if not isinstance(entry, dict):
        return f"'{command}' returned a non-object file entry"
    filename = entry.get("filename")
    if not isinstance(filename, str) or not filename.strip():
        return f"'{command}' returned a file entry without a valid filename"
    previous = entry.get("previous_filename")
    if previous is not None and not isinstance(previous, str):
        return f"'{command}' returned a file entry with a non-string previous_filename"
    return _ListedFile((filename, previous) if previous else (filename,), _entry_patch(entry))


def _parse_slurped_pr_files(stdout: str, command: str) -> list[_ListedFile] | str:
    if not stdout.strip():
        return f"'{command}' returned empty output"
    try:
        pages = json.loads(stdout)
    except json.JSONDecodeError:
        return f"'{command}' returned output that is not JSON"
    if not isinstance(pages, list):
        return f"'{command}' returned JSON that is not a list of pages"
    listed_files: list[_ListedFile] = []
    for page in pages:
        if not isinstance(page, list):
            return f"'{command}' returned a page that is not a list"
        for entry in page:
            listed_file = _parse_listed_file(entry, command)
            if isinstance(listed_file, str):
                return listed_file
            listed_files.append(listed_file)
    return listed_files


def _pull_request_files_via_api(
    run_gh: merge.GhRunner, number: int, repo_dir: str, sleep_fn: Callable[[float], None] = time.sleep
) -> list[_ListedFile] | str:
    endpoint = _FILES_ENDPOINT.format(number=number)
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


def _truncated_listing_reason(listed_files: list[_ListedFile]) -> str | None:
    if len(listed_files) < _FILES_LISTING_LIMIT:
        return None
    return f"the files listing reached GitHub's limit of {_FILES_LISTING_LIMIT} files"


def _changed_files_over_rest(
    run_gh: merge.GhRunner, number: int, repo_dir: str, sleep_fn: Callable[[float], None]
) -> tuple[str, ...] | str:
    listed_files = _pull_request_files_via_api(run_gh, number, repo_dir, sleep_fn)
    if isinstance(listed_files, str):
        return listed_files
    truncated = _truncated_listing_reason(listed_files)
    if truncated is not None:
        return f"'gh api {_FILES_ENDPOINT.format(number=number)}' cannot name every changed file: {truncated}"
    forget_refusals_answered_over_rest()
    return _normalise_changed_paths(name for listed in listed_files for name in listed.names)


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
    if is_graphql_rate_limit_refusal(result):
        return _changed_files_over_rest(run_gh, number, repo_dir, sleep_fn)
    if _is_diff_too_large(result):
        listed_files = _pull_request_files_via_api(run_gh, number, repo_dir, sleep_fn)
        if isinstance(listed_files, str):
            return listed_files
        return _normalise_changed_paths(name for listed in listed_files for name in listed.names)
    return _format_command_failure(f"gh pr diff {number}", result)


def read_head_changed_paths(
    run_gh: merge.GhRunner, pr_number: str, repo_dir: str, sleep_fn: Callable[[float], None] = time.sleep
) -> tuple[str, ...] | str:
    number = _parse_positive_pr_number(pr_number)
    if number is None:
        return _INVALID_NUMBER_FAILURE
    result = retry_transient_infra(
        functools.partial(run_gh, ["pr", "diff", str(number), "--name-only"], repo_dir),
        _gh_failure_detail,
        _LOGGER.warning,
        sleep_fn=sleep_fn,
    )
    if result.returncode == 0:
        return tuple(line.strip() for line in (result.stdout or "").splitlines() if line.strip())
    if _is_diff_too_large(result):
        listed_files = _pull_request_files_via_api(run_gh, number, repo_dir, sleep_fn)
        if isinstance(listed_files, str):
            return listed_files
        return tuple(listed.names[0] for listed in listed_files)
    return _format_command_failure(f"gh pr diff {number} --name-only", result)


def _incomplete_listing_reason(listed_files: list[_ListedFile], number: int) -> str | None:
    truncated = _truncated_listing_reason(listed_files)
    reasons = [truncated] if truncated is not None else []
    names_without_patch = [listed.names[0] for listed in listed_files if listed.patch is None]
    if names_without_patch:
        command = f"gh api {_FILES_ENDPOINT.format(number=number)}"
        reasons.append(
            f"'{command}' returned no patch for {len(names_without_patch)} file(s), first: {names_without_patch[0]}"
        )
    return redact_agent_secrets("; ".join(reasons))[:_FAILURE_DETAIL_LIMIT] or None


def read_pull_request_patch(
    run_gh: merge.GhRunner, pr_number: str, repo_dir: str, sleep_fn: Callable[[float], None] = time.sleep
) -> PullRequestPatch:
    number = _parse_positive_pr_number(pr_number)
    if number is None:
        return PullRequestPatch("", _INVALID_NUMBER_FAILURE)
    result = retry_transient_infra(
        functools.partial(run_gh, ["pr", "diff", str(number)], repo_dir),
        _gh_failure_detail,
        _LOGGER.warning,
        sleep_fn=sleep_fn,
    )
    if result.returncode == 0:
        return PullRequestPatch(result.stdout or "")
    if not _is_diff_too_large(result):
        return PullRequestPatch("", _format_command_failure(f"gh pr diff {number}", result))
    listed_files = _pull_request_files_via_api(run_gh, number, repo_dir, sleep_fn)
    if isinstance(listed_files, str):
        return PullRequestPatch("", listed_files)
    text = "\n".join(part for listed in listed_files for part in (*listed.names, listed.patch or ""))
    return PullRequestPatch(text, _incomplete_listing_reason(listed_files, number))
