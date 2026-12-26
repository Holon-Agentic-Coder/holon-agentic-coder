from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass

from sandbox_executor.git import GitCommandError, run_git
from sandbox_executor.redaction import redact_agent_secrets

__all__ = [
    "DEFAULT_LOOSE_OBJECT_THRESHOLD",
    "PACK_TIMEOUT_SECONDS",
    "PackOutcome",
    "count_loose_objects",
    "pack_loose_objects_if_needed",
]

logger = logging.getLogger(__name__)

DEFAULT_LOOSE_OBJECT_THRESHOLD = 1000
PACK_TIMEOUT_SECONDS = 120
_LOOSE_OBJECTS_RE = re.compile(r"^(\d+)\s+objects\b")


@dataclass(frozen=True)
class PackOutcome:
    packed: bool
    loose_before: int
    elapsed_seconds: float


def count_loose_objects(repo_dir: str) -> int:
    result = run_git(["count-objects"], cwd=repo_dir, check=True)
    output = result.stdout.strip()
    match = _LOOSE_OBJECTS_RE.match(output)
    if match is None:
        raise ValueError(f"Unexpected git count-objects output: {output!r}")
    return int(match.group(1))


def pack_loose_objects_if_needed(
    repo_dir: str,
    *,
    threshold: int = DEFAULT_LOOSE_OBJECT_THRESHOLD,
    timeout: int = PACK_TIMEOUT_SECONDS,
) -> bool:
    try:
        # why: non-git scratch directories in unit tests have no shared repository to pack.
        if run_git(["rev-parse", "--git-dir"], cwd=repo_dir, check=False).returncode != 0:
            return False
        loose_before = count_loose_objects(repo_dir)
    except (GitCommandError, TimeoutError, OSError, RuntimeError, ValueError) as error:
        logger.warning(
            "Could not count loose objects before review (%s: %s); continuing without packing.",
            type(error).__name__,
            redact_agent_secrets(str(error)),
        )
        return False

    if loose_before <= threshold:
        return False

    started = time.monotonic()
    try:
        # why: plain `repack -d` packs only loose reachable objects and drops only their redundant loose copies,
        # why: deleting no object (unreachable ones included) and never rewriting existing packs.
        run_git(["repack", "-d", "-q"], cwd=repo_dir, check=True, timeout=timeout)
    except (GitCommandError, TimeoutError, OSError, RuntimeError) as error:
        logger.warning(
            "Could not pack %d loose objects before review (%s: %s); continuing without packing.",
            loose_before,
            type(error).__name__,
            redact_agent_secrets(str(error)),
        )
        return False

    outcome = PackOutcome(packed=True, loose_before=loose_before, elapsed_seconds=round(time.monotonic() - started, 3))
    logger.info(
        "Packed %d loose objects in shared repository before review in %.3fs.",
        outcome.loose_before,
        outcome.elapsed_seconds,
    )
    return outcome.packed
