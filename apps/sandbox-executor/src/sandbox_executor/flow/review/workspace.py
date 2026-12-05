from __future__ import annotations

from sandbox_executor.agent_defaults import harness_detection_disabled

# why: role containers review the bind-mounted host worktree in place, so no review workspace lifecycle lives here.
# why: reviewer agent turns run only inside a sandbox (docs/safety.md, Invariant 2); host-side Stage 4 fails closed.
HOST_REVIEW_REFUSAL = (
    "Refusing to run reviewer agent turns on the host: Stage 4 reviewers run only inside the sandbox "
    "(use 'holon review-loop' without --local or --json, or run inside the review-loop container)"
)


# why: only explicit sandbox signals (agent_defaults.SANDBOX_GUARD_VARS) count; the USER=holon heuristic is not trusted.
def reviewers_sandboxed() -> bool:
    return harness_detection_disabled()
