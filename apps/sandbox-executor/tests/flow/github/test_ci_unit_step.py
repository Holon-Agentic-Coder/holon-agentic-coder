from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple

import pytest
from sandbox_executor.cli.commands import _flow_terminal_acceptance as acceptance_mod
from sandbox_executor.cli.commands import _flow_terminal_gate_calibration as gate_calibration
from sandbox_executor.cli.commands._flow_terminal_gate import TerminalVerdict, evaluate_terminal_gate
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.ci import probe_ci_checks
from sandbox_executor.flow.github.ci_final_head import FinalHeadSeams, check_final_head_ci
from sandbox_executor.flow.github.ci_policy import summarise_ci_checks
from sandbox_executor.flow.github.ci_unit_step import (
    _UNIT_JOB_NAME,
    _UNIT_STEP_NAME,
    _unit_job_rule,
    _verify_unit_test_step,
)
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review import local_tests
from sandbox_executor.flow.review.ci_inspection import CiInspection, CiInspectionInputs, inspect_ci
from sandbox_executor.flow.review.head_test_evidence import TEST_SOURCE_RESOLVER_EVIDENCE, _LocalTestOutcome

from tests.cli.acceptance_record_support import judged, recording_judge
from tests.cli.test_flow_terminal_card_move import _make_context
from tests.cli.test_flow_terminal_gate import (
    CALIBRATION_PATH,
    EXECUTION_BRANCH,
    FakeClock,
    FakeGh,
    _report_recording_the_head,
    _view_payload,
)
from tests.cli.test_flow_terminal_gate import _gate as _faked_gate_seams
from tests.cli.test_flow_terminal_record import HeadFakeGh
from tests.cli.test_flow_terminal_record import _gate as _apply_gate
from tests.flow.test_review_pre_existing_gate import PASSING_CI_REJECTION
from tests.process_helpers import checked_git

RUN_URL_HEAD = "https://github.com/org/repo/actions/runs/9001/job/1"
RUN_URL_PREV = "https://github.com/org/repo/actions/runs/8001/job/2"
RUN_URL_FIRST_LABEL = "https://github.com/org/repo/actions/runs/8501/job/3"
ROUTES_FILE_NAME = "gh_routes.json"
CHECK_READS_FILE_NAME = "gh_pr_checks_reads"
TARGETED = (True, True)
FULL_SUITE = (False, False)
MIXED_MODES = [(True, False), (False, True)]
LINT_PASSED = {"name": "lint", "bucket": "pass", "state": "SUCCESS", "link": RUN_URL_HEAD}


def _install_fake_gh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, routes: dict[str, Any]) -> Path:
    bin_dir = tmp_path / "fake-gh-bin"
    bin_dir.mkdir(exist_ok=True)
    routes_file = tmp_path / ROUTES_FILE_NAME
    routes_file.write_text(json.dumps(routes), encoding="utf-8")
    reads_file = tmp_path / CHECK_READS_FILE_NAME
    gh_script = bin_dir / "gh"
    gh_script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        f"routes = json.loads(open({str(routes_file)!r}, encoding='utf-8').read())\n"
        f"reads_file = {str(reads_file)!r}\n"
        "argv = sys.argv[1:]\n"
        "if argv[:2] == ['pr', 'checks']:\n"
        "    resp = routes.get('pr_checks', {'code': 0, 'out': '[]'})\n"
        "    if isinstance(resp, list):\n"
        "        seen = int(open(reads_file).read()) if os.path.exists(reads_file) else 0\n"
        "        open(reads_file, 'w').write(str(seen + 1))\n"
        "        resp = resp[min(seen, len(resp) - 1)]\n"
        "elif argv[:1] == ['pr']:\n"
        "    resp = routes.get(f'pr_{argv[1]}', {'code': 1, 'out': ''})\n"
        "elif argv[:2] == ['run', 'view']:\n"
        "    resp = routes.get('run_view', {}).get(argv[2], {'code': 1, 'out': ''})\n"
        "elif argv[:1] == ['api']:\n"
        "    endpoint = next((a for a in argv[1:] if 'commits/' in a), '')\n"
        "    sha = endpoint.split('commits/', 1)[1].split('/', 1)[0] if 'commits/' in endpoint else ''\n"
        "    resp = routes.get('commit_checks', {}).get(sha, {'code': 0, 'out': ''})\n"
        "else:\n"
        "    resp = {'code': 1, 'out': ''}\n"
        "sys.stdout.write(resp.get('out', ''))\n"
        "sys.stderr.write(resp.get('err', ''))\n"
        "sys.exit(int(resp.get('code', 0)))\n",
        encoding="utf-8",
    )
    gh_script.chmod(gh_script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setenv("PATH", str(bin_dir), prepend=os.pathsep)
    return gh_script


def _init_repo(tmp_path: Path, second_file: str) -> tuple[Path, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    checked_git(repo, "init", "-q", "-b", "main")
    checked_git(repo, "config", "user.email", "t@example.com")
    checked_git(repo, "config", "user.name", "T")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    checked_git(repo, "add", "-A")
    checked_git(repo, "commit", "-qm", "code commit")
    first_sha = checked_git(repo, "rev-parse", "HEAD")
    target = repo / second_file
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("updated\n", encoding="utf-8")
    checked_git(repo, "add", "-A")
    checked_git(repo, "commit", "-qm", "second commit")
    head_sha = checked_git(repo, "rev-parse", "HEAD")
    return repo, first_sha, head_sha


def _jobs_payload(step_conclusion: str) -> str:
    return json.dumps(
        {
            "jobs": [
                {
                    "name": _UNIT_JOB_NAME,
                    "steps": [
                        {"name": "Checkout", "conclusion": "success"},
                        {"name": _UNIT_STEP_NAME, "conclusion": step_conclusion},
                    ],
                }
            ]
        }
    )


def _head_run_routes(checks: list[dict[str, Any]], step_conclusion: str) -> dict[str, Any]:
    return {
        "pr_checks": {"code": 0, "out": json.dumps(checks)},
        "run_view": {"9001": {"code": 0, "out": _jobs_payload(step_conclusion)}},
    }


def _commit_check_runs_line(sha: str, run_url: str, conclusion: str = "success", suite_id: int = 1) -> str:
    return json.dumps(
        {
            "id": 100 + suite_id,
            "check_suite_id": suite_id,
            "name": _UNIT_JOB_NAME,
            "status": "completed",
            "conclusion": conclusion,
            "head_sha": sha,
            "details_url": run_url,
            "completed_at": "2026-12-26T12:00:00Z",
        }
    )


class _EmptyLocalTestGate:
    def needs_ci_registration(self) -> bool:
        return False

    def evidence(self, ci_status: dict[str, Any], *, dry_run: bool = False) -> tuple[float | None, bool]:
        return None, False


class _PassedLocalTestGate(_EmptyLocalTestGate):
    def evidence(self, ci_status: dict[str, Any], *, dry_run: bool = False) -> tuple[float | None, bool]:
        return 1.0, False


@dataclass
class _GateDoubles:
    clock: FakeClock = field(default_factory=FakeClock)
    test_gate: Any = field(default_factory=_EmptyLocalTestGate)
    registration_timeout: float = 0.0
    draft: bool = False
    pending_budget: float = 0.0
    is_dirty: bool = False


class _GateOutcomes(NamedTuple):
    inspection: CiInspection
    final_head: dict[str, Any]
    terminal: TerminalVerdict


def _flow_context(repo: Path, head_sha: str, targeted: tuple[bool, bool] = TARGETED) -> FlowContext:
    execute_targeted, review_targeted = targeted
    context = FlowContext(
        target_worktree=str(repo),
        token_reduce=False,
        targeted_execute_tests=execute_targeted,
        targeted_review_tests=review_targeted,
    )
    context.review_state["decision"] = {"head": head_sha}
    return context


def _run_review_inspection(
    repo: Path,
    head_sha: str,
    adapter: GitHubAdapter,
    context: FlowContext | None = None,
    doubles: _GateDoubles | None = None,
) -> CiInspection:
    doubles = doubles or _GateDoubles()
    inputs = CiInspectionInputs(
        repo_dir=str(repo),
        review_target="42",
        proxy_env={},
        github=adapter,
        test_gate=doubles.test_gate,
        ci_policy=CiWaitPolicy(doubles.pending_budget, clock=doubles.clock, sleep=doubles.clock.sleep),
        probe_ci=lambda: probe_ci_checks(str(repo), "42", github=adapter),
        wait_registration=lambda *_a, **_k: None,
        pr_allowed=True,
        ci_registration_timeout=doubles.registration_timeout,
        ci_poll_interval=15.0,
        clock=doubles.clock,
        sleep=doubles.clock.sleep,
        is_dirty=doubles.is_dirty,
    )
    return inspect_ci(inputs, context or _flow_context(repo, head_sha))


def _run_final_head(
    repo: Path,
    head_sha: str,
    adapter: GitHubAdapter,
    context: FlowContext | None = None,
    doubles: _GateDoubles | None = None,
) -> dict[str, Any]:
    doubles = doubles or _GateDoubles()
    seams = FinalHeadSeams(
        github=adapter,
        policy=CiWaitPolicy(doubles.pending_budget, clock=doubles.clock, sleep=doubles.clock.sleep),
        pushed_head=lambda: head_sha,
        pr_head=lambda: head_sha,
        registration_timeout=doubles.registration_timeout,
    )
    return check_final_head_ci(context or _flow_context(repo, head_sha), str(repo), "42", seams=seams)


def _answer_pull_request_view(repo: Path, head_sha: str, *, draft: bool) -> None:
    routes_file = repo.parent / ROUTES_FILE_NAME
    routes = json.loads(routes_file.read_text(encoding="utf-8"))
    routes["pr_view"] = {"code": 0, "out": _view_payload(headRefOid=head_sha, isDraft=draft)}
    routes["pr_diff"] = {"code": 0, "out": f"{CALIBRATION_PATH}\n"}
    routes_file.write_text(json.dumps(routes), encoding="utf-8")


def _run_terminal_gate_ci(
    repo: Path,
    head_sha: str,
    adapter: GitHubAdapter,
    context: FlowContext | None = None,
    doubles: _GateDoubles | None = None,
) -> TerminalVerdict:
    doubles = doubles or _GateDoubles()
    _answer_pull_request_view(repo, head_sha, draft=doubles.draft)
    rule = _unit_job_rule(context or _flow_context(repo, head_sha))
    faked = _faked_gate_seams(FakeGh(), doubles.clock, wait=doubles.pending_budget)
    return evaluate_terminal_gate(replace(faked, adapter=adapter, unit_job_rule=rule), EXECUTION_BRANCH, 42)


def _run_three_gates(
    repo: Path, head_sha: str, context: FlowContext, doubles: _GateDoubles | None = None
) -> _GateOutcomes:
    adapter = GitHubAdapter(str(repo))
    check_reads = repo.parent / CHECK_READS_FILE_NAME
    check_reads.unlink(missing_ok=True)
    inspection = _run_review_inspection(repo, head_sha, adapter, context, doubles)
    check_reads.unlink(missing_ok=True)
    final_head = _run_final_head(repo, head_sha, adapter, context, doubles)
    check_reads.unlink(missing_ok=True)
    return _GateOutcomes(inspection, final_head, _run_terminal_gate_ci(repo, head_sha, adapter, context, doubles))


def _assert_no_gate_goes_on(outcomes: _GateOutcomes) -> None:
    assert outcomes.inspection.ci_green is not True
    assert outcomes.inspection.ci_status["all_passed"] is False
    assert outcomes.final_head["state"] != "success"
    assert outcomes.terminal.ready is False
    assert outcomes.terminal.awaits_independent_check is False


def _assert_every_gate_goes_on(outcomes: _GateOutcomes) -> None:
    assert outcomes.inspection.tests_not_measured is False
    assert outcomes.inspection.ci_green is True
    assert outcomes.final_head["state"] == "success"
    assert outcomes.terminal.ready is True


def test_every_check_skipped_is_not_passed_and_halts_all_gates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _first, head = _init_repo(tmp_path, "plans/report.md")
    skipped_checks = [
        {"name": "lint", "bucket": "skipping", "state": "SKIPPED", "link": RUN_URL_HEAD},
        {"name": _UNIT_JOB_NAME, "bucket": "skipping", "state": "SKIPPED", "link": RUN_URL_HEAD},
    ]
    _install_fake_gh(tmp_path, monkeypatch, {"pr_checks": {"code": 0, "out": json.dumps(skipped_checks)}})
    adapter = GitHubAdapter(str(repo))

    summary = summarise_ci_checks(skipped_checks)
    assert summary["all_passed"] is False

    inspection = _run_review_inspection(repo, head, adapter)
    assert inspection.tests_not_measured is True
    assert inspection.ci_status["all_passed"] is False
    assert inspection.ci_green is None

    final_head = _run_final_head(repo, head, adapter)
    assert final_head["state"] == "unknown"

    terminal = _run_terminal_gate_ci(repo, head, adapter)
    assert terminal.ready is False
    assert terminal.reason == "checks_not_measured"


def test_unit_job_with_passing_unit_step_passes_all_gates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _first, head = _init_repo(tmp_path, "plans/report.md")
    checks = [{"name": _UNIT_JOB_NAME, "bucket": "pass", "state": "SUCCESS", "link": RUN_URL_HEAD}]
    _install_fake_gh(tmp_path, monkeypatch, _head_run_routes(checks, "success"))
    adapter = GitHubAdapter(str(repo))

    inspection = _run_review_inspection(repo, head, adapter)
    assert inspection.tests_not_measured is False
    assert inspection.ci_status["all_passed"] is True
    assert inspection.ci_green is True

    final_head = _run_final_head(repo, head, adapter)
    assert final_head["state"] == "success"

    terminal = _run_terminal_gate_ci(repo, head, adapter)
    assert terminal.ready is True


def test_skipped_unit_step_without_earlier_passing_head_is_not_measured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _first, head = _init_repo(tmp_path, "plans/report.md")
    checks = [{"name": _UNIT_JOB_NAME, "bucket": "pass", "state": "SUCCESS", "link": RUN_URL_HEAD}]
    _install_fake_gh(tmp_path, monkeypatch, _head_run_routes(checks, "skipped"))
    adapter = GitHubAdapter(str(repo))

    inspection = _run_review_inspection(repo, head, adapter)
    assert inspection.tests_not_measured is True
    assert inspection.ci_status["all_passed"] is False
    assert inspection.ci_green is None

    final_head = _run_final_head(repo, head, adapter)
    assert final_head["state"] == "unknown"

    terminal = _run_terminal_gate_ci(repo, head, adapter)
    assert terminal.ready is False
    assert terminal.reason == "checks_not_measured"


def test_skipped_unit_step_with_bookkeeping_only_ancestor_passing_approves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, first, head = _init_repo(tmp_path, "executions/E-1.md")
    checks = [{"name": _UNIT_JOB_NAME, "bucket": "pass", "state": "SUCCESS", "link": RUN_URL_HEAD}]
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "pr_checks": {"code": 0, "out": json.dumps(checks)},
            "run_view": {
                "9001": {"code": 0, "out": _jobs_payload("skipped")},
                "8001": {"code": 0, "out": _jobs_payload("success")},
            },
            "commit_checks": {first: {"code": 0, "out": _commit_check_runs_line(first, RUN_URL_PREV)}},
        },
    )
    adapter = GitHubAdapter(str(repo))

    inspection = _run_review_inspection(repo, head, adapter)
    assert inspection.tests_not_measured is False
    assert inspection.ci_status["all_passed"] is True
    assert inspection.ci_green is True

    final_head = _run_final_head(repo, head, adapter)
    assert final_head["state"] == "success"

    terminal = _run_terminal_gate_ci(repo, head, adapter)
    assert terminal.ready is True


def test_skipped_unit_step_with_code_change_since_earlier_head_is_not_measured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, first, head = _init_repo(tmp_path, "src/other.py")
    checks = [{"name": _UNIT_JOB_NAME, "bucket": "pass", "state": "SUCCESS", "link": RUN_URL_HEAD}]
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "pr_checks": {"code": 0, "out": json.dumps(checks)},
            "run_view": {
                "9001": {"code": 0, "out": _jobs_payload("skipped")},
                "8001": {"code": 0, "out": _jobs_payload("success")},
            },
            "commit_checks": {first: {"code": 0, "out": _commit_check_runs_line(first, RUN_URL_PREV)}},
        },
    )
    adapter = GitHubAdapter(str(repo))

    inspection = _run_review_inspection(repo, head, adapter)
    assert inspection.tests_not_measured is True
    assert inspection.ci_status["all_passed"] is False

    final_head = _run_final_head(repo, head, adapter)
    assert final_head["state"] == "unknown"

    terminal = _run_terminal_gate_ci(repo, head, adapter)
    assert terminal.ready is False
    assert terminal.reason == "checks_not_measured"


def test_unreadable_job_steps_fail_closed_as_not_measured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _first, head = _init_repo(tmp_path, "plans/report.md")
    checks = [{"name": _UNIT_JOB_NAME, "bucket": "pass", "state": "SUCCESS", "link": RUN_URL_HEAD}]
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "pr_checks": {"code": 0, "out": json.dumps(checks)},
            "run_view": {"9001": {"code": 1, "out": "", "err": "HTTP 500"}},
        },
    )
    adapter = GitHubAdapter(str(repo))

    ci_status = summarise_ci_checks(checks)
    passed, reason = _verify_unit_test_step(ci_status, str(repo), head, adapter, require_unit_job=True)
    assert passed is False
    assert "could not be read" in reason
    assert ci_status["measured"] is False
    assert ci_status["all_passed"] is False


def test_head_without_unit_job_halts_review_when_local_selection_is_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _first, head = _init_repo(tmp_path, "docs/guide.md")
    checks = [{"name": "lint", "bucket": "pass", "state": "SUCCESS", "link": RUN_URL_HEAD}]
    _install_fake_gh(tmp_path, monkeypatch, {"pr_checks": {"code": 0, "out": json.dumps(checks)}})
    adapter = GitHubAdapter(str(repo))

    inspection = _run_review_inspection(repo, head, adapter)
    assert inspection.tests_not_measured is True
    assert inspection.ci_status["all_passed"] is False
    assert inspection.ci_green is None

    final_head = _run_final_head(repo, head, adapter)
    assert final_head["state"] == "unknown"
    assert f"{_UNIT_JOB_NAME} job is absent" in final_head["reason"]

    terminal = _run_terminal_gate_ci(repo, head, adapter)
    assert terminal.ready is False
    assert terminal.reason == "checks_not_measured"


@pytest.mark.parametrize(
    "bad_output",
    [
        '{"id": "not-a-number", "name": "unit (ubuntu-latest)", "conclusion": "success", "head_sha": "SHA"}\n',
        '{"id": 101, "name": "unit (ubuntu-latest)"\n',
        "[1, 2, 3]\n",
        "not json at all\n",
    ],
)
def test_malformed_or_unreadable_check_runs_fail_closed_without_raising(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_output: str
) -> None:
    repo, first, head = _init_repo(tmp_path, "executions/E-1.md")
    checks = [{"name": _UNIT_JOB_NAME, "bucket": "skipping", "state": "SKIPPED", "link": RUN_URL_HEAD}]
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "pr_checks": {"code": 0, "out": json.dumps(checks)},
            "commit_checks": {first: {"code": 0, "out": bad_output.replace("SHA", first)}},
        },
    )
    adapter = GitHubAdapter(str(repo))

    ci_status = summarise_ci_checks([{"name": "lint", "bucket": "pass", "state": "SUCCESS"}, *checks])
    passed, _reason = _verify_unit_test_step(ci_status, str(repo), head, adapter, require_unit_job=True)
    assert passed is False
    assert ci_status["measured"] is False
    assert ci_status["all_passed"] is False


def test_directory_git_cannot_read_fails_closed_without_raising(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _first, head = _init_repo(tmp_path, "executions/E-1.md")
    skipped_unit_job = [LINT_PASSED, {"name": _UNIT_JOB_NAME, "bucket": "skipping", "state": "SKIPPED"}]
    _install_fake_gh(tmp_path, monkeypatch, {})
    adapter = GitHubAdapter(str(repo))
    missing_dir = tmp_path / "removed-worktree"

    for checks in (skipped_unit_job, [LINT_PASSED]):
        ci_status = summarise_ci_checks(checks)
        passed, reason = _verify_unit_test_step(ci_status, str(missing_dir), head, adapter, require_unit_job=True)

        assert passed is False
        assert "tests not measured" in reason
        assert ci_status["measured"] is False
        assert ci_status["all_passed"] is False


def test_status_without_a_check_list_counts_as_an_absent_unit_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _first, head = _init_repo(tmp_path, "src/other.py")
    _install_fake_gh(tmp_path, monkeypatch, {})
    adapter = GitHubAdapter(str(repo))
    ci_status = {key: value for key, value in summarise_ci_checks([LINT_PASSED]).items() if key != "checks"}

    passed, reason = _verify_unit_test_step(ci_status, str(repo), head, adapter, require_unit_job=True)

    assert passed is False
    assert f"{_UNIT_JOB_NAME} job is absent" in reason
    assert ci_status["all_passed"] is False


@pytest.mark.parametrize("conclusion", ["neutral", "skipped"])
def test_neutral_or_skipped_unit_conclusion_never_counts_as_passed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, conclusion: str
) -> None:
    repo, first, head = _init_repo(tmp_path, "executions/E-1.md")
    checks = [
        {"name": "lint", "bucket": "pass", "state": "SUCCESS", "link": RUN_URL_HEAD},
        {"name": _UNIT_JOB_NAME, "bucket": "pass", "state": conclusion.upper(), "link": RUN_URL_HEAD},
    ]
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "pr_checks": {"code": 0, "out": json.dumps(checks)},
            "run_view": {
                "9001": {"code": 0, "out": _jobs_payload(conclusion)},
                "8001": {"code": 0, "out": _jobs_payload("success")},
            },
            "commit_checks": {first: {"code": 0, "out": _commit_check_runs_line(first, RUN_URL_PREV, conclusion)}},
        },
    )
    adapter = GitHubAdapter(str(repo))

    inspection = _run_review_inspection(repo, head, adapter)
    assert inspection.tests_not_measured is True
    assert inspection.ci_status["all_passed"] is False
    assert inspection.ci_green is None


def test_head_without_unit_job_halts_review_through_real_review_test_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _first, head = _init_repo(tmp_path, "docs/guide.md")
    checks = [{"name": "lint", "bucket": "pass", "state": "SUCCESS", "link": RUN_URL_HEAD}]
    _install_fake_gh(tmp_path, monkeypatch, {"pr_checks": {"code": 0, "out": json.dumps(checks)}})
    adapter = GitHubAdapter(str(repo))
    measure_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def fake_measure(*args: Any, **kwargs: Any) -> Any:
        measure_calls.append((args, kwargs))
        raise AssertionError("local measurement should not run when PR checks are taken")

    monkeypatch.setattr(local_tests, "run_measurement", fake_measure)
    monkeypatch.setattr(local_tests, "run_git", lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=f"{head}\n"))
    context = FlowContext(
        target_worktree=str(repo),
        execution_branch="42",
        token_reduce=False,
        targeted_execute_tests=True,
        targeted_review_tests=True,
    )
    context.review_state["decision"] = {"head": head}
    gate = local_tests._ReviewTestGate(context, str(repo), pr_head=lambda _t: head)
    inputs = CiInspectionInputs(
        repo_dir=str(repo),
        review_target="42",
        proxy_env={},
        github=adapter,
        test_gate=gate,
        ci_policy=CiWaitPolicy(0),
        probe_ci=lambda: probe_ci_checks(str(repo), "42", github=adapter),
        wait_registration=lambda *_a, **_k: None,
        pr_allowed=True,
        ci_registration_timeout=0,
        ci_poll_interval=0,
        clock=lambda: 0.0,
        sleep=lambda _s: None,
    )

    inspection = inspect_ci(inputs, context)

    assert inspection.tests_not_measured is True
    assert inspection.ci_status["all_passed"] is False
    assert inspection.ci_green is None
    assert measure_calls == []


def _unit_check(bucket: str, state: str, name: str = _UNIT_JOB_NAME) -> dict[str, Any]:
    return {"name": name, "bucket": bucket, "state": state, "link": RUN_URL_HEAD}


@pytest.mark.parametrize(
    "checks",
    [
        pytest.param([LINT_PASSED], id="unit-job-missing"),
        pytest.param([LINT_PASSED, _unit_check("skipping", "SKIPPED")], id="unit-job-skipped"),
        pytest.param([LINT_PASSED, _unit_check("cancel", "CANCELLED")], id="unit-job-cancelled"),
        pytest.param([LINT_PASSED, _unit_check("pending", "IN_PROGRESS")], id="unit-job-pending"),
        pytest.param([LINT_PASSED, _unit_check("pass", "SUCCESS", "unit (macos-latest)")], id="only-macos-unit-passed"),
        pytest.param(
            [{**LINT_PASSED, "name": "build"}, {**LINT_PASSED, "name": "deploy"}], id="workflow-has-no-unit-job"
        ),
        pytest.param([], id="repository-has-no-checks"),
    ],
)
def test_targeted_flow_without_a_passed_unit_step_goes_on_in_no_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, checks: list[dict[str, Any]]
) -> None:
    repo, _first, head = _init_repo(tmp_path, "src/other.py")
    _install_fake_gh(tmp_path, monkeypatch, _head_run_routes(checks, "success"))

    outcomes = _run_three_gates(repo, head, _flow_context(repo, head), _GateDoubles(test_gate=_PassedLocalTestGate()))

    _assert_no_gate_goes_on(outcomes)


@pytest.mark.parametrize("targeted", [TARGETED, *MIXED_MODES])
def test_earlier_bookkeeping_only_head_with_a_passed_unit_step_is_accepted_by_every_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, targeted: tuple[bool, bool]
) -> None:
    repo, first, head = _init_repo(tmp_path, "executions/E-1.md")
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "pr_checks": {"code": 0, "out": json.dumps([LINT_PASSED])},
            "run_view": {"8001": {"code": 0, "out": _jobs_payload("success")}},
            "commit_checks": {first: {"code": 0, "out": _commit_check_runs_line(first, RUN_URL_PREV)}},
        },
    )
    doubles = _GateDoubles(test_gate=_PassedLocalTestGate())

    outcomes = _run_three_gates(repo, head, _flow_context(repo, head, targeted), doubles)

    _assert_every_gate_goes_on(outcomes)


@pytest.mark.parametrize(
    ("first_run_step", "check_runs_code", "goes_on"),
    [
        pytest.param("success", 0, True, id="first-run-passed-the-step"),
        pytest.param("skipped", 0, False, id="every-run-skipped-the-step"),
        pytest.param("failure", 0, False, id="first-run-failed-the-step"),
        pytest.param("success", 1, False, id="check-runs-cannot-be-read"),
    ],
)
def test_labelled_head_counts_in_every_gate_only_when_an_earlier_run_of_it_passed_the_unit_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_run_step: str, check_runs_code: int, goes_on: bool
) -> None:
    repo, _first, head = _init_repo(tmp_path, "src/other.py")
    runs_of_the_head = [
        _commit_check_runs_line(head, run_url, suite_id=suite_id)
        for suite_id, run_url in enumerate([RUN_URL_PREV, RUN_URL_FIRST_LABEL, RUN_URL_HEAD], start=1)
    ]
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "pr_checks": {"code": 0, "out": json.dumps([LINT_PASSED, _unit_check("pass", "SUCCESS")])},
            "run_view": {
                "9001": {"code": 0, "out": _jobs_payload("skipped")},
                "8501": {"code": 0, "out": _jobs_payload("skipped")},
                "8001": {"code": 0, "out": _jobs_payload(first_run_step)},
            },
            "commit_checks": {head: {"code": check_runs_code, "out": "\n".join(reversed(runs_of_the_head))}},
        },
    )
    doubles = _GateDoubles(test_gate=_PassedLocalTestGate())

    outcomes = _run_three_gates(repo, head, _flow_context(repo, head), doubles)

    if goes_on:
        _assert_every_gate_goes_on(outcomes)
    else:
        _assert_no_gate_goes_on(outcomes)


@pytest.mark.parametrize("targeted", MIXED_MODES)
def test_mixed_modes_require_the_unit_job_even_after_a_full_suite_execute_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, targeted: tuple[bool, bool]
) -> None:
    repo, _first, head = _init_repo(tmp_path, "src/other.py")
    _install_fake_gh(tmp_path, monkeypatch, {"pr_checks": {"code": 0, "out": json.dumps([LINT_PASSED])}})
    context = _flow_context(repo, head, targeted)
    full_suite_run = {"head_sha": head, "test_pass_rate": 1.0, "test_mode": "full"}
    context.stage_results["execute"] = StageResult(stage=FlowStage.EXECUTE, payload=full_suite_run)

    outcomes = _run_three_gates(repo, head, context, _GateDoubles(test_gate=_PassedLocalTestGate()))

    _assert_no_gate_goes_on(outcomes)
    assert outcomes.inspection.tests_not_measured is True
    assert outcomes.terminal.reason == "checks_not_measured"


@pytest.mark.parametrize(
    "checks", [[LINT_PASSED], [LINT_PASSED, _unit_check("pass", "SUCCESS", "unit (macos-latest)")]]
)
def test_both_full_suite_switches_judge_a_head_without_unit_job_as_on_the_target_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, checks: list[dict[str, Any]]
) -> None:
    repo, _first, head = _init_repo(tmp_path, "src/other.py")
    _install_fake_gh(tmp_path, monkeypatch, {"pr_checks": {"code": 0, "out": json.dumps(checks)}})
    doubles = _GateDoubles(test_gate=_PassedLocalTestGate())

    outcomes = _run_three_gates(repo, head, _flow_context(repo, head, FULL_SUITE), doubles)

    _assert_every_gate_goes_on(outcomes)


@pytest.mark.parametrize("targeted", MIXED_MODES)
def test_full_suite_execute_run_does_not_stand_in_for_unread_pull_request_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, targeted: tuple[bool, bool]
) -> None:
    repo, _first, head = _init_repo(tmp_path, "src/other.py")
    _install_fake_gh(tmp_path, monkeypatch, {"pr_checks": {"code": 0, "out": ""}})
    context = _flow_context(repo, head, targeted)
    full_suite_run = {"head_sha": head, "test_pass_rate": 1.0, "test_mode": "full"}
    context.stage_results["execute"] = StageResult(stage=FlowStage.EXECUTE, payload=full_suite_run)
    doubles = _GateDoubles(test_gate=_PassedLocalTestGate())

    inspection = _run_review_inspection(repo, head, GitHubAdapter(str(repo)), context, doubles)

    assert inspection.ci_status["source"] == "local_tests"
    assert inspection.tests_not_measured is True
    assert inspection.ci_status["all_passed"] is False
    assert inspection.ci_green is None


@pytest.mark.parametrize("targeted", MIXED_MODES)
def test_resolver_evidence_does_not_stand_in_for_unread_pull_request_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, targeted: tuple[bool, bool]
) -> None:
    repo, _first, head = _init_repo(tmp_path, "src/other.py")
    _install_fake_gh(tmp_path, monkeypatch, {"pr_checks": {"code": 0, "out": ""}})
    monkeypatch.setattr(local_tests, "run_git", lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=f"{head}\n"))
    context = _flow_context(repo, head, targeted)
    context.execution_branch = "42"
    gate = local_tests._ReviewTestGate(context, str(repo), pr_head=lambda _target: head)
    gate._tester._cache[head] = _LocalTestOutcome(1.0, False, TestMeasurement(1.0, 2, 0, 0, 0, None, ""))
    gate.accept_resolver_evidence(head, PASSING_CI_REJECTION)

    inspection = _run_review_inspection(repo, head, GitHubAdapter(str(repo)), context, _GateDoubles(test_gate=gate))

    assert head in gate._resolver_heads
    assert inspection.ci_status["source"] == "local_tests"
    assert inspection.ci_status["test_source"] == TEST_SOURCE_RESOLVER_EVIDENCE
    assert inspection.tests_not_measured is True
    assert inspection.ci_status["all_passed"] is False
    assert inspection.ci_green is None


@pytest.mark.parametrize("targeted", [FULL_SUITE, *MIXED_MODES, TARGETED])
def test_failed_local_run_beside_unread_pull_request_checks_stays_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, targeted: tuple[bool, bool]
) -> None:
    repo, _first, head = _init_repo(tmp_path, "src/other.py")
    _install_fake_gh(tmp_path, monkeypatch, {"pr_checks": {"code": 0, "out": ""}})

    class _FailedLocalTestGate(_EmptyLocalTestGate):
        def evidence(self, ci_status: dict[str, Any], *, dry_run: bool = False) -> tuple[float | None, bool]:
            return 0.5, True

    doubles = _GateDoubles(test_gate=_FailedLocalTestGate())
    context = _flow_context(repo, head, targeted)

    inspection = _run_review_inspection(repo, head, GitHubAdapter(str(repo)), context, doubles)

    assert inspection.tests_failed is True
    assert inspection.tests_not_measured is False
    assert inspection.ci_green is False


def test_both_full_suite_switches_look_up_no_job_step(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _first, head = _init_repo(tmp_path, "src/other.py")
    unit_job_passed = [LINT_PASSED, _unit_check("pass", "SUCCESS")]
    _install_fake_gh(tmp_path, monkeypatch, _head_run_routes(unit_job_passed, "skipped"))
    doubles = _GateDoubles(test_gate=_PassedLocalTestGate())

    full_suite = _run_three_gates(repo, head, _flow_context(repo, head, FULL_SUITE), doubles)
    targeted = _run_three_gates(repo, head, _flow_context(repo, head), doubles)

    _assert_every_gate_goes_on(full_suite)
    _assert_no_gate_goes_on(targeted)


def test_resolver_evidence_accepted_by_the_review_test_gate_does_not_stand_in_for_the_unit_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _first, head = _init_repo(tmp_path, "src/other.py")
    _install_fake_gh(tmp_path, monkeypatch, {"pr_checks": {"code": 0, "out": json.dumps([LINT_PASSED])}})
    monkeypatch.setattr(local_tests, "run_git", lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=f"{head}\n"))
    context = _flow_context(repo, head)
    context.execution_branch = "42"
    gate = local_tests._ReviewTestGate(context, str(repo), pr_head=lambda _target: head)
    gate._tester._cache[head] = _LocalTestOutcome(1.0, False, TestMeasurement(1.0, 2, 0, 0, 0, None, ""))
    gate.accept_resolver_evidence(head, PASSING_CI_REJECTION)

    inspection = _run_review_inspection(repo, head, GitHubAdapter(str(repo)), context, _GateDoubles(test_gate=gate))

    assert head in gate._resolver_heads
    assert inspection.ci_status["test_source"] == TEST_SOURCE_RESOLVER_EVIDENCE
    assert inspection.tests_not_measured is True
    assert inspection.ci_status["all_passed"] is False
    assert inspection.ci_green is None


def test_draft_pull_request_without_the_unit_step_is_not_ready_and_does_not_wait_for_the_independent_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _first, head = _init_repo(tmp_path, "src/other.py")
    _install_fake_gh(tmp_path, monkeypatch, {"pr_checks": {"code": 0, "out": json.dumps([LINT_PASSED])}})
    adapter = GitHubAdapter(str(repo))
    draft = _GateDoubles(draft=True)

    targeted = _run_terminal_gate_ci(repo, head, adapter, _flow_context(repo, head), draft)
    full_suite = _run_terminal_gate_ci(repo, head, adapter, _flow_context(repo, head, FULL_SUITE), draft)

    assert (targeted.ready, targeted.awaits_independent_check) == (False, False)
    assert targeted.reason == "checks_not_measured"
    assert (full_suite.ready, full_suite.awaits_independent_check) == (True, True)


@pytest.fixture
def faked_pull_request_host(monkeypatch: pytest.MonkeyPatch) -> None:
    # why: the faked pull request has no repository behind it and no review loop that records the acceptance check
    monkeypatch.setattr(
        gate_calibration,
        "read_git_file",
        lambda head_sha, report_path, target_worktree: _report_recording_the_head(
            target_worktree, head_sha, report_path
        ),
    )
    monkeypatch.setattr(acceptance_mod, "recorded_verdicts", recording_judge(judged))


class _HeadWithoutCheckRunsFakeGh(HeadFakeGh):
    def __call__(self, cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        if cmd[1:4] == ["api", "--paginate", f"repos/{{owner}}/{{repo}}/commits/{self.head_sha}/check-runs"]:
            self.calls.append(list(cmd))
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return super().__call__(cmd, **kwargs)


@pytest.mark.usefixtures("faked_pull_request_host")
@pytest.mark.parametrize(
    ("targeted", "draft", "expected"),
    [
        pytest.param(TARGETED, False, (1, "not_ready"), id="targeted"),
        pytest.param((True, False), False, (1, "not_ready"), id="targeted-execute-only"),
        pytest.param((False, True), False, (1, "not_ready"), id="targeted-review-only"),
        pytest.param(FULL_SUITE, False, (0, "ready"), id="both-full-suite-switches"),
        pytest.param(TARGETED, True, (1, "not_ready"), id="targeted-draft"),
        pytest.param(FULL_SUITE, True, (4, "awaiting_independent_check"), id="both-full-suite-switches-draft"),
    ],
)
def test_apply_terminal_gate_takes_the_unit_job_rule_from_the_test_mode_of_the_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, targeted: tuple[bool, bool], draft: bool, expected: tuple[int, str]
) -> None:
    context = _make_context(tmp_path)
    context.targeted_execute_tests, context.targeted_review_tests = targeted
    gh = _HeadWithoutCheckRunsFakeGh("abc1234")
    gh.is_draft = draft

    exit_code, state = _apply_gate(monkeypatch, tmp_path, gh, context)

    assert (exit_code, state["status"]) == expected
    assert (f"{_UNIT_JOB_NAME} job is absent" in str(state.get("cause") or "")) is (exit_code == 1)
