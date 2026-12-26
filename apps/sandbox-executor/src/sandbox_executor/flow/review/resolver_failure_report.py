from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.resolver_result import TEST_RUN_ENTRY_SOURCES, TEST_RUNS_KEY
from sandbox_executor.review_target import ReviewTarget

# why: GitHub refuses a comment body above 65,536 characters, so a long list stops early and states what it left out.
_COMMENT_CHARS = 60_000
_REFUSED_HEADING = "Refused (blocked):"
_LEFT_OUT = "- and {} more, left out to keep this comment within the size limit"


def _valid_names(raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple)):
        return []
    return [redact_agent_secrets(item.strip()) for item in raw if isinstance(item, str) and item.strip()]


def _extract_resolver_failure_verdicts(test_run: Mapping[str, Any]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    entries = test_run.get(TEST_RUNS_KEY)
    if not isinstance(entries, (list, tuple)):
        return (), ()
    cleared: dict[str, None] = {}
    refused: dict[str, None] = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        # why: a verdict reached before any re-run arrives on an entry with no source, because it stands for no run.
        if "source" in entry and entry["source"] not in TEST_RUN_ENTRY_SOURCES:
            continue
        for name in _valid_names(entry.get("cleared_failures")):
            cleared.setdefault(name, None)
        for name in _valid_names(entry.get("refused_failures")):
            refused.setdefault(name, None)
    return tuple(sorted(cleared)), tuple(sorted(refused))


def _name_lines(heading: str, names: Sequence[str], chars: int) -> list[str]:
    if not names:
        return []
    lines = ["", heading, *(f"- `{name}`" for name in names)]
    if sum(len(line) + 1 for line in lines) <= chars:
        return lines
    used = len(heading) + 2 + len(_LEFT_OUT.format(len(names))) + 1
    kept = 2
    for line in lines[2:]:
        used += len(line) + 1
        if used > chars:
            break
        kept += 1
    return [*lines[:kept], _LEFT_OUT.format(len(lines) - kept)]


def _render_resolver_failure_comment(
    iteration: int,
    head_sha: str,
    cleared: Sequence[str],
    refused: Sequence[str],
) -> str:
    short_sha = head_sha[:12] if head_sha else "unknown"
    title = f"**Resolver Pre-Push Test Failure Verdict (iteration {iteration}, `{short_sha}`)**"
    room = _COMMENT_CHARS - len(title) - 1
    # why: the refused names keep at least half of the room, and the cleared names take only what those leave.
    kept_for_refused = sum(len(line) + 1 for line in _name_lines(_REFUSED_HEADING, refused, room // 2))
    cleared_lines = _name_lines("Cleared (let through):", cleared, room - kept_for_refused)
    refused_lines = _name_lines(_REFUSED_HEADING, refused, room - sum(len(line) + 1 for line in cleared_lines))
    return "\n".join([title, *cleared_lines, *refused_lines])


def _report_resolver_test_failures(
    context: FlowContext,
    target: ReviewTarget,
    iteration: int,
    test_run: Mapping[str, Any],
    *,
    github: GitHubAdapter | None = None,
) -> bool:
    cleared, refused = _extract_resolver_failure_verdicts(test_run)
    if not cleared and not refused:
        return False
    parts: list[str] = []
    if cleared:
        parts.append(f"cleared: {', '.join(cleared)}")
    if refused:
        parts.append(f"refused: {', '.join(refused)}")
    context.log(f"[Review Loop] Resolver test failure verdict (iteration {iteration}): {'; '.join(parts)}.")
    pr_ref = (target.raw or target.head_branch or "").strip()
    if context.dry_run or not pr_ref:
        return False
    adapter = github or GitHubAdapter(context.target_worktree)
    if not adapter.available:
        return False
    body = _render_resolver_failure_comment(iteration, target.head_sha, cleared, refused)
    result = adapter.gh_result(["pr", "comment", pr_ref, "--body", body])
    if not result.ok:
        context.log(f"[Review Loop] Could not post resolver test failure comment on {pr_ref}: {result.error}")
    return result.ok
