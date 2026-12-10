from __future__ import annotations

# why: role containers review the bind-mounted host worktree in place, so no review workspace lifecycle lives here.
# why: reviewer agent turns run only inside a sandbox (docs/safety.md, Invariant 2); host-side Stage 4 fails closed.
HOST_REVIEW_REFUSAL = (
    "Refusing to run reviewer agent turns on the host: Stage 4 reviewers run only inside the sandbox "
    "(use 'holon review-loop' without --local or --json, or run inside the review-loop container)"
)
