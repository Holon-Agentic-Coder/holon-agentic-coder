from __future__ import annotations

import os
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from sandbox_executor.agent_runner import AgentRunner

# why: Linux refuses a single argv entry whose encoded bytes plus the terminator exceed MAX_ARG_STRLEN (128 KiB)
ARGV_ENTRY_LIMIT_BYTES = 131_072


@dataclass(frozen=True)
class PromptDelivery:
    cmd: list[str]
    run_turn_kwargs: dict[str, Any] = field(default_factory=dict)


def _argv_delivery(runner: AgentRunner, model: str, prompt: str) -> PromptDelivery | None:
    if callable(getattr(runner, "build_command", None)):
        return PromptDelivery(runner.build_command(prompt, model))
    if callable(getattr(runner, "compose_cmd", None)):
        return PromptDelivery(runner.compose_cmd(model, prompt))
    return None


@contextmanager
def delivered_prompt(runner: AgentRunner, model: str, prompt: str) -> Generator[PromptDelivery | None]:
    fits_argv = len(os.fsencode(prompt)) < ARGV_ENTRY_LIMIT_BYTES
    if fits_argv or not callable(getattr(runner, "build_cmd", None)):
        yield _argv_delivery(runner, model, prompt)
        return
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", prefix="resolver_prompt-", suffix=".md", delete_on_close=False
    ) as prompt_file:
        prompt_file.write(prompt)
        prompt_file.close()
        cmd = runner.build_cmd(model, prompt_file.name, None, prompt)
        reads_stdin = getattr(runner, "uses_stdin", False)
        yield PromptDelivery(cmd, {"stdin_file": prompt_file.name} if reads_stdin else {})
