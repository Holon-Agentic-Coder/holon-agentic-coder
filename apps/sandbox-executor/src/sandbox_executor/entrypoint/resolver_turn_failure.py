from __future__ import annotations

import signal
from collections.abc import Callable
from typing import Any

RESOLVER_NETWORK_RETRIES: int = 1

_NETWORK_FAILURE_MARKERS = ("enotfound", "eai_again", "can't reach the api server")
_BENIGN_WARNING_MARKERS = ("doesn't recognize the model", "context window")


def signal_for_exit_code(code: int) -> signal.Signals | None:
    signum = -code if code < 0 else (code - 128 if code > 128 else None)
    if signum is None:
        return None
    for member in signal.Signals:
        if member.value == signum:
            return member
    return None


def exit_description(code: int) -> str:
    member = signal_for_exit_code(code)
    if member is not None:
        return f"exited with code {code} ({member.name})"
    return f"exited with code {code}"


def without_benign_warnings(text: str) -> str:
    survivors = [
        line for line in text.split("\n") if not all(marker in line.lower() for marker in _BENIGN_WARNING_MARKERS)
    ]
    return "\n".join(survivors)


def is_network_failure(output: str) -> bool:
    lowered = output.lower()
    return any(marker in lowered for marker in _NETWORK_FAILURE_MARKERS)


def _output_of(result: Any) -> str:
    return f"{getattr(result, 'stdout', '') or ''}\n{getattr(result, 'stderr', '') or ''}"


def run_turn_retrying_network_failures(
    run: Callable[[], Any],
    retries: int = RESOLVER_NETWORK_RETRIES,
) -> Any:
    result = run()
    repeats = 0
    while (
        getattr(result, "returncode", getattr(result, "exit_code", 0)) != 0
        and is_network_failure(_output_of(result))
        and repeats < retries
    ):
        repeats += 1
        result = run()
    return result
