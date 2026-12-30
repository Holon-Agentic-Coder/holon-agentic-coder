from __future__ import annotations

import contextlib
import os
import shutil
from collections.abc import Sequence

from sandbox_executor.git_container_common_dir import launch_dir_in_mounts, remove_launch_dir


def remove_launch_files(*paths: str | None) -> None:
    for path in filter(None, paths):
        with contextlib.suppress(FileNotFoundError):
            os.remove(path)


def remove_local_agent_dir(agent_dir: str | None) -> None:
    if agent_dir:
        shutil.rmtree(agent_dir, ignore_errors=True)


def remove_container_git_dir(workspace_mounts: Sequence[str]) -> None:
    launch_dir = launch_dir_in_mounts(workspace_mounts)
    if launch_dir is not None:
        remove_launch_dir(launch_dir)
