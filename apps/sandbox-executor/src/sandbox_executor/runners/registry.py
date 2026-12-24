from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import replace

from sandbox_executor.runners.antigravity import ANTIGRAVITY_WRITABLE_TMPFS
from sandbox_executor.runners.antigravity import SPEC as ANTIGRAVITY
from sandbox_executor.runners.claude import SPEC as CLAUDE
from sandbox_executor.runners.codex import SPEC as CODEX
from sandbox_executor.runners.opencode import SPEC as OPENCODE
from sandbox_executor.runners.pi import CONTAINER_HOME
from sandbox_executor.runners.pi import SPEC as PI
from sandbox_executor.runners.spec import ReviewerPrivateState, RunnerSpec

# why: other in-flight work owns the antigravity runner module, so its dispatch fields are replaced onto it here.
_ANTIGRAVITY_DISPATCHED = replace(
    ANTIGRAVITY,
    long_thinking=True,
    turn_command_names=("agy", "antigravity"),
    # why: only HOME moves antigravity's state, and git, gh and uv read HOME too, so all of it is linked in except the
    # why: directories its read-only session mount leaves writable, the only ones that can hold a transcript.
    reviewer_private_state=ReviewerPrivateState(
        "HOME",
        "~",
        unlinked=frozenset(
            os.path.relpath(mount.partition(":")[0], CONTAINER_HOME) for mount in ANTIGRAVITY_WRITABLE_TMPFS
        ),
    ),
)

RUNNER_SPECS: Mapping[str, RunnerSpec] = {
    spec.agent_id: spec
    for spec in (
        _ANTIGRAVITY_DISPATCHED,
        CLAUDE,
        PI,
        CODEX,
        OPENCODE,
    )
}
