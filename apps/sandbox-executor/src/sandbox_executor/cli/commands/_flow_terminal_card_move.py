from __future__ import annotations

import subprocess
from typing import Any

from sandbox_executor.cli.commands._flow_terminal_acceptance import _resolve_issue_number
from sandbox_executor.cli.commands.watch_slots_card_mover import GhProjectCardMover
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.orchestration.card_moves import CardMoveError
from sandbox_executor.redaction import redact_agent_secrets

_IN_REVIEW_COLUMN = "In review"


def move_card_to_in_review(adapter: GitHubAdapter, context: FlowContext) -> dict[str, Any]:
    issue_number = _resolve_issue_number(context)
    if issue_number is None:
        return {"moved": False, "reason": "no_linked_issue"}
    if not adapter.available:
        return {"moved": False, "issue_number": issue_number, "reason": "github_unavailable"}
    mover = GhProjectCardMover(lambda argv: adapter.gh(list(argv), context.target_worktree))
    try:
        mover.move(str(issue_number), _IN_REVIEW_COLUMN)
    except (CardMoveError, OSError, subprocess.SubprocessError) as exc:
        return {
            "moved": False,
            "issue_number": issue_number,
            "column": _IN_REVIEW_COLUMN,
            "error": redact_agent_secrets(str(exc)),
        }
    return {"moved": True, "issue_number": issue_number, "column": _IN_REVIEW_COLUMN}
