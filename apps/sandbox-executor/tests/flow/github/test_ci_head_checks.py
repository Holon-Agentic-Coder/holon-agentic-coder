from __future__ import annotations

import json
import subprocess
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

    monkeypatch.setattr(ci_head_checks.subprocess, "run", fake_run)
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
