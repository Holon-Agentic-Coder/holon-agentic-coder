from __future__ import annotations

import os
import re
from dataclasses import replace
from typing import Any

from sandbox_executor.entrypoint.failure_records import (
    UNREADABLE_RECORDS,
    RunRecords,
    TestFailureRecord,
    extract_failing_ids,
    reported_and_summary_lines,
)

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_SUMMARY_FOOTER = re.compile(
    r"^=*\s*(?P<body>\d+\s+(?:failed|passed|errors?|skipped|deselected|xfailed|xpassed|warnings?)\b"
    r"[^=\n]*?\bin\s+\d+(?:\.\d+)?s(?:\s*\([^)]*\))?)\s*=*$"
)
_FAILED_COUNT = re.compile(r"\b(\d+)\s+failed\b")
_ERROR_COUNT = re.compile(r"\b(\d+)\s+errors?\b")
_FATAL_MARKER = re.compile(
    r"(?:^INTERNALERROR>|\bno tests ran\b|!+\s*(?:Interrupted|Exit)\b"
    r"|_pytest\.outcomes\.Exit|^={3,}\s+ERRORS\s+={3,}$)",
    re.MULTILINE,
)
_COLLECTION_ERROR = re.compile(r"^ERROR\s+collecting\b", re.MULTILINE)
_SETUP_OR_TEARDOWN_ERROR = re.compile(r"^_+\s+ERROR\s+at\s+(?:setup|teardown)\s+of\b", re.MULTILINE)
_ERRORS_BANNER = re.compile(r"^={3,}\s+ERRORS\s+={3,}$", re.MULTILINE)
_REPR_ADDRESS = re.compile(r"(<(?:[^<>\n]|<locals>|<lambda>)* at )0x[0-9a-fA-F]+(?=>)")
_PYTEST_TEMP_NUMBER = re.compile(r"(/pytest-of-[^/\s'\"]+/pytest-)\d+(?:/popen-gw\d+)?(?=/)")


def replace_checkout_root(text: str, root: str) -> str:
    if not text or not root:
        return text
    candidates = (os.path.normpath(root), os.path.realpath(root))
    prefixes = sorted({path for path in candidates if os.path.isabs(path) and path != "/"}, key=len, reverse=True)
    for prefix in prefixes:
        text = text.replace(prefix, "<checkout>")
    return text


def _summary_footer_counts(clean: str) -> tuple[int, int] | None:
    footer = None
    for line in clean.splitlines():
        if match := _SUMMARY_FOOTER.match(line.strip()):
            footer = match.group("body")
    if footer is None:
        return None
    lowered = footer.lower()
    if "interrupted" in lowered or "exit" in lowered:
        return None
    failed_match = _FAILED_COUNT.search(footer)
    error_match = _ERROR_COUNT.search(footer)
    return (int(failed_match.group(1)) if failed_match else 0, int(error_match.group(1)) if error_match else 0)


def initial_session_clearable(
    exit_code: int, output: str, failing_ids: tuple[str, ...], records: RunRecords = UNREADABLE_RECORDS
) -> bool:
    if exit_code != 1 or not failing_ids:
        return False
    clean = _ANSI.sub("", output)
    if not clean.strip():
        return False
    counts = _summary_footer_counts(clean)
    if counts is None:
        return False
    failed_count, error_count = counts
    unique_ids = tuple(dict.fromkeys(failing_ids))
    if error_count != 0 or failed_count != len(unique_ids):
        return False
    if records.readable:
        return (
            not has_runner_setup_or_collection_error(records, "")
            and (records.failures, records.errors) == counts
            and set(records.failing_ids) == set(unique_ids)
        )
    # why: without a runner record a printed banner can be a test's own, so several banners explain nothing.
    return (
        not _FATAL_MARKER.search(clean)
        and len(reported_and_summary_lines(clean)[1]) <= 1
        and set(extract_failing_ids(clean)) == set(unique_ids)
    )


def has_runner_setup_or_collection_error(records: RunRecords | None, output: str) -> bool:
    if records is not None:
        if not records.readable or records.ended_early or records.errors > 0:
            return True
        return any(rec.outcome == "error" or rec.phase in ("setup", "teardown", "collect") for rec in records.records)
    clean = _ANSI.sub("", output)
    if not clean.strip():
        return False
    return bool(
        _COLLECTION_ERROR.search(clean) or _SETUP_OR_TEARDOWN_ERROR.search(clean) or _ERRORS_BANNER.search(clean)
    )


def _indexed_failed_call_records(
    records: RunRecords | None, expected_ids: set[str]
) -> dict[str, TestFailureRecord] | None:
    if records is None or not records.readable or records.ended_early or records.errors != 0 or records.skipped != 0:
        return None
    if not records.tests == records.failures == len(records.records) == len(expected_ids):
        return None
    if any(record.outcome != "failed" or record.phase != "call" for record in records.records):
        return None
    indexed = {record.node_id: record for record in records.records}
    return indexed if set(indexed) == expected_ids else None


def _without_run_identity(text: str, root: str) -> str:
    # why: each run allocates its own object addresses and numbers its own pytest temp folder.
    numbered = _PYTEST_TEMP_NUMBER.sub(r"\1N", replace_checkout_root(text, root))
    return _REPR_ADDRESS.sub(r"\g<1>0x?", numbered)


def _normalised_record(record: TestFailureRecord, root: str) -> TestFailureRecord:
    return replace(
        record,
        message=_without_run_identity(record.message, root),
        text=_without_run_identity(record.text, root),
        system_out=_without_run_identity(record.system_out, root),
        system_err=_without_run_identity(record.system_err, root),
    )


def failures_only(records: RunRecords) -> RunRecords:
    failing = tuple(record for record in records.records if record.outcome in ("failed", "error"))
    return replace(records, tests=len(failing), skipped=0, records=failing)


def failure_records_match(failing_ids: tuple[str, ...], left: Any, right: Any) -> bool:
    if not failing_ids or left is None or right is None:
        return False
    if any(not run.ran or run.passed or run.exit_code != 1 for run in (left, right)):
        return False
    expected_ids = set(failing_ids)
    left_map = _indexed_failed_call_records(left.records, expected_ids)
    right_map = _indexed_failed_call_records(right.records, expected_ids)
    if left_map is None or right_map is None:
        return False
    return all(
        _normalised_record(left_map[node_id], left.cwd) == _normalised_record(right_map[node_id], right.cwd)
        for node_id in expected_ids
    )
