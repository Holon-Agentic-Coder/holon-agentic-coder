from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.cli.commands._flow_terminal_gate import GateSeams, TerminalVerdict, _settle_ci
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.ci import probe_ci_checks
from sandbox_executor.flow.github.ci_final_head import FinalHeadSeams, check_final_head_ci
from sandbox_executor.flow.github.ci_policy import summarise_ci_checks
from sandbox_executor.flow.github.ci_unit_step import _UNIT_JOB_NAME, _UNIT_STEP_NAME, _verify_unit_test_step
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review import local_tests
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs, inspect_ci

from tests.process_helpers import checked_git

RUN_URL_HEAD = "https://github.com/org/repo/actions/runs/9001/job/1"
RUN_URL_PREV = "https://github.com/org/repo/actions/runs/8001/job/2"


def _install_fake_gh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, routes: dict[str, Any]) -> Path:
    bin_dir = tmp_path / "fake-gh-bin"
    bin_dir.mkdir(exist_ok=True)
    routes_file = tmp_path / "gh_routes.json"
    routes_file.write_text(json.dumps(routes), encoding="utf-8")
    gh_script = bin_dir / "gh"
    gh_script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"routes = json.loads(open({str(routes_file)!r}, encoding='utf-8').read())\n"
        "argv = sys.argv[1:]\n"
        "if argv[:2] == ['pr', 'checks']:\n"
        "    resp = routes.get('pr_checks', {'code': 0, 'out': '[]'})\n"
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


def _commit_check_runs_line(sha: str, run_url: str, conclusion: str = "success") -> str:
    return json.dumps(
        {
            "id": 101,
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


def _run_review_inspection(repo: Path, head_sha: str, adapter: GitHubAdapter):
    context = FlowContext(
        target_worktree=str(repo),
        token_reduce=False,
        targeted_execute_tests=True,
        targeted_review_tests=True,
    )
    context.review_state["decision"] = {"head": head_sha}
    inputs = CiInspectionInputs(
        repo_dir=str(repo),
        review_target="42",
        proxy_env={},
        github=adapter,
        test_gate=_EmptyLocalTestGate(),
        ci_policy=CiWaitPolicy(0),
        probe_ci=lambda: probe_ci_checks(str(repo), "42", github=adapter),
        wait_registration=lambda *_a, **_k: None,
        pr_allowed=True,
        ci_registration_timeout=0,
        ci_poll_interval=0,
        clock=lambda: 0.0,
        sleep=lambda _s: None,
    )
    return inspect_ci(inputs, context)


def _run_final_head(repo: Path, head_sha: str, adapter: GitHubAdapter) -> dict[str, Any]:
    context = FlowContext(target_worktree=str(repo), token_reduce=False)
    seams = FinalHeadSeams(
        github=adapter,
        pushed_head=lambda: head_sha,
        pr_head=lambda: head_sha,
        registration_timeout=0.0,
    )
    return check_final_head_ci(context, str(repo), "42", seams=seams)


def _run_terminal_gate_ci(repo: Path, head_sha: str, adapter: GitHubAdapter) -> TerminalVerdict:
    seams = GateSeams(adapter=adapter, pending_wait_seconds=0.0)
    observed = TerminalVerdict(pr_number="42", head_sha=head_sha, merge_state="MERGEABLE/CLEAN", calibration=True)
    return _settle_ci(seams, "42", observed)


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
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "pr_checks": {"code": 0, "out": json.dumps(checks)},
            "run_view": {"9001": {"code": 0, "out": _jobs_payload("success")}},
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


def test_skipped_unit_step_without_earlier_passing_head_is_not_measured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _first, head = _init_repo(tmp_path, "plans/report.md")
    checks = [{"name": _UNIT_JOB_NAME, "bucket": "pass", "state": "SUCCESS", "link": RUN_URL_HEAD}]
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "pr_checks": {"code": 0, "out": json.dumps(checks)},
            "run_view": {"9001": {"code": 0, "out": _jobs_payload("skipped")}},
        },
    )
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
    passed, reason = _verify_unit_test_step(ci_status, str(repo), head, adapter)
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
    assert final_head["state"] == "success"

    terminal = _run_terminal_gate_ci(repo, head, adapter)
    assert terminal.ready is True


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
    passed, _reason = _verify_unit_test_step(ci_status, str(repo), head, adapter)
    assert passed is False
    assert ci_status["measured"] is False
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
