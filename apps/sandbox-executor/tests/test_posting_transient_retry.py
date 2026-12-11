from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.posting import PostRequest, post_review_consensus
from sandbox_executor.flow.review.records import POSTING_ERROR_CONTEXT_MAX_CHARS
from sandbox_executor.transient_infra import is_transient_infra_failure, retry_transient_infra

REVIEW_TARGET = "feature/consensus-post"
DNS_FAILURE = "dial tcp: lookup api.github.com on 192.168.65.7:53: no such host"
CONNECTION_RESET = "Post https://api.github.com/graphql: read: Connection reset by peer"
GATEWAY_TIMEOUT = "HTTP 504: Gateway Timeout (https://api.github.com/graphql)"
COMMAND_TIMEOUT_QUOTING_A_MARKER = (
    "Command '['gh', 'pr', 'review', '7', '--comment', '--body', 'the log says connection refused']' "
    "timed out after 60 seconds"
)
CLEAN_HEAD = {"is_dirty": False, "merge_state_status": "CLEAN", "mergeable": "MERGEABLE"}
POSTED_RESULT: dict[str, Any] = {
    "target": REVIEW_TARGET,
    "gh_available": True,
    "diagnostics": "Review consensus posted once.",
    "discussion_comment": {"attempted": False, "success": False, "output": ""},
    "official_review": {
        "attempted": True,
        "flag": "--comment",
        "success": True,
        "self_approval_fallback": False,
        "output": "",
    },
    "dual_posted": True,
}
TRANSIENT_DETAILS = [
    "fatal: unable to access 'https://github.com/org/repo.git/': Could not resolve host: github.com",
    "ssh: Could not resolve hostname github.com: Temporary failure in name resolution",
    "ssh: connect to host github.com: Name or service not known",
    DNS_FAILURE,
    CONNECTION_RESET,
    "ssh: connect to host github.com port 22: Connection refused",
    "ssh: connect to host github.com port 22: Connection timed out",
    "ssh: connect to host github.com port 22: Operation timed out",
    "dial tcp 140.82.121.6:443: connect: network is unreachable",
    "Reviewer ensemble container dispatch exited with code 125 without writing results",
    "Resolver container exited with code 125",
    "docker run failed (exit code 125)",
    "exit status 125",
    "docker run exit 125",
    "COULD NOT RESOLVE HOST: GITHUB.COM",
    "HTTP 500: Internal Server Error",
    "HTTP 502: Bad Gateway",
    "HTTP 503: Service Unavailable",
    GATEWAY_TIMEOUT,
    "gh: Bad Gateway",
    "gh: Service Unavailable",
]
PERMANENT_DETAILS = [
    "",
    "HTTP 422: Unprocessable Entity",
    "HTTP 401: Bad credentials",
    "HTTP 403: Resource not accessible by integration",
    "HTTP 404: Not Found",
    "Bad credentials",
    "gh exploded",
    "exit code 1",
    "exited with code 1250",
    "finished in 125.5s",
    "Reviewer timed out after 900 seconds",
    COMMAND_TIMEOUT_QUOTING_A_MARKER,
    f"HTTP 422: Unprocessable Entity\n{CONNECTION_RESET}",
    f"{DNS_FAILURE}; HTTP 401: Bad credentials",
    f"Bad credentials\n{CONNECTION_RESET}",
    "HTTP 5000: not a server status",
    "HTTP 501: Not Implemented",
    f"HTTP 422: Unprocessable Entity\n{GATEWAY_TIMEOUT}",
]


class _ScriptedCall:
    def __init__(self, outcomes: list[Any], events: list[str] | None = None) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []
        self.events = events if events is not None else []

    def __call__(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        self.events.append("post")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@dataclass
class _PostRun:
    error: str | None
    result: dict[str, Any]
    sleeps: list[float]
    act_post_rows: list[dict[str, Any]]
    logs: list[str]


def _same_text(result: str) -> str:
    return result


def _unposted_result(output: str) -> dict[str, Any]:
    failed_step = {"attempted": True, "success": False, "output": output}
    return {
        "target": REVIEW_TARGET,
        "gh_available": True,
        "diagnostics": "Review posting failed: review=False, comment=False.",
        "discussion_comment": dict(failed_step),
        "official_review": {**failed_step, "flag": "--comment", "self_approval_fallback": False},
        "dual_posted": False,
    }


def _act_post_rows(ledger: Path) -> list[dict[str, Any]]:
    if not ledger.exists():
        return []
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [row for row in rows if str(row.get("action_id", "")).startswith("ACT-POST")]


def _post_consensus(ledger_dir: Path, post: _ScriptedCall, **request_overrides: Any) -> _PostRun:
    ledger_dir.mkdir(parents=True, exist_ok=True)
    ledger = ledger_dir / "ledger.jsonl"
    context = FlowContext(repo_dir=str(ledger_dir), execution_branch=REVIEW_TARGET, token_reduce=False)
    request_fields: dict[str, Any] = {
        "repo_dir": str(ledger_dir),
        "review_target": REVIEW_TARGET,
        "consensus_data": {"approved": False},
        "proxy_env": None,
        "reviewers": [],
        "title": "t",
        "iteration": 1,
        **request_overrides,
    }
    sleeps: list[float] = []
    error, result = post_review_consensus(
        post, context, str(ledger), PostRequest(**request_fields), sleep_fn=sleeps.append
    )
    return _PostRun(error, result, sleeps, _act_post_rows(ledger), context.logs)


@pytest.mark.parametrize("detail", TRANSIENT_DETAILS)
def test_a_network_or_container_start_failure_is_transient(detail: str) -> None:
    assert is_transient_infra_failure(detail) is True


@pytest.mark.parametrize("detail", PERMANENT_DETAILS)
def test_every_other_failure_text_is_permanent(detail: str) -> None:
    assert is_transient_infra_failure(detail) is False


def test_a_result_that_is_no_failure_returns_at_once() -> None:
    operation = _ScriptedCall([""])
    sleeps: list[float] = []
    logs: list[str] = []

    result = retry_transient_infra(operation, _same_text, logs.append, sleep_fn=sleeps.append)

    assert (result, len(operation.calls), sleeps, logs) == ("", 1, [], [])


def test_a_lasting_transient_failure_uses_four_tries_and_returns_the_last_result() -> None:
    operation = _ScriptedCall([f"{DNS_FAILURE} (call {number})" for number in (1, 2, 3, 4)])
    sleeps: list[float] = []
    logs: list[str] = []

    result = retry_transient_infra(operation, _same_text, logs.append, sleep_fn=sleeps.append)

    assert result == f"{DNS_FAILURE} (call 4)"
    assert len(operation.calls) == 4
    assert sleeps == [5.0, 15.0, 30.0]
    assert sum(sleeps) <= 120.0
    assert len(logs) == 4
    assert all("transient infrastructure" in line for line in logs)
    assert "try 1 of 4" in logs[0] and "5s" in logs[0]
    assert "try 2 of 4" in logs[1] and "15s" in logs[1]
    assert "try 3 of 4" in logs[2] and "30s" in logs[2]
    assert "try 4 of 4" in logs[3] and "no try left" in logs[3]


@pytest.mark.parametrize(("backoff_seconds", "expected_tries"), [((5.0,), 2), ((1.0, 2.0, 3.0), 4)])
def test_the_schedule_length_sets_the_number_of_tries(backoff_seconds: tuple[float, ...], expected_tries: int) -> None:
    operation = _ScriptedCall([DNS_FAILURE] * expected_tries)
    sleeps: list[float] = []

    retry_transient_infra(operation, _same_text, [].append, backoff_seconds=backoff_seconds, sleep_fn=sleeps.append)

    assert len(operation.calls) == expected_tries
    assert sleeps == list(backoff_seconds)


@pytest.mark.parametrize("backoff_seconds", [(60.0, 60.5), (-1.0,)])
def test_an_unbounded_schedule_is_refused_before_the_first_try(backoff_seconds: tuple[float, ...]) -> None:
    operation = _ScriptedCall([DNS_FAILURE])
    sleeps: list[float] = []

    with pytest.raises(ValueError, match="backoff"):
        retry_transient_infra(operation, _same_text, [].append, backoff_seconds=backoff_seconds, sleep_fn=sleeps.append)

    assert (operation.calls, sleeps) == ([], [])


def test_a_logged_detail_never_shows_a_credential() -> None:
    secret = "s3cretTOKENvalue99"
    detail = (
        f"fatal: unable to access 'https://x-access-token:{secret}@github.com/org/repo.git/': "
        "Could not resolve host: github.com"
    )
    logs: list[str] = []

    result = retry_transient_infra(_ScriptedCall([detail] * 4), _same_text, logs.append, sleep_fn=[].append)

    assert result == detail
    assert len(logs) == 4
    assert all("transient infrastructure" in line and secret not in line for line in logs)


def test_a_permanent_failure_after_a_transient_one_stops_the_retry() -> None:
    operation = _ScriptedCall([DNS_FAILURE, "HTTP 422: Unprocessable Entity", "never read"])
    sleeps: list[float] = []

    result = retry_transient_infra(operation, _same_text, [].append, sleep_fn=sleeps.append)

    assert (result, len(operation.calls), sleeps) == ("HTTP 422: Unprocessable Entity", 2, [5.0])


def test_a_post_recovers_after_a_raised_transient_error(tmp_path: Path) -> None:
    resolver_error = RuntimeError("gh: Could not resolve host: api.github.com")
    post = _ScriptedCall([resolver_error, POSTED_RESULT])

    run = _post_consensus(tmp_path, post)

    assert run.error is None
    assert run.result is POSTED_RESULT
    assert len(post.calls) == 2
    assert post.calls[0]["target"] == REVIEW_TARGET
    assert run.sleeps == [5.0]
    assert [row["outcome"] for row in run.act_post_rows] == ["success"]
    retry_lines = [line for line in run.logs if "transient infrastructure" in line]
    assert len(retry_lines) == 1
    assert "try 1 of 4" in retry_lines[0] and REVIEW_TARGET in retry_lines[0]


def test_a_post_recovers_after_two_unposted_transient_results(tmp_path: Path) -> None:
    post = _ScriptedCall([_unposted_result(CONNECTION_RESET), _unposted_result(CONNECTION_RESET), POSTED_RESULT])

    run = _post_consensus(tmp_path, post)

    assert run.error is None
    assert len(post.calls) == 3
    assert run.sleeps == [5.0, 15.0]
    assert [row["outcome"] for row in run.act_post_rows] == ["success"]


def test_a_recovered_post_keeps_the_shape_of_the_success_row(tmp_path: Path) -> None:
    recovered = _post_consensus(tmp_path / "recovered", _ScriptedCall([RuntimeError(DNS_FAILURE), POSTED_RESULT]))
    first_try = _post_consensus(tmp_path / "first_try", _ScriptedCall([POSTED_RESULT]))

    (recovered_row,) = recovered.act_post_rows
    (first_try_row,) = first_try.act_post_rows
    assert set(recovered_row) == set(first_try_row)
    assert "error_context" not in recovered_row
    assert first_try.sleeps == []


def test_a_lasting_transient_failure_fails_closed_with_one_failure_row(tmp_path: Path) -> None:
    unposted_results = [_unposted_result(f"{CONNECTION_RESET} (call {number})") for number in (1, 2, 3, 4)]
    post = _ScriptedCall(unposted_results)

    run = _post_consensus(tmp_path, post)

    assert run.error is not None
    assert REVIEW_TARGET in run.error and CONNECTION_RESET in run.error
    assert run.result is unposted_results[3]
    assert len(post.calls) == 4
    assert run.sleeps == [5.0, 15.0, 30.0]
    (failure_row,) = run.act_post_rows
    assert failure_row["outcome"] == "failure"
    assert f"{CONNECTION_RESET} (call 4)" in failure_row["error_context"]
    assert any("no try left" in line for line in run.logs)


def test_a_consensus_post_recovers_after_a_gateway_timeout(tmp_path: Path) -> None:
    post = _ScriptedCall([_unposted_result("HTTP 504: Gateway Timeout"), POSTED_RESULT])

    run = _post_consensus(tmp_path, post)

    assert run.error is None
    assert run.result is POSTED_RESULT
    assert len(post.calls) == 2
    assert run.sleeps == [5.0]
    assert [row["outcome"] for row in run.act_post_rows] == ["success"]


def test_a_lasting_gateway_timeout_fails_closed_after_four_tries(tmp_path: Path) -> None:
    unposted_results = [_unposted_result(f"HTTP 504: Gateway Timeout (call {number})") for number in (1, 2, 3, 4)]
    post = _ScriptedCall(unposted_results)

    run = _post_consensus(tmp_path, post)

    assert run.error is not None
    assert f"Posting the review consensus for '{REVIEW_TARGET}' failed" in run.error
    assert run.result is unposted_results[3]
    assert len(post.calls) == 4
    assert run.sleeps == [5.0, 15.0, 30.0]
    assert [row["outcome"] for row in run.act_post_rows] == ["failure"]


@pytest.mark.parametrize(
    "permanent_outcome",
    [RuntimeError("HTTP 422: Unprocessable Entity"), _unposted_result("HTTP 401: Bad credentials")],
    ids=["raised-validation-error", "unposted-authentication-error"],
)
def test_a_permanent_error_fails_at_once_without_a_retry(tmp_path: Path, permanent_outcome: Any) -> None:
    post = _ScriptedCall([permanent_outcome])

    run = _post_consensus(tmp_path, post)

    assert run.error is not None and "HTTP 4" in run.error
    assert len(post.calls) == 1
    assert run.sleeps == []
    assert [row["outcome"] for row in run.act_post_rows] == ["failure"]
    assert not any("transient infrastructure" in line for line in run.logs)


def test_a_local_command_timeout_is_never_retried(tmp_path: Path) -> None:
    post = _ScriptedCall([_unposted_result(COMMAND_TIMEOUT_QUOTING_A_MARKER)])

    run = _post_consensus(tmp_path, post)

    assert run.error is not None
    assert len(post.calls) == 1
    assert run.sleeps == []


def test_a_local_command_timeout_past_the_context_bound_is_never_retried(tmp_path: Path) -> None:
    long_body = "the log says connection refused " + "x" * POSTING_ERROR_CONTEXT_MAX_CHARS
    timeout = f"Command '['gh', 'pr', 'review', '7', '--body', '{long_body}']' timed out after 60 seconds"
    post = _ScriptedCall([_unposted_result(timeout)])

    run = _post_consensus(tmp_path, post)

    assert run.error is not None
    assert len(post.calls) == 1
    assert run.sleeps == []
    assert [row["outcome"] for row in run.act_post_rows] == ["failure"]
    assert len(run.act_post_rows[0]["error_context"]) <= POSTING_ERROR_CONTEXT_MAX_CHARS


def test_a_logged_transient_detail_is_bounded() -> None:
    logs: list[str] = []
    detail = DNS_FAILURE + " " + "x" * 5000

    retry_transient_infra(lambda: detail, _same_text, logs.append, backoff_seconds=(0.0,), sleep_fn=lambda _: None)

    assert len(logs) == 2
    assert all(len(line) < 2200 for line in logs)


def test_the_approved_post_gate_runs_once_before_the_first_try(tmp_path: Path) -> None:
    events: list[str] = []

    def clean_head_probe(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        events.append("probe")
        return dict(CLEAN_HEAD)

    post = _ScriptedCall([RuntimeError(DNS_FAILURE), _unposted_result(DNS_FAILURE), POSTED_RESULT], events)

    run = _post_consensus(
        tmp_path,
        post,
        consensus_data={"approved": True, "base_branch": "main"},
        mergeability_probe=clean_head_probe,
    )

    assert run.error is None
    assert events == ["probe", "post", "post", "post"]
    assert [row["outcome"] for row in run.act_post_rows] == ["success"]
