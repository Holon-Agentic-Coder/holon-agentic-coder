from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from sandbox_executor.cli.commands._flow_context import _closing_issue
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.orchestration import issue_coverage


def refuse_uncovered_issue(args: argparse.Namespace, context: Any | None) -> None:
    coverage = getattr(args, "coverage", None)
    if coverage is None:
        return
    if getattr(args, "issue", None) is None:
        raise CliRefusal("Error: --coverage needs --issue.")
    # why: a resume replays stages already admitted, so re-running the gate would refuse an admitted flow
    if context is not None:
        return
    qualified = _closing_issue(args, args.target_worktree)
    # why: _closing_issue returns None only when args.issue is None, which was already refused above
    if qualified is None:  # pragma: no cover - defensive
        raise CliRefusal("Error: --coverage names no issue to check coverage against.")
    try:
        record = issue_coverage.load_coverage_record(Path(coverage))
        markdown = issue_coverage.fetch_issue_markdown(qualified)
    except issue_coverage.CoverageRecordError as exc:
        raise CliRefusal(f"Error: --coverage {exc}") from None
    if errors := issue_coverage.issue_coverage_errors(markdown, record):
        listing = "\n".join(f"  {error}" for error in errors)
        raise CliRefusal(f"Error: --coverage {qualified} coverage gaps:\n{listing}")
