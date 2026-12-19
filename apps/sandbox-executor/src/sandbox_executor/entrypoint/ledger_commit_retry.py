from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from sandbox_executor.git_repository import GitRepository


@dataclass(frozen=True)
class Backoff:
    attempts: int = 3
    delays: tuple[float, ...] = (0.5, 1.0)
    sleep: Callable[[float], None] = time.sleep


LEDGER_COMMIT_BACKOFF = Backoff()


def retry_with_backoff(attempt: Callable[[], bool], backoff: Backoff | None = None) -> bool:
    schedule = backoff or LEDGER_COMMIT_BACKOFF
    for index in range(schedule.attempts):
        if index:
            schedule.sleep(schedule.delays[min(index - 1, len(schedule.delays) - 1)])
        if attempt():
            return True
    return False


def _nothing_staged(repo: GitRepository, paths: Sequence[str]) -> bool:
    return repo.run(["diff", "--cached", "--quiet", "--", *paths], check=False).returncode == 0


def commit_paths_with_backoff(
    repo: GitRepository, paths: Sequence[str], message: str, backoff: Backoff | None = None
) -> bool:
    def commit_once() -> bool:
        if repo.add(list(paths), check=False).returncode != 0:
            return False
        if _nothing_staged(repo, paths):
            return True
        return repo.commit(message, check=False).returncode == 0

    return retry_with_backoff(commit_once, backoff)
