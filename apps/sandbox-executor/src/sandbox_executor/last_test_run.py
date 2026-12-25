from __future__ import annotations

import os
import re
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.credential_redactor import CredentialRedactor

MAX_NAMED_FAILURES = 10
NAMES_MAX_CHARS = 600
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_FAILED_LINE = re.compile(r"^(?:\[gw\d+\]\s*)?(?:FAILED|ERROR)\s+(.+?)(?:\s+-\s.*)?$")

NO_TEST_NAME_FOUND = "no test name was found in the failing run's output"
NAME_SEPARATOR = ", "
SHORTENED_MARKER = "..."


@dataclass(frozen=True)
class FailedTests:
    names: tuple[str, ...]
    omitted: int = 0

    def log_text(self) -> str:
        if not self.names:
            return NO_TEST_NAME_FOUND
        more = f" (+{self.omitted} more)" if self.omitted else ""
        return "failed tests: " + NAME_SEPARATOR.join(self.names) + more

    def record(self) -> dict[str, Any]:
        record: dict[str, Any] = {"names": list(self.names), "omitted": self.omitted}
        if not self.names:
            record["no_test_name_found"] = True
        return record


NO_FAILED_TEST_NAMED = FailedTests(())


def failed_test_ids(output: str) -> list[str]:
    ids: dict[str, None] = {}
    for line in _ANSI.sub("", output).splitlines():
        match = _FAILED_LINE.match(line.strip())
        if match and ("::" in match.group(1) or ".py" in match.group(1)):
            ids.setdefault(match.group(1).rstrip(":"), None)
    return list(ids)


def _shortened_test_id(redacted_id: str) -> str:
    if len(redacted_id) <= NAMES_MAX_CHARS:
        return redacted_id
    return redacted_id[: NAMES_MAX_CHARS - len(SHORTENED_MARKER)] + SHORTENED_MARKER


def bounded_failed_tests(ids: Sequence[str]) -> FailedTests:
    shown: list[str] = []
    used = 0
    for test_id in ids[:MAX_NAMED_FAILURES]:
        redacted_id = _shortened_test_id(CredentialRedactor.redact_text(test_id))
        used += len(redacted_id) + len(NAME_SEPARATOR)
        if shown and used > NAMES_MAX_CHARS:
            break
        shown.append(redacted_id)
    return FailedTests(tuple(shown), len(ids) - len(shown))


FAILED_TESTS_KEY = "failed_tests"


# why: the host seam that runs the suite has no flow context, so the halt reads the latest run of this process.
_last_run_lock = threading.Lock()
_failed_tests_by_tree: dict[str, FailedTests | None] = {}


def remember_failed_tests(failed: FailedTests | None, *, tree: str) -> None:
    tree_key = os.path.normpath(tree)
    with _last_run_lock:
        _failed_tests_by_tree.pop(tree_key, None)
        _failed_tests_by_tree[tree_key] = failed


def last_failed_tests() -> FailedTests | None:
    with _last_run_lock:
        return next((failed for failed in reversed(_failed_tests_by_tree.values()) if failed is not None), None)


def ran_tests() -> bool:
    with _last_run_lock:
        return bool(_failed_tests_by_tree)


def forget_test_runs() -> None:
    with _last_run_lock:
        _failed_tests_by_tree.clear()
