"""Literal-only tests for the I/O-free CI verdict in ``flow/github/ci_policy.py``."""

from __future__ import annotations

import pytest
from sandbox_executor.flow.github.ci_policy import (
    CORE_WORKFLOWS_PENDING_CHECK_NAME,
    _ci_green,
    _extract_failed_ci_check_names,
    _is_code_scanning_check,
    code_scanning_workflow_for,
    core_ci_registered,
    local_tests_ci_status,
    summarise_ci_checks,
)


def counts(checks: list[dict[str, str]]) -> tuple[int, int, int, int, int, bool]:
    s = summarise_ci_checks(checks)
    return s["total"], s["passed"], s["failed"], s["pending"], s["skipped"], s["all_passed"]


@pytest.mark.parametrize(
    ("check", "expected"),
    [
        ({"bucket": "pass"}, (1, 1, 0, 0, 0, True)),
        ({"bucket": "PASS"}, (1, 1, 0, 0, 0, True)),
        ({"bucket": "fail"}, (1, 0, 1, 0, 0, False)),
        ({"bucket": "pending"}, (1, 0, 0, 1, 0, False)),
        ({"bucket": "skipping"}, (1, 0, 0, 0, 1, True)),
        ({"bucket": "skip"}, (1, 0, 0, 0, 1, True)),
        ({"state": "SUCCESS"}, (1, 1, 0, 0, 0, True)),
        ({"state": "completed"}, (1, 1, 0, 0, 0, True)),
        ({"state": "FAILURE"}, (1, 0, 1, 0, 0, False)),
        ({"state": "TIMED_OUT"}, (1, 0, 1, 0, 0, False)),
        ({"state": "ACTION_REQUIRED"}, (1, 0, 1, 0, 0, False)),
        ({"state": "IN_PROGRESS"}, (1, 0, 0, 1, 0, False)),
        ({"state": "QUEUED"}, (1, 0, 0, 1, 0, False)),
        ({"state": "PENDING"}, (1, 0, 0, 1, 0, False)),
        ({"state": "SKIPPED"}, (1, 0, 0, 0, 1, True)),
        ({"state": "SUCCESS", "bucket": "fail"}, (1, 0, 1, 0, 0, False)),
        ({"state": "NEUTRAL", "bucket": "cancel"}, (1, 0, 0, 0, 0, True)),
        ({"state": "CANCELLED", "bucket": "cancel"}, (1, 0, 1, 0, 0, False)),
        ({"state": "cancelled"}, (1, 0, 1, 0, 0, False)),
        ({"state": "STALE"}, (1, 0, 1, 0, 0, False)),
    ],
)
def test_summarise_ci_checks_classifies_each_bucket_and_state(check, expected):
    assert counts([check]) == expected


def test_summarise_ci_checks_of_an_empty_list_is_not_green():
    assert summarise_ci_checks([]) == {
        "source": "github_cli",
        "total": 0,
        "passed": 0,
        "failed": 0,
        "pending": 0,
        "skipped": 0,
        "all_passed": False,
        "core_checks_registered": True,
        "checks": [],
    }


def test_summarise_ci_checks_keeps_the_raw_checks():
    checks = [{"name": "unit", "bucket": "pass"}, {"name": "lint", "bucket": "pending"}]
    summary = summarise_ci_checks(checks)
    assert summary["checks"] is checks
    assert (summary["source"], summary["all_passed"]) == ("github_cli", False)


def test_local_tests_ci_status_is_a_fresh_passing_dict_on_every_call():
    first = local_tests_ci_status()
    assert first == {
        "source": "local_tests",
        "total": 1,
        "passed": 1,
        "failed": 0,
        "pending": 0,
        "skipped": 0,
        "all_passed": True,
        "checks": [{"name": "local_tests", "bucket": "pass", "state": "SUCCESS"}],
    }
    first["checks"].append({"name": "leak"})
    first["all_passed"] = False
    assert local_tests_ci_status()["checks"] == [{"name": "local_tests", "bucket": "pass", "state": "SUCCESS"}]
    assert local_tests_ci_status()["all_passed"] is True


@pytest.mark.parametrize(
    ("ci_status", "tests_failed", "expected"),
    [
        ({"all_passed": True}, False, True),
        ({"all_passed": True}, True, False),
        ({"all_passed": False}, False, False),
        ({"all_passed": "yes"}, False, False),
        ({}, False, None),
        ({"measured": False, "all_passed": True}, False, None),
    ],
)
def test_ci_green(ci_status, tests_failed, expected):
    assert _ci_green(ci_status, tests_failed) is expected


def test_extract_failed_ci_check_names_dedups_and_skips_non_dicts():
    ci_status = {
        "checks": [
            {"name": "unit", "bucket": "fail"},
            "not-a-dict",
            {"name": " unit ", "state": "FAILURE"},
            {"name": "lint", "state": "timed_out"},
            {"name": "", "bucket": "fail"},
            {"name": "docs", "bucket": "pass"},
            {"name": "e2e", "state": "ACTION_REQUIRED"},
        ]
    }
    assert _extract_failed_ci_check_names(ci_status) == ["unit", "lint", "e2e"]


def test_extract_failed_ci_check_names_appends_local_tests_once():
    assert _extract_failed_ci_check_names(None, tests_failed=True) == ["local_tests"]
    ci_status = {"checks": [{"name": "local_tests", "bucket": "fail"}]}
    assert _extract_failed_ci_check_names(ci_status, tests_failed=True) == ["local_tests"]
    assert _extract_failed_ci_check_names({"checks": "x"}) == []


def test_extract_failed_ci_check_names_names_cancelled_and_stale_checks_but_not_neutral():
    ci_status = {
        "checks": [
            {"name": "unit", "state": "CANCELLED", "bucket": "cancel"},
            {"name": "lint", "state": "STALE"},
            {"name": "docs", "state": "NEUTRAL", "bucket": "cancel"},
        ]
    }
    assert _extract_failed_ci_check_names(ci_status) == ["unit", "lint"]


def macos_gate_checks(bucket: str, state: str) -> list[dict[str, str]]:
    skipped = [{"name": f"unit (macos-latest, shard {n} of 2)", "bucket": bucket, "state": state} for n in (1, 2)]
    passed = [{"name": name, "bucket": "pass", "state": "SUCCESS"} for name in ("unit (ubuntu-latest)", "macOS gate")]
    return passed + skipped


@pytest.mark.parametrize(
    ("bucket", "state"),
    [("skipping", "SKIPPED"), ("skipping", "skipped"), ("skip", "SKIPPED"), ("skip", "")],
)
def test_job_level_skipped_macos_checks_are_neither_failed_nor_pending(bucket, state):
    summary = summarise_ci_checks(macos_gate_checks(bucket, state))

    assert (summary["passed"], summary["skipped"], summary["failed"], summary["pending"]) == (2, 2, 0, 0)
    assert summary["all_passed"] is True


def test_extract_failed_ci_check_names_never_names_a_skipped_check():
    ci_status = summarise_ci_checks(macos_gate_checks("skipping", "SKIPPED"))

    assert _extract_failed_ci_check_names(ci_status) == []


CODEQL_GREEN = [
    {"name": "CodeQL", "workflow": "", "bucket": "pass", "state": "SUCCESS"},
    {"name": "Analyze (actions)", "workflow": "CodeQL", "bucket": "pass", "state": "SUCCESS"},
    {"name": "Analyze (python)", "workflow": "CodeQL", "bucket": "pass", "state": "SUCCESS"},
]
CORE_UNIT = {"name": "unit", "workflow": "Test - Unit", "bucket": "pass", "state": "SUCCESS"}


@pytest.mark.parametrize(
    ("check", "expected"),
    [
        ({"name": "Analyze (python)", "workflow": "CodeQL"}, True),
        ({"name": "Analyze (actions)", "workflow": " CodeQL "}, True),
        ({"name": "CodeQL", "workflow": ""}, True),
        ({"name": "CodeQL"}, True),
        ({"name": "unit", "workflow": "Test - Unit"}, False),
        ({"name": "CodeQL", "workflow": "Test - Unit"}, False),
        ({"name": "Analyze (python)"}, False),
    ],
)
def test_is_code_scanning_check(check, expected):
    assert _is_code_scanning_check(check) is expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [("Analyze (python)", "CodeQL"), (" Analyze (actions)", "CodeQL"), ("unit", ""), ("Analyzer", "")],
)
def test_code_scanning_workflow_for_job_names(name, expected):
    assert code_scanning_workflow_for(name) == expected


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ({"source": "github_cli"}, True),
        ({"source": "github_cli", "core_checks_registered": True}, True),
        ({"source": "github_cli", "core_checks_registered": False}, False),
        ({"source": "local_tests"}, False),
    ],
)
def test_core_ci_registered(status, expected):
    assert core_ci_registered(status) is expected


def test_codeql_only_green_list_is_pending_core_registration_not_passed():
    checks = [dict(c) for c in CODEQL_GREEN]
    summary = summarise_ci_checks(checks)

    assert summary["all_passed"] is False
    assert summary["core_checks_registered"] is False
    assert (summary["total"], summary["passed"], summary["failed"], summary["pending"]) == (4, 3, 0, 1)
    assert CORE_WORKFLOWS_PENDING_CHECK_NAME in [c["name"] for c in summary["checks"]]
    assert checks == CODEQL_GREEN
    assert _extract_failed_ci_check_names(summary) == []


def test_codeql_only_list_with_a_failed_analyze_check_still_counts_the_failure():
    checks = [*CODEQL_GREEN[:2], {"name": "Analyze (python)", "workflow": "CodeQL", "bucket": "fail"}]
    summary = summarise_ci_checks(checks)

    assert (summary["failed"], summary["pending"], summary["all_passed"]) == (1, 1, False)
    assert _extract_failed_ci_check_names(summary) == ["Analyze (python)"]


@pytest.mark.parametrize("checks", [[*CODEQL_GREEN, CORE_UNIT], [CORE_UNIT]])
def test_lists_with_a_core_check_keep_their_summary(checks):
    summary = summarise_ci_checks(checks)

    assert summary["checks"] is checks
    assert summary["core_checks_registered"] is True
    assert (summary["total"], summary["pending"], summary["all_passed"]) == (len(checks), 0, True)
