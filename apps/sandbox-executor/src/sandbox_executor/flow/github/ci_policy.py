from __future__ import annotations

from typing import Any

# why: this verdict stays I/O-free (no subprocess, no environment); ci.py owns the gh call

_FAILED_STATES = ("FAILURE", "TIMED_OUT", "ACTION_REQUIRED", "CANCELLED", "STALE")
_PENDING_STATES = ("IN_PROGRESS", "QUEUED", "PENDING")
CODE_SCANNING_WORKFLOW = "CodeQL"
CORE_WORKFLOWS_PENDING_CHECK_NAME = "core PR workflows awaiting registration"
# why: the commit check-runs API carries no workflow name, so CodeQL jobs are known there only by their job name
CODE_SCANNING_JOB_PREFIX = "Analyze ("


def _is_passed(check: dict[str, Any]) -> bool:
    bucket = str(check.get("bucket", "")).lower()
    state = str(check.get("state", "")).upper()
    return bucket == "pass" or (state in ("SUCCESS", "COMPLETED") and bucket != "fail")


def _is_failed(check: dict[str, Any]) -> bool:
    bucket = str(check.get("bucket", "")).lower()
    state = str(check.get("state", "")).upper()
    return bucket == "fail" or state in _FAILED_STATES


def _is_pending(check: dict[str, Any]) -> bool:
    bucket = str(check.get("bucket", "")).lower()
    state = str(check.get("state", "")).upper()
    return bucket == "pending" or state in _PENDING_STATES


def _is_skipped(check: dict[str, Any]) -> bool:
    bucket = str(check.get("bucket", "")).lower()
    state = str(check.get("state", "")).upper()
    return bucket in ("skipping", "skip") or state == "SKIPPED"


def _is_code_scanning_check(check: dict[str, Any]) -> bool:
    workflow = str(check.get("workflow") or "").strip()
    name = str(check.get("name") or "").strip()
    return workflow == CODE_SCANNING_WORKFLOW or (not workflow and name == CODE_SCANNING_WORKFLOW)


def code_scanning_workflow_for(name: str) -> str:
    return CODE_SCANNING_WORKFLOW if name.strip().startswith(CODE_SCANNING_JOB_PREFIX) else ""


def core_ci_registered(status: dict[str, Any]) -> bool:
    return status.get("source") == "github_cli" and status.get("core_checks_registered") is not False


def _core_workflows_pending_check() -> dict[str, Any]:
    return {"name": CORE_WORKFLOWS_PENDING_CHECK_NAME, "bucket": "pending", "state": "PENDING"}


def _count_checks(checks: list[dict[str, Any]]) -> tuple[int, int, int, int]:
    passed = sum(1 for c in checks if _is_passed(c))
    failed = sum(1 for c in checks if _is_failed(c))
    pending = sum(1 for c in checks if _is_pending(c))
    skipped = sum(1 for c in checks if _is_skipped(c))
    return passed, failed, pending, skipped


def summarise_ci_checks(raw_checks: list[dict[str, Any]]) -> dict[str, Any]:
    # why: during dispatch lag CodeQL registers within about 40 s while core PR workflows stay unqueued for minutes
    only_code_scanning = all(isinstance(c, dict) and _is_code_scanning_check(c) for c in raw_checks)
    core_checks_registered = not (raw_checks and only_code_scanning)
    checks = raw_checks if core_checks_registered else [*raw_checks, _core_workflows_pending_check()]
    total = len(checks)
    passed, failed, pending, skipped = _count_checks(checks)
    return {
        "source": "github_cli",
        "total": total,
        "passed": passed,
        "failed": failed,
        "pending": pending,
        "skipped": skipped,
        "all_passed": (total > 0) and (passed > 0) and (failed == 0) and (pending == 0),
        "core_checks_registered": core_checks_registered,
        "checks": checks,
    }


def local_tests_ci_status() -> dict[str, Any]:
    return {
        "source": "local_tests",
        "total": 1,
        "passed": 1,
        "failed": 0,
        "pending": 0,
        "skipped": 0,
        "all_passed": True,
        "checks": [{"name": "local_tests", "bucket": "pass", "state": "SUCCESS"}],
    }


def _ci_green(ci_status: dict[str, Any], tests_failed: bool) -> bool | None:
    if ci_status.get("measured") is False or "all_passed" not in ci_status:
        # why: an unmeasured CI status is unknown, and unknown is never green
        return None
    return ci_status.get("all_passed") is True and not tests_failed


def _extract_failed_ci_check_names(ci_status: dict[str, Any] | None, tests_failed: bool = False) -> list[str]:
    failing: list[str] = []
    if ci_status and isinstance(ci_status.get("checks"), list):
        for check in ci_status["checks"]:
            if not isinstance(check, dict):
                continue
            bucket = str(check.get("bucket") or "").lower()
            state = str(check.get("state") or "").upper()
            if bucket == "fail" or state in _FAILED_STATES:
                name = str(check.get("name") or "").strip()
                if name and name not in failing:
                    failing.append(name)
    if tests_failed and "local_tests" not in failing:
        failing.append("local_tests")
    return failing
