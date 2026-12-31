from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.calibration_rows import (
    INFRASTRUCTURE_FAILURE_PATTERNS,
    is_infrastructure_failure,
)
from sandbox_executor.provider_limits import limit_scope_in_text

_REPO_ROOT = Path(__file__).resolve().parents[3]
_LEDGER_PATH = _REPO_ROOT / "holon-knowledge" / "ledger" / "executions.jsonl"
_FAILURE_TEXT_FIELDS = ("summary", "error", "failure_reason")
# why: the ledger keeps growing, and a row stored after this instant is not this comparison's to judge.
_LEDGER_CUT_OFF = datetime(2026, 12, 25, tzinfo=UTC)
_RESOLVER_TAIL = "Review Loop halted: resolver failed: Resolver agent exited with code 1; output tail: "

_REAL_STORED_LIMIT_ROWS: dict[str, str] = {
    "REV-1794893314-d27bc56e-claude-agent": "resolver session limit",
    "REV-1794920909-2a89a2c5-claude-agent": "resolver session limit",
    "REV-1795769019-43b1f756-antigravity-agent": "resolver individual quota / 429",
    "REV-1795824504-066684e8-antigravity-agent": "resolver individual quota",
    "REV-1795835847-86528882-antigravity-agent": "resolver third-party quota",
    "REV-1796484159-52b155ad-claude-agent": "resolver org monthly spend limit",
    "REV-1798063756-df81da0e-claude-agent": "GitHub GraphQL API rate limit",
    "REV-1798063848-6a398f82-claude-agent": "GitHub GraphQL API rate limit",
    "REV-1798063894-540df058-claude-agent": "GitHub GraphQL API rate limit",
    "REV-1798064523-93442323-claude-agent": "GitHub GraphQL API rate limit",
}
_DELIVERY_FAILURE_ROWS_MENTIONING_LIMIT_FILES: frozenset[str] = frozenset(
    {
        "REV-1797865692-5e4f43d2-claude-agent",
    }
)


def _pre_change_is_infrastructure_failure(record: dict[str, Any]) -> bool:
    text = " ".join(str(record.get(field) or "") for field in _FAILURE_TEXT_FIELDS)
    if limit_scope_in_text(text) is not None:
        return True
    return any(pattern.search(text) for pattern in INFRASTRUCTURE_FAILURE_PATTERNS)


def _stored_by_the_cut_off(row: dict[str, Any]) -> bool:
    created_at = str(row.get("created_at") or "")
    if not created_at:
        return False
    return datetime.fromisoformat(created_at.replace("Z", "+00:00")) <= _LEDGER_CUT_OFF


def _load_ledger_rows() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with _LEDGER_PATH.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped:
                continue
            row = json.loads(stripped)
            if isinstance(row, dict):
                rows.append(row)
    return rows


def test_real_stored_limit_rows_stay_infrastructure_failures() -> None:
    rows = _load_ledger_rows()
    by_id: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        execution_id = str(row.get("execution_id") or "")
        if execution_id:
            by_id.setdefault(execution_id, []).append(row)

    for execution_id, kind in _REAL_STORED_LIMIT_ROWS.items():
        matching = [row for row in by_id.get(execution_id, []) if row.get("summary")]
        assert matching, f"expected stored ledger row {execution_id} ({kind}) to exist"
        assert all(is_infrastructure_failure(row) for row in matching), (
            f"real limit row {execution_id} ({kind}) must stay an infrastructure failure"
        )

    for execution_id in _DELIVERY_FAILURE_ROWS_MENTIONING_LIMIT_FILES:
        matching = [row for row in by_id.get(execution_id, []) if row.get("summary")]
        assert matching, f"expected stored ledger row {execution_id} to exist"
        assert all(not is_infrastructure_failure(row) for row in matching), (
            f"delivery failure row {execution_id} must not be classified as an infrastructure failure"
        )


def test_stored_ledger_classification_diff_names_every_changed_row() -> None:
    rows = [row for row in _load_ledger_rows() if _stored_by_the_cut_off(row)]
    assert len(rows) > 30000
    changed_to_delivery: list[tuple[str, bool, bool, str]] = []
    changed_to_infra: list[tuple[str, bool, bool, str]] = []

    for row in rows:
        before = _pre_change_is_infrastructure_failure(row)
        after = is_infrastructure_failure(row)
        if before == after:
            continue
        execution_id = str(row.get("execution_id") or "")
        excerpt = str(row.get("summary") or row.get("error") or row.get("failure_reason") or "")[:160]
        if before and not after:
            changed_to_delivery.append((execution_id, before, after, excerpt))
        else:
            changed_to_infra.append((execution_id, before, after, excerpt))

    for execution_id, _before, _after, excerpt in changed_to_delivery:
        assert execution_id not in _REAL_STORED_LIMIT_ROWS, (
            f"real limit row {execution_id} regressed to delivery failure: {excerpt}"
        )
        assert execution_id in _DELIVERY_FAILURE_ROWS_MENTIONING_LIMIT_FILES, (
            f"unexpected row transitioned infra->delivery: {execution_id}: {excerpt}"
        )

    assert changed_to_infra == [], f"unexpected rows transitioned delivery->infra: {changed_to_infra}"


@pytest.mark.parametrize(
    "summary",
    [
        "assertion: expected 'code 1 (quota)' got None",
        "3 tests failed in test_github_rate_limit_wait.py",
        "flow/limit_wait.py raises TypeError",
        "review: the message You've hit your session limit is not tested",
        "Account limit reset passed; the conflict resolver runs again on claude-agent / m.",
        "review: the line that starts with Account limit: has no test",
        "review: the line that starts with Model limit: has no test",
    ],
)
def test_quoted_engine_cause_and_limit_test_summaries_stay_delivery_failures(summary: str) -> None:
    assert not is_infrastructure_failure({"summary": summary})


@pytest.mark.parametrize(
    "engine_cause",
    [
        "Stage calibrate parked_quota: claude-agent / claude-fable-5-2 is out of quota; no reset time.",
        "Usage limit: claude-agent / claude-fable-5-2 is out of quota on stage calibrate (resets 2026-12-01T06:21:00Z)",
        "PR create failed for 'a-branch/_': GraphQL: API rate limit already exceeded for user ID 1.",
        "Plan execution failed with exit code 1 (quota (resets 2026-12-01T06:40Z): account-wide)",
        f"{_RESOLVER_TAIL}You've hit your session limit \u00b7 resets 8:40am (UTC)",
        "Account limit: claude-agent / claude-opus-5-5 is stopped by a limit that covers the whole account, which "
        "resets at 2026-12-01T06:40:00Z; no other model is tried.",
        "Account limit: claude-agent / claude-opus-5-5 is stopped by a limit that covers the whole account and named "
        "no reset time; no other model is tried.",
        "Model limit: claude-agent / claude-opus-5-5 is out of quota (no reset time was named); continuing on a-model.",
    ],
)
@pytest.mark.parametrize("field", _FAILURE_TEXT_FIELDS)
def test_an_engine_cause_is_a_limit_stop_and_a_quote_of_it_is_a_delivery_failure(field: str, engine_cause: str) -> None:
    assert is_infrastructure_failure({field: f"Review Loop halted without consensus: {engine_cause}"})
    assert not is_infrastructure_failure({field: f'review: the summary "{engine_cause}" is asserted by no test'})
    assert not is_infrastructure_failure({field: f"review: the summary `{engine_cause}` is asserted by no test"})


@pytest.mark.parametrize(
    "gh_error",
    [
        "GraphQL: API rate limit already exceeded for user ID 1.",
        "gh: API rate limit exceeded for user ID 1. (HTTP 403)",
        "HTTP 403: You have exceeded a secondary rate limit. Please wait a few minutes before you try again.",
        "HTTP 429: Too Many Requests (https://api.github.com/graphql)",
        "error checking for existing pull request: status code 429",
        "Warning: 1 uncommitted change\npull request create failed: GraphQL: API rate limit exceeded",
    ],
)
def test_a_github_limit_that_stops_the_pull_request_is_an_infrastructure_failure(gh_error: str) -> None:
    cause = f"PR create failed for 'a-branch/_': {gh_error}"

    assert is_infrastructure_failure({"failure_reason": f"{cause}; final verdicts: no reviewer returned a verdict"})
    assert not is_infrastructure_failure({"summary": f"review: {gh_error}"})


@pytest.mark.parametrize(
    "summary",
    [
        "PR create failed for 'a-branch/_': GraphQL: Body is too long (createPullRequest)",
        "PR create failed for 'a-branch/_': pull request 429 is closed",
        "PR create failed for 'hac-secondary rate limit/_': GraphQL: Body is too long",
        "PR create failed for 'a-branch/_': Body is too long; final verdicts: the secondary rate limit has no test",
    ],
)
def test_another_pull_request_failure_is_the_deliverys_own(summary: str) -> None:
    assert not is_infrastructure_failure({"summary": summary})


@pytest.mark.parametrize(
    "tail",
    [
        "You've hit your session limit \u00b7 resets 8:40am (UTC)",
        "You've hit your session limit \u00b7 resets 8:40am (UTC); not approved: reviewer 2 final verdict CHANGES",
        "You've hit your org's monthly spend limit \u00b7 ask your admin; final verdicts: Reviewer 1 APPROVED (0/0/0)",
        "root agent idle\nerror: Individual quota reached. Please upgrade your subscription. Resets in 1h47m1s.",
        'error: Individual quota reached.\nAGY_ERROR: {"short_error":"RESOURCE_EXHAUSTED (code 429)","error_code":429}'
        "; final verdicts: no reviewer returned a verdict",
        "Error: 429 insufficient_quota",
    ],
)
def test_a_resolver_tail_that_ends_on_a_limit_is_an_infrastructure_failure(tail: str) -> None:
    assert is_infrastructure_failure({"summary": f"{_RESOLVER_TAIL}{tail}"})


@pytest.mark.parametrize(
    "tail",
    [
        "3 tests failed in test_github_rate_limit_wait.py",
        "3 tests failed in test_github_rate_limit_wait.py; not approved: reviewer 1 final verdict CHANGES_REQUESTED",
        "flow/limit_wait.py raises TypeError",
        'assert "You\'ve hit your session limit" in message; final verdicts: no reviewer returned a verdict',
        "You've hit your session limit \u00b7 resets 8:40am (UTC)\nTraceback (most recent call last):\nTypeError: boom",
        "TypeError: boom; final verdicts: the reviewer quoted You've hit your session limit",
        "Quota exceeded branch is untested",
    ],
)
def test_a_resolver_tail_that_only_mentions_a_limit_is_a_delivery_failure(tail: str) -> None:
    assert not is_infrastructure_failure({"summary": f"{_RESOLVER_TAIL}{tail}"})
