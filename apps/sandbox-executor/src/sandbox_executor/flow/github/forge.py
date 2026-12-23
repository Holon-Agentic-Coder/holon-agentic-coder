from __future__ import annotations

import subprocess
from collections.abc import Mapping
from typing import Protocol, runtime_checkable

from sandbox_executor.flow.github.adapter_runner import GhResult


@runtime_checkable
class GitForge(Protocol):
    @property
    def proxy_env(self) -> Mapping[str, str] | None: ...

    @property
    def available(self) -> bool: ...

    def pr_view_number(self, branch: str) -> GhResult: ...

    def open_or_update(
        self, branch: str, base: str, title: str, body: str, *, draft: bool = False
    ) -> tuple[str, int | None, GhResult]: ...

    def gh_result(self, args: list[str], timeout: float = ...) -> GhResult: ...

    def rerun_failed(self, run_id: str, timeout: float = ...) -> bool: ...

    def rerun_run(self, run_id: str, timeout: float = ...) -> bool: ...

    def gh(
        self, args: list[str], cwd: str | None = None, *, timeout: float = ...
    ) -> subprocess.CompletedProcess[str]: ...

    def pr_head_sha(self, target: str, timeout: float = ...) -> str | None: ...
