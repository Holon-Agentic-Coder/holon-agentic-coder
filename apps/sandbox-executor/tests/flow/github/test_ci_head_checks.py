from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow.github import ci_head_checks

SHA = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"


def _jsonl(records: list[dict[str, Any]]) -> str:
    return "\n".join(json.dumps(record) for record in records)


def _check_run(
    name: str,
    run_id: int | None,
    *,
    status: str = "completed",
    conclusion: str | None = "success",
    suite_id: int = 100,
) -> dict[str, Any]:
    details_url = f"https://github.com/holon-test/example/actions/runs/{run_id}/job/1" if run_id is not None else None
    return {
        "id": suite_id * 10 + (run_id or 0),
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "head_sha": SHA,
        "details_url": details_url,
        "check_suite_id": suite_id,
    }


def _completed(argv: list[str], stdout: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=argv, returncode=returncode, stdout=stdout, stderr="")


def _install_gh_stub(
    monkeypatch: pytest.MonkeyPatch,
    *,
    check_runs: list[dict[str, Any]],
    check_suites: list[dict[str, Any]],
    workflow_runs: list[dict[str, Any]] | subprocess.CompletedProcess[str] | BaseException | None = None,
) -> list[list[str]]:
    invoked: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        invoked.append(list(argv))
        endpoint = next((arg for arg in argv if arg.startswith("repos/")), "")
        if endpoint.endswith("/check-runs"):
            return _completed(argv, _jsonl(check_runs))
        if endpoint.endswith("/check-suites"):
            return _completed(argv, _jsonl(check_suites))
        if f"actions/runs?head_sha={SHA}" in endpoint:
            if isinstance(workflow_runs, BaseException):
                raise workflow_runs
            if isinstance(workflow_runs, subprocess.CompletedProcess):
                return workflow_runs
            return _completed(argv, _jsonl(workflow_runs or []))
        return _completed(argv, returncode=1)

    monkeypatch.setattr(subprocess, "run", fake_run)
    return invoked


def test_excludes_pending_schedule_runs_when_push_checks_exist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    check_runs = [
        _check_run("unit", 1001, suite_id=10),
        _check_run("nightly-in-progress", 2001, status="in_progress", conclusion=None, suite_id=20),
        _check_run("nightly-queued", 2002, status="queued", conclusion=None, suite_id=21),
    ]
    check_suites = [
        {"id": 10, "status": "completed"},
        {"id": 20, "status": "in_progress"},
        {"id": 21, "status": "queued"},
    ]
    workflow_runs = [
        {"id": 1001, "event": "push"},
        {"id": 2001, "event": "schedule"},
        {"id": 2002, "event": "schedule"},
    ]
    invoked = _install_gh_stub(
        monkeypatch, check_runs=check_runs, check_suites=check_suites, workflow_runs=workflow_runs
    )

    checks = ci_head_checks.probe_head_checks(str(tmp_path), SHA)

    assert checks is not None
    assert [check["name"] for check in checks] == ["unit"]
    assert ci_head_checks.classify_head_checks(checks) == ci_head_checks.PASSED
    assert any(f"actions/runs?head_sha={SHA}" in " ".join(argv) for argv in invoked)


def test_excludes_cancelled_and_failed_schedule_runs_when_push_checks_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    check_runs = [
        _check_run("lint", 1001, suite_id=10),
        _check_run("nightly-cancelled", 2001, conclusion="cancelled", suite_id=20),
        _check_run("nightly-failed", 2002, conclusion="failure", suite_id=21),
    ]
    check_suites = [
        {"id": 10, "status": "completed"},
        {"id": 20, "status": "completed"},
        {"id": 21, "status": "completed"},
    ]
    workflow_runs = [
        {"id": 1001, "event": "push"},
        {"id": 2001, "event": "schedule"},
        {"id": 2002, "event": "schedule"},
    ]
    _install_gh_stub(monkeypatch, check_runs=check_runs, check_suites=check_suites, workflow_runs=workflow_runs)

    checks = ci_head_checks.probe_head_checks(str(tmp_path), SHA)

    assert checks is not None
    assert [check["name"] for check in checks] == ["lint"]
    assert ci_head_checks.classify_head_checks(checks) == ci_head_checks.PASSED


def test_excludes_schedule_runs_while_preserving_pull_request_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    check_runs = [
        _check_run("pr-unit", 3001, suite_id=30),
        _check_run("nightly", 2001, status="in_progress", conclusion=None, suite_id=20),
    ]
    check_suites = [
        {"id": 30, "status": "completed"},
        {"id": 20, "status": "in_progress"},
    ]
    workflow_runs = [
        {"id": 3001, "event": "pull_request"},
        {"id": 2001, "event": "schedule"},
    ]
    _install_gh_stub(monkeypatch, check_runs=check_runs, check_suites=check_suites, workflow_runs=workflow_runs)

    checks = ci_head_checks.probe_head_checks(str(tmp_path), SHA)

    assert checks is not None
    assert [check["name"] for check in checks] == ["pr-unit"]
    assert ci_head_checks.classify_head_checks(checks) == ci_head_checks.PASSED


def test_preserves_external_checks_without_details_url_alongside_push_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    check_runs = [
        _check_run("push-unit", 1001, suite_id=10),
        _check_run("nightly", 2001, conclusion="failure", suite_id=20),
        _check_run("external-lint", None, suite_id=30),
    ]
    check_suites = [
        {"id": 10, "status": "completed"},
        {"id": 20, "status": "completed"},
        {"id": 30, "status": "completed"},
    ]
    workflow_runs = [
        {"id": 1001, "event": "push"},
        {"id": 2001, "event": "schedule"},
    ]
    _install_gh_stub(monkeypatch, check_runs=check_runs, check_suites=check_suites, workflow_runs=workflow_runs)

    checks = ci_head_checks.probe_head_checks(str(tmp_path), SHA)

    assert checks is not None
    assert [check["name"] for check in checks] == ["external-lint", "push-unit"]
    assert ci_head_checks.classify_head_checks(checks) == ci_head_checks.PASSED


def test_keeps_all_checks_fail_closed_when_only_schedule_checks_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    check_runs = [
        _check_run("nightly-pending", 2001, status="in_progress", conclusion=None, suite_id=20),
        _check_run("nightly-failed", 2002, conclusion="failure", suite_id=21),
    ]
    check_suites = [
        {"id": 20, "status": "in_progress"},
        {"id": 21, "status": "completed"},
    ]
    workflow_runs = [
        {"id": 2001, "event": "schedule"},
        {"id": 2002, "event": "schedule"},
    ]
    _install_gh_stub(monkeypatch, check_runs=check_runs, check_suites=check_suites, workflow_runs=workflow_runs)

    checks = ci_head_checks.probe_head_checks(str(tmp_path), SHA)

    assert checks is not None
    assert [check["name"] for check in checks] == ["nightly-failed", "nightly-pending"]
    assert ci_head_checks.classify_head_checks(checks) == ci_head_checks.FAILED


@pytest.mark.parametrize(
    "workflow_runs_failure",
    [
        _completed(["gh"], returncode=1),
        OSError("gh unavailable"),
        subprocess.TimeoutExpired(["gh"], 30.0),
        _completed(["gh"], stdout="{not-valid-json"),
        _completed(["gh"], stdout="[1, 2, 3]"),
    ],
    ids=["nonzero-exit", "os-error", "timeout", "malformed-json", "non-mapping-json"],
)
def test_keeps_all_checks_fail_closed_when_actions_runs_lookup_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    workflow_runs_failure: subprocess.CompletedProcess[str] | BaseException,
) -> None:
    check_runs = [
        _check_run("push-unit", 1001, suite_id=10),
        _check_run("nightly-pending", 2001, status="in_progress", conclusion=None, suite_id=20),
    ]
    check_suites = [
        {"id": 10, "status": "completed"},
        {"id": 20, "status": "in_progress"},
    ]
    _install_gh_stub(monkeypatch, check_runs=check_runs, check_suites=check_suites, workflow_runs=workflow_runs_failure)

    checks = ci_head_checks.probe_head_checks(str(tmp_path), SHA)

    assert checks is not None
    assert [check["name"] for check in checks] == ["nightly-pending", "push-unit"]
    assert ci_head_checks.classify_head_checks(checks) == ci_head_checks.PENDING


def test_skips_actions_runs_lookup_when_no_check_has_run_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    check_runs = [_check_run("external-unit", None, suite_id=10)]
    check_suites = [{"id": 10, "status": "completed"}]
    invoked = _install_gh_stub(monkeypatch, check_runs=check_runs, check_suites=check_suites)

    checks = ci_head_checks.probe_head_checks(str(tmp_path), SHA)

    assert checks is not None
    assert [check["name"] for check in checks] == ["external-unit"]
    assert len(invoked) == 2
    assert all("actions/runs" not in " ".join(argv) for argv in invoked)


def _event_tagging_check_runs() -> list[dict[str, Any]]:
    return [
        _check_run("queue-unit", 1001, suite_id=10),
        _check_run("push-unit", 1002, status="in_progress", conclusion=None, suite_id=20),
        _check_run("unknown-run", 1003, suite_id=30),
        _check_run("external-lint", None, suite_id=40),
    ]


_EVENT_TAGGING_SUITES = [
    {"id": 10, "status": "completed"},
    {"id": 20, "status": "in_progress"},
    {"id": 30, "status": "completed"},
    {"id": 40, "status": "completed"},
]


def test_tags_each_check_with_its_workflow_run_event_without_another_gh_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workflow_runs = [{"id": 1001, "event": "merge_group"}, {"id": 1002, "event": "push"}]
    invoked = _install_gh_stub(
        monkeypatch,
        check_runs=_event_tagging_check_runs(),
        check_suites=_EVENT_TAGGING_SUITES,
        workflow_runs=workflow_runs,
    )

    checks = ci_head_checks.probe_head_checks(str(tmp_path), SHA)

    assert checks is not None
    assert {check["name"]: check["event"] for check in checks} == {
        "queue-unit": "merge_group",
        "push-unit": "push",
        "unknown-run": "",
        "external-lint": "",
    }
    assert len(invoked) == 3


def test_tags_every_check_with_an_empty_event_when_actions_runs_lookup_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_gh_stub(
        monkeypatch,
        check_runs=_event_tagging_check_runs(),
        check_suites=_EVENT_TAGGING_SUITES,
        workflow_runs=_completed(["gh"], returncode=1),
    )

    checks = ci_head_checks.probe_head_checks(str(tmp_path), SHA)

    assert checks is not None
    assert {check["event"] for check in checks} == {""}
    assert len(checks) == 4


def test_synthesizes_failed_check_for_zero_check_run_startup_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workflow_runs = [
        {
            "id": 4001,
            "name": "CI",
            "event": "push",
            "status": "completed",
            "conclusion": "startup_failure",
            "html_url": "https://github.com/holon-test/example/actions/runs/4001",
        },
        {
            "id": 4002,
            "name": "",
            "event": "pull_request",
            "status": "completed",
            "conclusion": "startup_failure",
            "html_url": "https://github.com/holon-test/example/actions/runs/4002",
        },
    ]
    invoked = _install_gh_stub(monkeypatch, check_runs=[], check_suites=[], workflow_runs=workflow_runs)

    checks = ci_head_checks.probe_head_checks(str(tmp_path), SHA)

    assert checks == [
        {
            "check_run_id": 0,
            "name": "workflow-run-4002",
            "status": "completed",
            "conclusion": "startup_failure",
            "head_sha": SHA,
            "check_suite_id": 0,
            "suite_status": "completed",
            "run_id": "4002",
        },
        {
            "check_run_id": 0,
            "name": "CI",
            "status": "completed",
            "conclusion": "startup_failure",
            "head_sha": SHA,
            "check_suite_id": 0,
            "suite_status": "completed",
            "run_id": "4001",
        },
    ]
    assert ci_head_checks.classify_head_checks(checks) == ci_head_checks.FAILED
    assert any(f"actions/runs?head_sha={SHA}" in " ".join(argv) for argv in invoked)


def test_ignores_schedule_startup_failure_when_check_runs_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workflow_runs = [
        {
            "id": 5001,
            "name": "Nightly",
            "event": "schedule",
            "status": "completed",
            "conclusion": "startup_failure",
            "html_url": "https://github.com/holon-test/example/actions/runs/5001",
        },
    ]
    _install_gh_stub(monkeypatch, check_runs=[], check_suites=[], workflow_runs=workflow_runs)

    checks = ci_head_checks.probe_head_checks(str(tmp_path), SHA)

    assert checks == []
    assert ci_head_checks.classify_head_checks(checks) == ci_head_checks.PENDING


def test_filters_schedule_and_non_startup_failure_runs_when_check_runs_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workflow_runs = [
        {
            "id": 6001,
            "name": "Nightly",
            "event": "schedule",
            "status": "completed",
            "conclusion": "startup_failure",
            "html_url": "https://github.com/holon-test/example/actions/runs/6001",
        },
        {
            "id": 6002,
            "name": "PR Gate",
            "event": "pull_request",
            "status": "completed",
            "conclusion": "startup_failure",
            "html_url": "https://github.com/holon-test/example/actions/runs/6002",
        },
        {
            "id": 6003,
            "name": "Docs",
            "event": "pull_request",
            "status": "in_progress",
            "conclusion": None,
            "html_url": "https://github.com/holon-test/example/actions/runs/6003",
        },
    ]
    _install_gh_stub(monkeypatch, check_runs=[], check_suites=[], workflow_runs=workflow_runs)

    checks = ci_head_checks.probe_head_checks(str(tmp_path), SHA)

    assert checks is not None
    assert [check["name"] for check in checks] == ["PR Gate"]
    assert [check["run_id"] for check in checks] == ["6002"]
    assert ci_head_checks.classify_head_checks(checks) == ci_head_checks.FAILED


@pytest.mark.parametrize(
    "workflow_runs_failure",
    [
        _completed(["gh"], returncode=1),
        OSError("gh unavailable"),
        subprocess.TimeoutExpired(["gh"], 30.0),
        _completed(["gh"], stdout="{not-valid-json"),
        _completed(["gh"], stdout="[1, 2, 3]"),
    ],
    ids=["nonzero-exit", "os-error", "timeout", "malformed-json", "non-mapping-json"],
)
def test_empty_check_runs_fail_safely_when_actions_runs_lookup_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    workflow_runs_failure: subprocess.CompletedProcess[str] | BaseException,
) -> None:
    _install_gh_stub(monkeypatch, check_runs=[], check_suites=[], workflow_runs=workflow_runs_failure)

    checks = ci_head_checks.probe_head_checks(str(tmp_path), SHA)

    assert checks == []
    assert ci_head_checks.classify_head_checks(checks) == ci_head_checks.PENDING


CAPACITY_CHECK = {"name": "unit", "run_id": "900"}
RUN_VIEW_ARGV = ["gh", "run", "view", "900", "--json", "jobs"]
PROXY_ENV = {"HTTPS_PROXY": "http://proxy.invalid:3128"}

RunViewAnswer = list[Any] | subprocess.CompletedProcess[str] | BaseException


def _job(name: str, *step_conclusions: str | None) -> dict[str, Any]:
    return {"name": name, "steps": [{"name": "step", "conclusion": conclusion} for conclusion in step_conclusions]}


def _install_run_view_stub(monkeypatch: pytest.MonkeyPatch, run_view: RunViewAnswer) -> list[list[str]]:
    invoked: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        invoked.append(list(argv))
        if isinstance(run_view, BaseException):
            raise run_view
        if isinstance(run_view, subprocess.CompletedProcess):
            return run_view
        return _completed(argv, json.dumps({"jobs": run_view}))

    monkeypatch.setattr(subprocess, "run", fake_run)
    return invoked


@dataclass
class RecordedAdapter:
    repo_dir: str
    proxy_env: dict[str, str] | None
    rerun_run_ids: list[str] = field(default_factory=list)

    def rerun_run(self, run_id: str) -> bool:
        self.rerun_run_ids.append(run_id)
        return True


@pytest.fixture
def rerunner_requests(monkeypatch: pytest.MonkeyPatch) -> list[RecordedAdapter]:
    adapters: list[RecordedAdapter] = []

    def record_adapter(repo_dir: str, proxy_env: dict[str, str] | None = None) -> RecordedAdapter:
        adapters.append(RecordedAdapter(repo_dir, proxy_env))
        return adapters[-1]

    monkeypatch.setattr(ci_head_checks, "GitHubAdapter", record_adapter)
    return adapters


@pytest.mark.usefixtures("rerunner_requests")
@pytest.mark.parametrize(
    "jobs",
    [
        [_job("unit")],
        [_job("unit", "cancelled", "skipped", None)],
        [{"name": "unit"}],
        [{"name": "unit", "steps": None}],
    ],
    ids=["empty-steps", "no-step-concluded", "no-steps-key", "null-steps"],
)
def test_capacity_rerun_sees_no_step_ran(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, jobs: list[Any]) -> None:
    _install_run_view_stub(monkeypatch, [_job("hygiene", "success"), *jobs])

    assert ci_head_checks.capacity_rerun(str(tmp_path)).no_step_ran(CAPACITY_CHECK) is True


@pytest.mark.usefixtures("rerunner_requests")
@pytest.mark.parametrize("conclusion", ["success", "failure", "SUCCESS"])
def test_capacity_rerun_sees_a_step_that_ran(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, conclusion: str) -> None:
    _install_run_view_stub(monkeypatch, [_job("unit", conclusion, "cancelled")])

    assert ci_head_checks.capacity_rerun(str(tmp_path)).no_step_ran(CAPACITY_CHECK) is False


@pytest.mark.usefixtures("rerunner_requests")
@pytest.mark.parametrize("jobs", [[_job("hygiene"), _job("macos")], []], ids=["other-jobs-only", "no-jobs"])
def test_capacity_rerun_never_assumes_a_missing_job_is_a_capacity_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, jobs: list[Any]
) -> None:
    _install_run_view_stub(monkeypatch, jobs)

    assert ci_head_checks.capacity_rerun(str(tmp_path)).no_step_ran(CAPACITY_CHECK) is False


@pytest.mark.usefixtures("rerunner_requests")
@pytest.mark.parametrize(
    "run_view",
    [
        _completed(["gh"], stdout="{not-valid-json"),
        _completed(["gh"], stdout=json.dumps({"jobs": [_job("unit")]}), returncode=1),
        subprocess.TimeoutExpired(["gh"], 30.0),
        OSError("gh unavailable"),
        _completed(["gh"], stdout="[1, 2, 3]"),
        _completed(["gh"], stdout='{"jobs": null}'),
        _completed(["gh"], stdout=""),
        ["unit", 7],
        [{"name": "unit", "steps": 7}],
        [{"name": "unit", "steps": ["cancelled"]}],
    ],
    ids=[
        "malformed-json",
        "nonzero-exit",
        "timeout",
        "os-error",
        "json-list",
        "null-jobs",
        "empty-output",
        "non-mapping-jobs",
        "non-list-steps",
        "non-mapping-steps",
    ],
)
def test_capacity_rerun_never_assumes_unreadable_jobs_are_a_capacity_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_view: RunViewAnswer
) -> None:
    _install_run_view_stub(monkeypatch, run_view)

    assert ci_head_checks.capacity_rerun(str(tmp_path)).no_step_ran(CAPACITY_CHECK) is False


@pytest.mark.usefixtures("rerunner_requests")
def test_capacity_rerun_sees_a_step_that_ran_in_one_of_two_jobs_with_the_check_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_run_view_stub(monkeypatch, [_job("unit"), _job("unit", "success")])

    assert ci_head_checks.capacity_rerun(str(tmp_path)).no_step_ran(CAPACITY_CHECK) is False


@pytest.mark.usefixtures("rerunner_requests")
@pytest.mark.parametrize("check", [{"name": "unit"}, {"name": "unit", "run_id": None}], ids=["no-key", "null"])
def test_capacity_rerun_never_looks_up_a_check_without_run_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, check: dict[str, Any]
) -> None:
    invoked = _install_run_view_stub(monkeypatch, [_job("unit")])

    assert ci_head_checks.capacity_rerun(str(tmp_path)).no_step_ran(check) is False
    assert invoked == []


@pytest.mark.usefixtures("rerunner_requests")
def test_capacity_rerun_reads_the_jobs_with_one_read_only_gh_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    invoked = _install_run_view_stub(monkeypatch, [_job("unit")])

    ci_head_checks.capacity_rerun(str(tmp_path)).no_step_ran(CAPACITY_CHECK)

    assert invoked == [RUN_VIEW_ARGV]
    assert all("rerun" not in argv for argv in invoked)


def test_capacity_rerun_dispatches_through_the_github_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rerunner_requests: list[RecordedAdapter]
) -> None:
    invoked = _install_run_view_stub(monkeypatch, [_job("unit")])

    capacity = ci_head_checks.capacity_rerun(str(tmp_path), PROXY_ENV)

    assert [(adapter.repo_dir, adapter.proxy_env) for adapter in rerunner_requests] == [(str(tmp_path), PROXY_ENV)]
    assert invoked == []
    assert capacity.rerun("900") is True
    assert rerunner_requests[0].rerun_run_ids == ["900"]
