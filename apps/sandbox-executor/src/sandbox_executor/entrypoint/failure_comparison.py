from __future__ import annotations

import os
import re
from typing import Any

from sandbox_executor.entrypoint.failure_records import (
    RunRecords,
    TestFailureRecord,
    expected_record_key,
    extract_failing_ids,
)

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_SUMMARY_FOOTER = re.compile(r"^=*\s*(?P<body>[^=\n]+?\bin\s+\d+(?:\.\d+)?s(?:\s*\([^)]*\))?)\s*=*$")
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


def initial_session_clearable(exit_code: int, output: str, failing_ids: tuple[str, ...]) -> bool:
    if exit_code != 1 or not failing_ids:
        return False
    clean = _ANSI.sub("", output)
    if not clean.strip() or _FATAL_MARKER.search(clean):
        return False
    counts = _summary_footer_counts(clean)
    if counts is None:
        return False
    failed_count, error_count = counts
    unique_ids = tuple(dict.fromkeys(failing_ids))
    return error_count == 0 and failed_count == len(unique_ids) and set(extract_failing_ids(clean)) == set(unique_ids)


def has_runner_setup_or_collection_error(records: RunRecords | None, output: str) -> bool:
    if records is not None:
        if records.errors > 0:
            return True
        return any(rec.outcome == "error" or rec.phase in ("setup", "teardown", "collect") for rec in records.records)
    clean = _ANSI.sub("", output)
    if not clean.strip():
        return False
    return bool(
        _COLLECTION_ERROR.search(clean) or _SETUP_OR_TEARDOWN_ERROR.search(clean) or _ERRORS_BANNER.search(clean)
    )


def _indexed_failed_call_records(
    records: RunRecords | None, expected_keys: set[tuple[str, str]]
) -> dict[tuple[str, str], TestFailureRecord] | None:
    if records is None or records.errors != 0 or records.skipped != 0:
        return None
    if records.tests != len(expected_keys) or records.failures != len(expected_keys):
        return None
    if len(records.records) != len(expected_keys):
        return None
    indexed: dict[tuple[str, str], TestFailureRecord] = {}
    for record in records.records:
        if record.outcome != "failed" or record.phase != "call":
            return None
        key = (record.classname, record.name)
        if key in indexed or key not in expected_keys:
            return None
        indexed[key] = record
    return indexed if len(indexed) == len(expected_keys) else None


def _normalised_record_fields(record: TestFailureRecord, root: str) -> tuple[str, str, str, str, str, str]:
    return (
        record.outcome,
        record.phase,
        replace_checkout_root(record.message, root),
        replace_checkout_root(record.text, root),
        replace_checkout_root(record.system_out, root),
        replace_checkout_root(record.system_err, root),
    )


def records_match_base(failing_ids: tuple[str, ...], same_env: Any, base: Any, *, workspace: str = "") -> bool:
    if not failing_ids or same_env is None or base is None:
        return False
    if not same_env.ran or same_env.passed or same_env.exit_code != 1:
        return False
    if not base.ran or base.passed or base.exit_code != 1:
        return False
    unique_ids = tuple(dict.fromkeys(failing_ids))
    expected_keys = {expected_record_key(node_id) for node_id in unique_ids}
    if len(expected_keys) != len(unique_ids):
        return False
    same_map = _indexed_failed_call_records(same_env.records, expected_keys)
    base_map = _indexed_failed_call_records(base.records, expected_keys)
    if same_map is None or base_map is None:
        return False
    same_root = same_env.root or same_env.cwd or workspace
    base_root = base.root or base.cwd
    return all(
        _normalised_record_fields(same_map[key], same_root) == _normalised_record_fields(base_map[key], base_root)
        for key in expected_keys
    )
