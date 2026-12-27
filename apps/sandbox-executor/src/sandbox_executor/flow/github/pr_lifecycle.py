from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sandbox_executor.flow.github.adapter import PR_TIMEOUT_SECONDS, GitHubAdapter, parse_gh_json
from sandbox_executor.redaction import redact_agent_secrets

PR_LIFECYCLE_FIELDS = "number,state,isDraft,headRefOid,comments"


def _inspection_failure(target: str, log: Callable[[str], None], action: str, err: str) -> dict[str, Any]:
    log(f"WARNING: Failed to inspect PR {target} for {action}: {err}")
    return {"target": target, "ok": False, "skipped": False, "error": err}


def open_pr_lifecycle(
    adapter: GitHubAdapter, target: str, log: Callable[[str], None], action: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if not adapter.available:
        return None, {"target": target, "ok": False, "skipped": True, "reason": "gh_unavailable"}
    view = adapter.gh(["pr", "view", target, "--json", PR_LIFECYCLE_FIELDS], timeout=PR_TIMEOUT_SECONDS)
    if view.returncode != 0:
        err = redact_agent_secrets(view.stderr.strip() or view.stdout.strip() or "gh pr view failed")
        return None, _inspection_failure(target, log, action, err)
    data = parse_gh_json(view.stdout)
    if not isinstance(data, dict):
        return None, _inspection_failure(target, log, action, "invalid gh pr view JSON")
    if str(data.get("state") or "").upper() != "OPEN":
        return None, {"target": target, "ok": True, "skipped": True, "reason": "not_open"}
    return data, None
