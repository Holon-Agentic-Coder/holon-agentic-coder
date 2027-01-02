from __future__ import annotations

import sys

from sandbox_executor.cli.commands._flow_terminal_acceptance import (
    clear_stale_acceptance,
    reported_stale_tick_error,
    resolve_issue_number,
)
from sandbox_executor.cli.commands._flow_terminal_closing import withdraw_ready_comments
from sandbox_executor.cli.commands._flow_terminal_gate import TerminalVerdict, _view_pull_request
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.adapter import GitHubAdapter

_MERGED_PR_CAUSE = "the pull request is merged"


def withdraw_earlier_ready_comments(
    adapter: GitHubAdapter, verdict: TerminalVerdict, current_head: str | None, verdict_line: str
) -> str | None:
    failure = withdraw_ready_comments(adapter, verdict.comments, current_head, verdict_line)
    if failure is not None:
        print(f"WARNING: {failure} on PR {verdict.pr_number}", file=sys.stderr)
    return failure


def withdraw_for_not_ready_gate(
    adapter: GitHubAdapter, context: FlowContext, verdict: TerminalVerdict
) -> dict[str, str]:
    if context.dry_run or not adapter.available or verdict.cause == _MERGED_PR_CAUSE:
        return {}
    errors: dict[str, str] = {}
    if failure := withdraw_earlier_ready_comments(adapter, verdict, None, f"not ready: {verdict.cause}"):
        errors["ready_withdrawal_error"] = failure
    if verdict.pr_number:
        errors.update(reported_stale_tick_error(clear_stale_acceptance(adapter, context, verdict.pr_number)))
    elif verdict.reason == "no_pull_request" and resolve_issue_number(context) is not None:
        errors.update(reported_stale_tick_error("the pull request could not be read"))
    return errors


def withdraw_for_halt(
    adapter: GitHubAdapter, context: FlowContext, pr_number: str, cause: str, *, parked: bool
) -> dict[str, str]:
    # why: a limit-parked flow judges its head again after the quota reset, so its comment and section wait
    if parked or context.dry_run or not adapter.available:
        return {}
    view = _view_pull_request(adapter, pr_number)
    if view is None:
        return reported_stale_tick_error("the pull request could not be read")
    if str(view.get("state") or "").upper() == "MERGED":
        return {}
    errors: dict[str, str] = {}
    comments = tuple(view.get("comments") or ())
    if failure := withdraw_ready_comments(adapter, comments, None, f"halted: {cause}"):
        print(f"WARNING: {failure} on PR {pr_number}", file=sys.stderr)
        errors["ready_withdrawal_error"] = failure
    errors.update(reported_stale_tick_error(clear_stale_acceptance(adapter, context, pr_number)))
    return errors
