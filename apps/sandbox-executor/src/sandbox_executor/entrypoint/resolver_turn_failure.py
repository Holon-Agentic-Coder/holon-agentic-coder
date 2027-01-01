from __future__ import annotations

import dataclasses
import signal
import sys
from collections.abc import Callable
from typing import Any

from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.resolver_result import bounded_output_tail


@dataclasses.dataclass(frozen=True)
class TurnCutCause:
    kind: str
    summary: str
    elapsed_seconds: float
    output_tail: str
    exit_code: int | None = None
    signal_name: str | None = None
    oom_killed: bool = False
    memory_limit_mib: int | None = None
    budget_seconds: float | None = None
    breach_elapsed_seconds: float | None = None


RESOLVER_NETWORK_RETRIES: int = 1

_NETWORK_FAILURE_MARKERS = ("enotfound", "eai_again", "can't reach the api server")
_BENIGN_WARNING_MARKERS = ("doesn't recognize the model", "context window")


def signal_of_exit_code(code: int) -> signal.Signals | None:
    number = -code if code < 0 else (code - 128 if code > 128 else None)
    if number is None:
        return None
    for member in signal.Signals:
        if member.value == number:
            return member
    return None


def exit_description(code: int) -> str:
    sig = signal_of_exit_code(code)
    if sig is not None:
        return f"exited with code {code} ({sig.name})"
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


def record_cut_try(
    records: list[dict[str, Any]],
    attempt_number: int,
    cause: TurnCutCause,
    patch_path: str | None = None,
) -> None:
    summary = redact_agent_secrets(cause.summary)
    tail = bounded_output_tail(cause.output_tail)
    records.append(
        {
            "attempt": attempt_number,
            "kind": cause.kind,
            "summary": summary,
            "elapsed_seconds": round(cause.elapsed_seconds, 1),
            "output_tail": tail,
            "patch_path": patch_path,
        }
    )
    parts = [f"Resolver cut try {attempt_number}: {summary} after {cause.elapsed_seconds:.0f}s"]
    if patch_path:
        parts.append(f"copy={patch_path}")
    if tail:
        parts.append(f"output_tail={tail}")
    print("; ".join(parts), file=sys.stderr)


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
