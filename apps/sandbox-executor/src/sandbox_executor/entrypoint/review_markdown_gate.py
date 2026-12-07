import os
import re
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from sandbox_executor.calibration_format import (
    detect_pinned_prettier_version,
    prettier_npx_command,
    resolve_prettier_command,
)
from sandbox_executor.entrypoint.review_verification import MISSING_TOOL_EXIT_CODE, MISSING_TOOL_MARKER
from sandbox_executor.plan_paths import PLANS_DIR, bare_branch, is_plan_segment

# why: the same unpinned spec as the lint-md and lint-docs tasks, so the gate and CI agree on the Prettier release
PRETTIER_COMMAND = ["npx", "prettier"]
HISTORICAL_PLANS_VIOLATION = "historical_plans_violation"
MISSING_FORMATTER_HINT = (
    "Markdown checks need Node with npx and a reachable Prettier (network access, or Prettier baked into the "
    "review-loop image)"
)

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


def _normalise_rel_path(path: str) -> str:
    return "/".join(segment for segment in path.strip().replace("\\", "/").split("/") if segment and segment != ".")


def _is_plans_path(cleaned: str) -> bool:
    return cleaned == PLANS_DIR or cleaned.startswith(f"{PLANS_DIR}/")


def active_intent_plan_prefix(branch: str | None) -> str | None:
    if not branch:
        return None
    bare = bare_branch(branch)
    if not bare or bare == "HEAD":
        return None
    segments = bare.split("/")
    for index, segment in enumerate(segments):
        if segment.startswith("E-"):
            segments = segments[:index]
            break
    if segments and is_plan_segment(segments[-1]):
        segments = segments[:-1]
    owner = "/".join(segments)
    if owner.startswith("I-"):
        return f"{PLANS_DIR}/{owner}/"
    return None


def disallowed_historical_plan_paths(paths: Iterable[str], active_branch: str | None) -> list[str]:
    allowed_prefix = active_intent_plan_prefix(active_branch)
    disallowed: set[str] = set()
    for raw in paths:
        cleaned = _normalise_rel_path(raw)
        if not _is_plans_path(cleaned):
            continue
        if ".." in cleaned.split("/") or allowed_prefix is None or not cleaned.startswith(allowed_prefix):
            disallowed.add(cleaned)
    return sorted(disallowed)


def historical_plan_refusal(paths: Iterable[str], active_branch: str | None) -> str | None:
    disallowed = disallowed_historical_plan_paths(paths, active_branch)
    if not disallowed:
        return None
    allowed_prefix = active_intent_plan_prefix(active_branch)
    if allowed_prefix is None:
        scope_note = "no active intent plans/<intent>/ prefix could be determined"
    else:
        scope_note = f"only paths under '{allowed_prefix}' are allowed"
    return (
        f"{HISTORICAL_PLANS_VIOLATION}: refusing changes to historical plans outside the active intent "
        f"({scope_note}): {', '.join(disallowed)}"
    )


def _has_original_path_entry(status: str) -> bool:
    return "R" in status or "C" in status


def _worktree_status_entries(run: RunCommand, pathspec: list[str]) -> list[tuple[str, str]]:
    result = run(["git", "status", "--porcelain", "-z", "--untracked-files=all", *pathspec])
    if result.returncode != 0:
        detail = "\n".join(part for part in (result.stderr, result.stdout) if part).strip()
        raise RuntimeError(f"git status failed (exit code {result.returncode}): {detail}")
    entries = (result.stdout or "").split("\0")
    parsed: list[tuple[str, str]] = []
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if len(entry) < 4:
            continue
        status, path = entry[:2], entry[3:]
        parsed.append((status, path))
        if _has_original_path_entry(status) and index < len(entries):
            original_path = entries[index]
            index += 1
            if "R" in status and original_path:
                parsed.append(("D ", original_path))
    return parsed


def _markdown_files_from_entries(repo_dir: str, entries: list[tuple[str, str]]) -> list[str]:
    return [
        path
        for status, path in entries
        if "D" not in status and path.endswith(".md") and os.path.isfile(os.path.join(repo_dir, path))
    ]


def changed_markdown_files(repo_dir: str, run: RunCommand, pathspec: list[str]) -> list[str]:
    return _markdown_files_from_entries(repo_dir, _worktree_status_entries(run, pathspec))


def _resolve_active_branch(run: RunCommand, active_branch: str | None) -> tuple[str | None, str | None]:
    if active_branch is not None:
        return active_branch, None
    result = run(["git", "rev-parse", "--abbrev-ref", "HEAD"])
    if result.returncode != 0:
        detail = "\n".join(part for part in (result.stderr, result.stdout) if part).strip()
        return None, f"git rev-parse --abbrev-ref HEAD failed (exit code {result.returncode}): {detail}"
    return (result.stdout or "").strip(), None


def _historical_plans_gate_error(run: RunCommand, changed_paths: list[str], active_branch: str | None) -> str | None:
    if not any(_is_plans_path(_normalise_rel_path(path)) for path in changed_paths):
        return None
    resolved_branch, branch_error = _resolve_active_branch(run, active_branch)
    if branch_error:
        return f"{HISTORICAL_PLANS_VIOLATION}: {branch_error}"
    return historical_plan_refusal(changed_paths, resolved_branch)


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


def _prettier_command(repo_dir: str) -> list[str]:
    pinned = detect_pinned_prettier_version(repo_dir)
    if pinned is None:
        return PRETTIER_COMMAND
    return list(resolve_prettier_command(repo_dir) or prettier_npx_command(pinned))


def _format_markdown_files(repo_dir: str, run: RunCommand, files: list[str]) -> MarkdownGateOutcome:
    checked = tuple(files)
    prettier_cmd = _prettier_command(repo_dir)
    check = run([*prettier_cmd, "--check", "--", *files])
    if check.returncode == 0:
        return MarkdownGateOutcome(checked=checked)
    if check.returncode == MISSING_TOOL_EXIT_CODE:
        return MarkdownGateOutcome(checked=checked, error=_failure("check", check, files))
    failing = _failed_files("\n".join(filter(None, (check.stderr, check.stdout))), files)
    write = run([*prettier_cmd, "--write", "--", *failing])
    if write.returncode != 0:
        return MarkdownGateOutcome(checked=checked, error=_failure("write", write, failing))
    recheck = run([*prettier_cmd, "--check", "--", *files])
    if recheck.returncode != 0:
        return MarkdownGateOutcome(checked=checked, error=_failure("check", recheck, files))
    return MarkdownGateOutcome(checked=checked, formatted=tuple(failing))


def run_markdown_gate(
    repo_dir: str, run: RunCommand, pathspec: list[str], active_branch: str | None = None
) -> MarkdownGateOutcome:
    try:
        entries = _worktree_status_entries(run, pathspec)
    except RuntimeError as exc:
        return MarkdownGateOutcome(error=str(exc))
    files = _markdown_files_from_entries(repo_dir, entries)
    plan_error = _historical_plans_gate_error(run, [path for _, path in entries], active_branch)
    if plan_error:
        return MarkdownGateOutcome(checked=tuple(files), error=plan_error)
    if not files:
        return MarkdownGateOutcome()
    return _format_markdown_files(repo_dir, run, files)
