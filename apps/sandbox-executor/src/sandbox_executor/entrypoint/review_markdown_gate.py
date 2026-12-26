import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass

from sandbox_executor.calibration_format import (
    detect_pinned_prettier_version,
    prettier_npx_command,
    resolve_installed_prettier,
    resolve_prettier_command,
)
from sandbox_executor.entrypoint.review_verification import MISSING_TOOL_EXIT_CODE, MISSING_TOOL_MARKER
from sandbox_executor.plan_paths import disallowed_historical_plan_paths, historical_plan_refusal
from sandbox_executor.prettier_config_guard import group_files_by_isolation_flags

MISSING_FORMATTER_HINT = (
    "Markdown checks need an installed Prettier (the repository's pinned release, or Prettier baked into the "
    "review-loop image)"
)
MISSING_PRETTIER_ERROR = f"required tool 'prettier' {MISSING_TOOL_MARKER}; {MISSING_FORMATTER_HINT}"

RunCommand = Callable[[list[str]], subprocess.CompletedProcess[str]]

_WARN_LINE = re.compile(r"^\[warn\]\s+(?P<path>.+?)\s*$", re.MULTILINE)


@dataclass(frozen=True)
class MarkdownGateOutcome:
    checked: tuple[str, ...] = ()
    formatted: tuple[str, ...] = ()
    error: str | None = None

    @property
    def skipped(self) -> bool:
        return not self.checked


def _has_original_path_entry(status: str) -> bool:
    return "R" in status or "C" in status


def changed_markdown_files(repo_dir: str, run: RunCommand, pathspec: list[str]) -> list[str]:
    result = run(["git", "status", "--porcelain", "-z", "--untracked-files=all", *pathspec])
    if result.returncode != 0:
        detail = "\n".join(part for part in (result.stderr, result.stdout) if part).strip()
        raise RuntimeError(f"git status failed (exit code {result.returncode}): {detail}")
    entries = (result.stdout or "").split("\0")
    files: list[str] = []
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if len(entry) < 4:
            continue
        status, path = entry[:2], entry[3:]
        if _has_original_path_entry(status):
            index += 1
        if "D" not in status and path.endswith(".md") and os.path.isfile(os.path.join(repo_dir, path)):
            files.append(path)
    return files


def _failed_files(output: str, candidates: list[str]) -> list[str]:
    named = [m.group("path") for m in _WARN_LINE.finditer(output)]
    failed = [path for path in candidates if path in named]
    return failed or candidates


def _failure(step: str, result: subprocess.CompletedProcess[str], files: list[str]) -> str:
    output = "\n".join(part for part in (result.stderr, result.stdout) if part).strip()
    if result.returncode == MISSING_TOOL_EXIT_CODE and MISSING_TOOL_MARKER in output:
        return f"{output}; {MISSING_FORMATTER_HINT}"
    named = ", ".join(_failed_files(output, files))
    return f"Prettier {step} failed (exit code {result.returncode}) for: {named}"


def _prettier_command(repo_dir: str) -> list[str] | None:
    pinned = detect_pinned_prettier_version(repo_dir)
    if pinned is not None:
        return list(resolve_prettier_command(repo_dir) or prettier_npx_command(pinned))
    installed = resolve_installed_prettier(repo_dir)
    return None if installed is None else [str(installed)]


def _current_branch(run: RunCommand) -> str:
    result = run(["git", "rev-parse", "--abbrev-ref", "HEAD"])
    if result.returncode != 0:
        return ""
    branch = (result.stdout or "").strip()
    return "" if not branch or branch == "HEAD" else branch


def _historical_plans_refusal(files: list[str], run: RunCommand, branch: str | None) -> str | None:
    if not disallowed_historical_plan_paths(files, ""):
        return None
    active_branch = branch if branch is not None else _current_branch(run)
    return historical_plan_refusal(files, active_branch)


def _format_markdown_group(run: RunCommand, command: list[str], files: list[str]) -> MarkdownGateOutcome:
    checked = tuple(files)
    check = run([*command, "--check", "--", *files])
    if check.returncode == 0:
        return MarkdownGateOutcome(checked=checked)
    if check.returncode == MISSING_TOOL_EXIT_CODE:
        return MarkdownGateOutcome(checked=checked, error=_failure("check", check, files))
    failing = _failed_files("\n".join(filter(None, (check.stderr, check.stdout))), files)
    write = run([*command, "--write", "--", *failing])
    if write.returncode != 0:
        return MarkdownGateOutcome(checked=checked, error=_failure("write", write, failing))
    recheck = run([*command, "--check", "--", *files])
    if recheck.returncode != 0:
        return MarkdownGateOutcome(checked=checked, error=_failure("check", recheck, files))
    return MarkdownGateOutcome(checked=checked, formatted=tuple(failing))


def _format_markdown_files(repo_dir: str, run: RunCommand, files: list[str]) -> MarkdownGateOutcome:
    checked = tuple(files)
    prettier_cmd = _prettier_command(repo_dir)
    if prettier_cmd is None:
        return MarkdownGateOutcome(checked=checked, error=MISSING_PRETTIER_ERROR)
    formatted: list[str] = []
    for flags, group_files in group_files_by_isolation_flags(repo_dir, files).items():
        group = _format_markdown_group(run, [*prettier_cmd, *flags], group_files)
        formatted.extend(group.formatted)
        if group.error is not None:
            return MarkdownGateOutcome(checked=checked, formatted=tuple(formatted), error=group.error)
    return MarkdownGateOutcome(checked=checked, formatted=tuple(formatted))


def run_markdown_gate(
    repo_dir: str, run: RunCommand, pathspec: list[str], *, branch: str | None = None
) -> MarkdownGateOutcome:
    listing_error: str | None = None
    try:
        files = changed_markdown_files(repo_dir, run, pathspec)
    except RuntimeError as exc:
        files, listing_error = [], str(exc)
    if not files:
        return MarkdownGateOutcome(error=listing_error)
    refusal = _historical_plans_refusal(files, run, branch)
    if refusal is not None:
        return MarkdownGateOutcome(checked=tuple(files), error=refusal)
    return _format_markdown_files(repo_dir, run, files)
