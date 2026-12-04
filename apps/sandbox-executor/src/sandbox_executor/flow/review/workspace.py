from __future__ import annotations

from collections.abc import Mapping

from sandbox_executor.agent_defaults import harness_detection_disabled

# why: role containers review the bind-mounted host worktree in place, so no review workspace lifecycle lives here.
# why: reviewer agent turns run only inside a sandbox (docs/safety.md, Invariant 2); host-side Stage 4 fails closed.
HOST_REVIEW_REFUSAL = (
    "Refusing to run reviewer agent turns on the host: Stage 4 reviewers run only inside the sandbox "
    "(use 'holon review-loop' without --local or --json, or run inside the review-loop container)"
)


def reviewers_sandboxed(
    environ: Mapping[str, str] | None = None,
) -> bool:
    # why: the review loop names this guard in Stage 4 terms while reusing agent_defaults.SANDBOX_GUARD_VARS.
    # why: only explicit sandbox signals count; the USER=holon heuristic is deliberately not trusted.
    return harness_detection_disabled(environ)
