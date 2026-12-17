from __future__ import annotations

import json
import urllib.request
from collections.abc import Callable
from pathlib import Path

import pytest

from scripts import ci_capacity_rerun as capacity_rerun
from scripts.ci_bookkeeping_api import GateClient
from scripts.ci_capacity_rerun import (
    ALREADY_RERUN_RULE,
    CAPACITY_RERUN_RULE,
    NOT_MAIN_PUSH_RULE,
    NOTHING_FAILED_RULE,
    OTHER_FAILURE_RULE,
    decide_rerun,
    handle,
    is_macos_capacity_cancel,
    main,
    request_rerun,
    run_jobs,
)
from scripts.ci_timing_gate import API_ROOT

REPO = "acme/widgets"
TOKEN = "fake-token-for-the-capacity-rerun"
RUN_ID = 4242
WORKFLOWS = Path(__file__).resolve().parents[3] / ".github" / "workflows"
RERUN_WORKFLOW = WORKFLOWS / "main-capacity-rerun.yml"
CHECKOUT_LINE = "uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # why: v7"
# why: prettier 3.10.2 reformats the long if expression across lines, so the pin must match its canonical layout.
CONDITION = (
    "if:\n"
    "      ${{ github.event.workflow_run.event == 'push' "
    "&& github.event.workflow_run.run_attempt == 1 &&\n"
    "      github.event.workflow_run.conclusion != 'success' }}"
)
CANCELLED_JOB = {
    "name": "build (macos-latest)",
    "conclusion": "cancelled",
    "labels": ["macos-latest"],
    "runner_name": None,
    "steps": None,
}
OPENER = Callable[[urllib.request.Request], bytes]


def _run(**overrides: object) -> dict[str, object]:
    run: dict[str, object] = {"id": RUN_ID, "event": "push", "head_branch": "main", "run_attempt": 1}
    return {**run, **overrides}


def _capacity_cancel(**overrides: object) -> dict[str, object]:
    return {**CANCELLED_JOB, **overrides}


def _ran_job(name: str, conclusion: str) -> dict[str, object]:
    return {
        "name": name,
        "conclusion": conclusion,
        "labels": ["ubuntu-latest"],
        "runner_name": "runner-1",
        "steps": [{"name": "Run make"}],
    }


def _recording_opener(answer: bytes, requests: list[urllib.request.Request]) -> OPENER:
    def opener(request: urllib.request.Request) -> bytes:
        requests.append(request)
        return answer

    return opener


def _refusing_opener(request: urllib.request.Request) -> bytes:
    raise AssertionError(f"the rerun decision asked the network for {request.full_url}")


def jobs_answer(jobs: list[dict[str, object]]) -> bytes:
    return json.dumps({"total_count": len(jobs), "jobs": jobs}).encode("utf-8")


@pytest.mark.parametrize(
    ("overrides", "cancelled"),
    [
        ({}, True),
        ({"runner_name": "", "steps": []}, True),
        ({"runner_name": "runner-1"}, False),
        ({"steps": [{"name": "Set up job"}]}, False),
        ({"conclusion": "failure"}, False),
        ({"conclusion": "success"}, False),
        ({"labels": ["ubuntu-latest"]}, False),
        ({"labels": []}, False),
    ],
    ids=[
        "null-fields",
        "empty-fields",
        "runner-assigned",
        "step-ran",
        "failed",
        "succeeded",
        "linux-label",
        "no-label",
    ],
)
def test_only_a_cancelled_macos_job_with_no_runner_and_no_step_is_a_capacity_cancel(
    overrides: dict[str, object], cancelled: bool
) -> None:
    assert is_macos_capacity_cancel(_capacity_cancel(**overrides)) is cancelled


@pytest.mark.parametrize(
    ("overrides", "rule"),
    [
        ({"event": "pull_request"}, NOT_MAIN_PUSH_RULE),
        ({"head_branch": "release"}, NOT_MAIN_PUSH_RULE),
        ({"run_attempt": 2}, ALREADY_RERUN_RULE),
    ],
    ids=["not-a-push", "not-main", "second-attempt"],
)
def test_decide_rerun_refuses_a_run_that_is_not_a_first_attempt_main_push(
    overrides: dict[str, object], rule: str
) -> None:
    decision = decide_rerun(_run(**overrides), [_capacity_cancel()])
    assert decision.rerun is False
    assert decision.rule == rule


def test_the_already_rerun_rule_names_the_attempt() -> None:
    assert "2" in decide_rerun(_run(run_attempt=2), [_capacity_cancel()]).detail


def test_decide_rerun_leaves_a_green_main_push_run_alone() -> None:
    decision = decide_rerun(_run(), [_ran_job("build (ubuntu-latest)", "success"), _ran_job("unit", "skipped")])
    assert decision.rerun is False
    assert decision.rule == NOTHING_FAILED_RULE


def test_decide_rerun_blocks_a_rerun_when_a_real_failure_sits_beside_the_cancel() -> None:
    jobs = [_capacity_cancel(), _ran_job("build (ubuntu-latest)", "failure")]
    decision = decide_rerun(_run(), jobs)
    assert decision.rerun is False
    assert decision.rule == OTHER_FAILURE_RULE
    assert "build (ubuntu-latest)" in decision.detail


def test_decide_rerun_repeats_a_first_attempt_push_whose_only_failure_is_a_capacity_cancel() -> None:
    decision = decide_rerun(_run(), [_capacity_cancel(), _ran_job("build (ubuntu-latest)", "success")])
    assert decision.rerun is True
    assert decision.rule == CAPACITY_RERUN_RULE
    assert "build (macos-latest)" in decision.detail


def test_request_rerun_posts_the_failed_jobs_endpoint_with_the_bearer_header() -> None:
    requests: list[urllib.request.Request] = []
    request_rerun(GateClient(REPO, TOKEN, _recording_opener(b"{}", requests)), RUN_ID)
    (request,) = requests
    assert request.full_url == f"{API_ROOT}/repos/{REPO}/actions/runs/{RUN_ID}/rerun-failed-jobs"
    assert request.get_method() == "POST"
    headers = {name.lower(): value for name, value in request.header_items()}
    assert headers["authorization"] == f"Bearer {TOKEN}"


def test_run_jobs_refuses_an_answer_without_a_job_list() -> None:
    client = GateClient(REPO, TOKEN, _recording_opener(b'{"foo": 1}', []))
    with pytest.raises(ValueError, match="the jobs answer has no job list"):
        run_jobs(client, RUN_ID)


def test_run_jobs_asks_for_a_full_page_so_a_long_job_list_is_never_truncated() -> None:
    requests: list[urllib.request.Request] = []
    client = GateClient(REPO, TOKEN, _recording_opener(jobs_answer([]), requests))
    assert run_jobs(client, RUN_ID) == []
    (request,) = requests
    assert request.full_url == f"{API_ROOT}/repos/{REPO}/actions/runs/{RUN_ID}/jobs?per_page=100"


def test_handle_refuses_an_event_without_a_workflow_run() -> None:
    decision = handle({"action": "completed"}, REPO, TOKEN, _refusing_opener)
    assert decision.rerun is False
    assert decision.rule == NOT_MAIN_PUSH_RULE
    assert "workflow_run" in decision.detail


def test_main_reads_the_event_file_and_prints_the_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    event_file = tmp_path / "event.json"
    event_file.write_text(json.dumps({"workflow_run": _run()}), encoding="utf-8")
    requests: list[urllib.request.Request] = []
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event_file))
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    answer = jobs_answer([_capacity_cancel()])
    monkeypatch.setattr(capacity_rerun, "default_opener", _recording_opener(answer, requests))
    assert main() == 0
    printed = capsys.readouterr().out
    assert CAPACITY_RERUN_RULE in printed
    assert "rerun requested" in printed
    assert [request.get_method() for request in requests] == ["GET", "POST"]


def _rerun_workflow_text() -> str:
    return RERUN_WORKFLOW.read_text(encoding="utf-8")


def test_rerun_workflow_is_triggered_by_the_two_main_push_workflows() -> None:
    text = _rerun_workflow_text()
    assert "name: Main Capacity Rerun" in text
    assert "workflow_run:" in text
    assert 'workflows: ["Run Make", "Test - Unit"]' in text
    assert "types: [completed]" in text
    assert "branches: [main]" in text


def test_rerun_workflow_condition_covers_a_first_attempt_push_that_is_not_green() -> None:
    assert CONDITION in _rerun_workflow_text()


def test_rerun_workflow_permissions_are_exactly_actions_write_and_contents_read() -> None:
    assert "permissions:\n  actions: write\n  contents: read\n" in _rerun_workflow_text()


def test_rerun_workflow_job_runs_on_ubuntu_with_a_five_minute_timeout() -> None:
    text = _rerun_workflow_text()
    assert "runs-on: ubuntu-latest" in text
    assert "timeout-minutes: 5" in text


def test_rerun_workflow_checks_out_at_the_verified_pin() -> None:
    assert CHECKOUT_LINE in _rerun_workflow_text()


def test_rerun_workflow_runs_the_rerun_module_with_the_secrets_token() -> None:
    text = _rerun_workflow_text()
    assert "GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}" in text
    assert "run: python3 -m scripts.ci_capacity_rerun" in text


def test_rerun_workflow_never_writes_the_word_macos() -> None:
    assert "macos" not in _rerun_workflow_text().lower()


@pytest.mark.parametrize(("workflow", "name"), [("make.yml", "Run Make"), ("test-unit.yml", "Test - Unit")])
def test_each_named_workflow_carries_a_macos_leg(workflow: str, name: str) -> None:
    text = (WORKFLOWS / workflow).read_text(encoding="utf-8")
    assert f"name: {name}" in text
    assert "macos-latest" in text
