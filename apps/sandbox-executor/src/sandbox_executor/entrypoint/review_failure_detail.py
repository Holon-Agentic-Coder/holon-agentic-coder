import contextlib
import os
import re

from sandbox_executor.entrypoint.failure_records import extract_failing_ids
from sandbox_executor.entrypoint.pytest_summary import summary_excerpt
from sandbox_executor.knowledge import CredentialRedactor
from sandbox_executor.last_test_run import MAX_NAMED_FAILURES as MAX_NAMED_FAILURES
from sandbox_executor.last_test_run import NAME_SEPARATOR, bounded_failed_tests
from sandbox_executor.last_test_run import NAMES_MAX_CHARS as NAMES_MAX_CHARS

MESSAGE_MAX_CHARS = 2000
VERIFICATION_DIR = os.path.join(".holon", "review", "verification")


def failed_test_ids(output: str) -> list[str]:
    return [*extract_failing_ids(output, every_session=True)]


def names_block(ids: list[str]) -> str:
    failed = bounded_failed_tests(ids)
    if not failed.names:
        return ""
    more = f" (+{failed.omitted} more)" if failed.omitted else ""
    return "failed: " + NAME_SEPARATOR.join(failed.names) + more


def write_full_output(workspace: str, step: str, text: str) -> str | None:
    relative = os.path.join(VERIFICATION_DIR, f"{step}.log")
    try:
        os.makedirs(os.path.join(workspace, VERIFICATION_DIR), exist_ok=True)
        with open(os.path.join(workspace, relative), "w", encoding="utf-8") as handle:
            handle.write(text)
    except OSError:
        return None
    return relative


def clear_full_output(workspace: str, step: str) -> None:
    with contextlib.suppress(OSError):
        os.remove(os.path.join(workspace, VERIFICATION_DIR, f"{step}.log"))


def build_test_failure_message(returncode: int, raw_output: str, workspace: str, step: str = "test") -> str:
    text = CredentialRedactor.redact_text(raw_output)
    path = write_full_output(workspace, step, text)
    parts = [f"Resolver pre-push {step} failed (exit code {returncode})"]
    names = names_block(failed_test_ids(text))
    if names:
        parts.append(names)
    parts.append(f"full output: {path}" if path else "full output file could not be written")
    prefix = "; ".join(parts) + ": "
    return prefix + summary_excerpt(text, max(MESSAGE_MAX_CHARS - len(prefix), 0))


def _reports_failures_and_errors(flag_chars: set[str]) -> bool:
    return "A" in flag_chars or {"f", "E"} <= flag_chars or {"a", "E"} <= flag_chars


def with_short_summary(env: dict[str, str]) -> dict[str, str]:
    addopts = env.get("PYTEST_ADDOPTS", "")
    for match in re.finditer(r"(?:^|\s)-r([A-Za-z]*)", addopts):
        if _reports_failures_and_errors(set(match.group(1))):
            return env
    return {**env, "PYTEST_ADDOPTS": f"{addopts} -rfE".strip()}
