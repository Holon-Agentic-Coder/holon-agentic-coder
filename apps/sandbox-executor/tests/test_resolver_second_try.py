from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.budgets import BudgetBreach, StageTimer
from sandbox_executor.entrypoint import (
    acceptance_check,
    resolver_second_try,
    resolver_test_failure,
    review_loop,
    review_loop_resolver,
    saved_fix_check,
)
from sandbox_executor.entrypoint.resolver_second_try import (
    ResolverSecondTry,
    TurnProcessTracker,
    terminate_turn_processes,
)
from sandbox_executor.entrypoint.resolver_turn_failure import TurnCutCause
from sandbox_executor.entrypoint.review_loop_resolver import ResolverTurnError, _ResolverTurnAttempt
from sandbox_executor.quota_park import QuotaStop
from sandbox_executor.resolver_result import read_container_resolver_result
from sandbox_executor.turns import TurnResult, run_turn


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)
    return res.stdout.strip()


def _init_repo(tmp_path: Path, name: str = "repo") -> tuple[Path, str]:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("value = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")
    branch = "I-1-test/P-1/E-1/_"
    _git(repo, "checkout", "-b", branch)
    return repo, branch


def _write_findings(path: Path, findings: list[dict[str, Any]] | None = None) -> Path:
    rows = findings or [
        {
            "id": "FIND-001",
            "severity": "critical",
            "path": "src/app.py",
            "line": 1,
            "summary": "Fix value in app.py",
            "details": "Set value to 2",
        },
        {
            "id": "FIND-002",
            "severity": "important",
            "path": "src/app.py",
            "line": 1,
            "summary": "Add helper file",
            "details": "Create src/helper.py",
        },
    ]
    path.write_text(json.dumps({"findings": rows, "touch_set": ["src/app.py", "src/helper.py"]}), encoding="utf-8")
    return path


class _FakeRunner:
    def build_command(self, prompt: str, model: str) -> list[str]:
        return ["fake-runner", "--model", model, prompt]


def _run_resolver(
    repo: Path,
    branch: str,
    result_file: Path,
    findings_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    tests_fail: bool = False,
) -> dict[str, Any]:
    real_run = review_loop.run_cmd

    def stub_run(args: list[str], *pos: Any, **kw: Any) -> subprocess.CompletedProcess[str]:
        if args and args[0] == "uv":
            if args[-1] == "lint":
                return subprocess.CompletedProcess(args, 0, "ok", "")
            if tests_fail:
                return subprocess.CompletedProcess(args, 1, "FAILED tests/test_app.py::test_val\n1 failed", "")
            return subprocess.CompletedProcess(args, 0, "1 passed", "")
        return real_run(args, *pos, **kw)

    monkeypatch.setattr(review_loop, "run_cmd", stub_run)
    monkeypatch.setattr(
        resolver_test_failure, "resolver_failure_loop", lambda *_a: (_ for _ in ()).throw(RuntimeError("skip"))
    )
    args = argparse.Namespace(
        findings_file=str(findings_file),
        result_file=str(result_file),
        iteration=1,
        dry_run=False,
        target=branch,
        json=False,
    )
    with contextlib.suppress(SystemExit):
        review_loop._run_resolver_mode(args, str(repo), branch, "fake-agent", "fake-model")
    return json.loads(result_file.read_text(encoding="utf-8"))


def _write_dispositions(repo: Path, iteration: int = 1) -> None:
    path = repo / ".holon" / "review" / f"iter-{iteration}" / "dispositions.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            [
                {"id": "FIND-001", "disposition": "applied", "rejection_reason": None},
                {"id": "FIND-002", "disposition": "applied", "rejection_reason": None},
            ]
        ),
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    ("first_result", "expected_marker"),
    [
        (TurnResult(returncode=-15, breach=BudgetBreach("turn", "stall", 90.0, 91.5), stderr="silent"), "90 s"),
        (TurnResult(returncode=-15, breach=BudgetBreach("turn", "turn", 600.0, 601.0), stderr="timeout"), "600 s"),
        (TurnResult(returncode=-9, stderr="killed"), "SIGKILL"),
        (TurnResult(returncode=-15, stderr="terminated"), "SIGTERM"),
        (TurnResult(returncode=137, stderr="shell kill"), "SIGKILL"),
        (TurnResult(returncode=143, stderr="shell term"), "SIGTERM"),
    ],
)
def test_cut_off_kinds_retry_once_and_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    first_result: TurnResult,
    expected_marker: str,
) -> None:
    repo, branch = _init_repo(tmp_path)
    findings_file = _write_findings(tmp_path / "findings.json")
    result_file = tmp_path / "result.json"
    prompts: list[str] = []
    seen_before_try2: list[str] = []

    def fake_run_turn(cmd: list[str], cwd: str | None = None, **kwargs: Any) -> TurnResult:
        prompts.append(cmd[-1])
        if len(prompts) == 1:
            (repo / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")
            return first_result
        seen_before_try2.append((repo / "src" / "app.py").read_text(encoding="utf-8"))
        (repo / "src" / "helper.py").write_text("helper = True\n", encoding="utf-8")
        _write_dispositions(repo)
        return TurnResult(returncode=0, stdout="done")

    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a: _FakeRunner())
    monkeypatch.setattr(review_loop_resolver, "run_turn", fake_run_turn)
    monkeypatch.setattr(review_loop_resolver, "_cgroup_dir", str(tmp_path / "no-cgroup"))
    outcome = _run_resolver(repo, branch, result_file, findings_file, monkeypatch)
    err = capsys.readouterr().err

    assert len(prompts) == 2
    assert seen_before_try2 == ["value = 2\n"]
    assert outcome["exit_code"] == 0
    assert outcome["tests_passed"] is True
    assert len(outcome["cut_tries"]) == 1
    assert expected_marker in outcome["cut_tries"][0]["summary"]
    assert expected_marker in err
    assert outcome["cut_tries"][0]["output_tail"]
    assert "FIND-001" in prompts[1] and "FIND-002" in prompts[1]
    assert "src/app.py" in prompts[1]
    assert "have not been tested" in prompts[1]
    assert "passed the tests" not in prompts[1].lower()
    assert "Do not run many commands in parallel" not in prompts[1]


@pytest.mark.parametrize("code", [-9, 137])
def test_memory_kill_reports_mib_and_guides_serial_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], code: int
) -> None:
    repo, branch = _init_repo(tmp_path)
    findings_file = _write_findings(tmp_path / "findings.json")
    result_file = tmp_path / "result.json"
    cgroup = tmp_path / "cgroup"
    cgroup.mkdir()
    (cgroup / "memory.events").write_text("low 0\noom_kill 0\n", encoding="utf-8")
    (cgroup / "memory.max").write_text(str(2048 * 1024 * 1024), encoding="utf-8")
    prompts: list[str] = []

    def fake_run_turn(cmd: list[str], cwd: str | None = None, **kwargs: Any) -> TurnResult:
        prompts.append(cmd[-1])
        if len(prompts) == 1:
            (repo / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")
            (cgroup / "memory.events").write_text("low 0\noom_kill 1\n", encoding="utf-8")
            return TurnResult(returncode=code, stderr="killed by oom")
        _write_dispositions(repo)
        return TurnResult(returncode=0, stdout="done")

    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a: _FakeRunner())
    monkeypatch.setattr(review_loop_resolver, "run_turn", fake_run_turn)
    monkeypatch.setattr(review_loop_resolver, "_cgroup_dir", str(cgroup))
    outcome = _run_resolver(repo, branch, result_file, findings_file, monkeypatch)
    err = capsys.readouterr().err

    assert len(prompts) == 2
    assert outcome["exit_code"] == 0
    assert outcome["cut_tries"][0]["kind"] == "memory"
    assert "memory" in outcome["cut_tries"][0]["summary"].lower()
    assert "2048 MiB" in outcome["cut_tries"][0]["summary"]
    assert "2048 MiB" in err
    assert "Do not run many commands in parallel" in prompts[1]


def test_sigkill_without_new_oom_kill_is_not_called_memory_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, branch = _init_repo(tmp_path)
    findings_file = _write_findings(tmp_path / "findings.json")
    result_file = tmp_path / "result.json"
    cgroup = tmp_path / "cgroup"
    cgroup.mkdir()
    (cgroup / "memory.events").write_text("oom_kill 3\n", encoding="utf-8")
    (cgroup / "memory.max").write_text(str(1024 * 1024 * 1024), encoding="utf-8")
    prompts: list[str] = []

    def fake_run_turn(cmd: list[str], cwd: str | None = None, **kwargs: Any) -> TurnResult:
        prompts.append(cmd[-1])
        if len(prompts) == 1:
            (repo / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")
            return TurnResult(returncode=-9, stderr="plain sigkill")
        _write_dispositions(repo)
        return TurnResult(returncode=0)

    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a: _FakeRunner())
    monkeypatch.setattr(review_loop_resolver, "run_turn", fake_run_turn)
    monkeypatch.setattr(review_loop_resolver, "_cgroup_dir", str(cgroup))
    outcome = _run_resolver(repo, branch, result_file, findings_file, monkeypatch)

    assert outcome["cut_tries"][0]["kind"] == "signal"
    assert "memory" not in outcome["cut_tries"][0]["summary"].lower()
    assert "SIGKILL" in outcome["cut_tries"][0]["summary"]


def test_unreadable_cgroup_does_not_stop_resolver_and_secret_is_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, branch = _init_repo(tmp_path)
    findings_file = _write_findings(tmp_path / "findings.json")
    result_file = tmp_path / "result.json"
    secret = "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890"
    calls = 0

    def fake_run_turn(cmd: list[str], cwd: str | None = None, **kwargs: Any) -> TurnResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            (repo / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")
            return TurnResult(returncode=-9, stderr=f"token={secret}")
        _write_dispositions(repo)
        return TurnResult(returncode=0)

    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a: _FakeRunner())
    monkeypatch.setattr(review_loop_resolver, "run_turn", fake_run_turn)
    monkeypatch.setattr(review_loop_resolver, "_cgroup_dir", str(tmp_path / "missing-cgroup"))
    outcome = _run_resolver(repo, branch, result_file, findings_file, monkeypatch)
    err = capsys.readouterr().err

    assert outcome["exit_code"] == 0
    assert secret not in err
    assert secret not in result_file.read_text(encoding="utf-8")


def test_no_edits_left_gets_no_second_try(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, branch = _init_repo(tmp_path)
    findings_file = _write_findings(tmp_path / "findings.json")
    result_file = tmp_path / "result.json"
    calls = 0

    def fake_run_turn(cmd: list[str], cwd: str | None = None, **kwargs: Any) -> TurnResult:
        nonlocal calls
        calls += 1
        return TurnResult(returncode=143, stderr="killed")

    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a: _FakeRunner())
    monkeypatch.setattr(review_loop_resolver, "run_turn", fake_run_turn)
    outcome = _run_resolver(repo, branch, result_file, findings_file, monkeypatch)

    assert calls == 1
    assert outcome["exit_code"] == 1
    assert "SIGTERM" in outcome["error"]


def test_second_try_red_test_does_not_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, branch = _init_repo(tmp_path)
    pre_head = _git(repo, "rev-parse", "HEAD")
    findings_file = _write_findings(tmp_path / "findings.json")
    result_file = tmp_path / "result.json"
    calls = 0

    def fake_run_turn(cmd: list[str], cwd: str | None = None, **kwargs: Any) -> TurnResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            (repo / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")
            return TurnResult(returncode=-15, stderr="term")
        _write_dispositions(repo)
        return TurnResult(returncode=0)

    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a: _FakeRunner())
    monkeypatch.setattr(review_loop_resolver, "run_turn", fake_run_turn)
    outcome = _run_resolver(repo, branch, result_file, findings_file, monkeypatch, tests_fail=True)

    assert outcome["exit_code"] == 1
    assert outcome["tests_passed"] is False
    assert outcome["head_sha"] == pre_head
    assert _git(repo, "rev-parse", "HEAD") == pre_head


def test_no_third_try_and_combined_halt_names_both_ends_and_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, branch = _init_repo(tmp_path)
    findings_file = _write_findings(tmp_path / "findings.json")
    result_file = tmp_path / "result.json"
    calls = 0

    def fake_run_turn(cmd: list[str], cwd: str | None = None, **kwargs: Any) -> TurnResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            (repo / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")
            return TurnResult(returncode=-15, stderr="first cut")
        return TurnResult(returncode=137, stderr="second cut")

    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a: _FakeRunner())
    monkeypatch.setattr(review_loop_resolver, "run_turn", fake_run_turn)
    outcome = _run_resolver(repo, branch, result_file, findings_file, monkeypatch)

    assert calls == 2
    assert outcome["exit_code"] == 1
    assert outcome["error"].startswith("Resolver turn failed:")
    assert "SIGTERM" in outcome["error"]
    assert "SIGKILL" in outcome["error"]
    assert "holon-resolver-partial" in outcome["error"]
    assert len(outcome["cut_tries"]) == 2


def test_repair_turn_shares_second_try_budget_with_first_turn(tmp_path: Path) -> None:
    repo, _ = _init_repo(tmp_path)
    pre_head = _git(repo, "rev-parse", "HEAD")
    calls = 0

    def take_turn(prompt: str) -> tuple[_ResolverTurnAttempt, dict[str, Any] | None, list[dict[str, Any]]]:
        nonlocal calls
        calls += 1
        (repo / "src" / "app.py").write_text(f"value = {calls}\n", encoding="utf-8")
        if calls in (1, 3):
            cause = TurnCutCause("signal", "exited with code -15 (SIGTERM)", 5.0, "term", -15, "SIGTERM")
            return _ResolverTurnAttempt([], "Resolver turn failed: SIGTERM", "term", None, cause), None, []
        return _ResolverTurnAttempt([{"id": "FIND-001", "disposition": "applied"}], None, ""), None, []

    ctrl = ResolverSecondTry(str(repo), 1, pre_head, take_turn)
    first, _, _ = ctrl.run_turn("first prompt")
    assert first.error is None
    assert calls == 2
    assert ctrl.used is True

    repair, _, _ = ctrl.run_turn("repair prompt")
    assert repair.error is not None
    assert calls == 3


def test_repair_turn_gets_second_try_when_first_turn_did_not_use_it(tmp_path: Path) -> None:
    repo, _ = _init_repo(tmp_path)
    pre_head = _git(repo, "rev-parse", "HEAD")
    calls = 0

    def take_turn(prompt: str) -> tuple[_ResolverTurnAttempt, dict[str, Any] | None, list[dict[str, Any]]]:
        nonlocal calls
        calls += 1
        (repo / "src" / "app.py").write_text(f"value = {calls}\n", encoding="utf-8")
        if calls == 2:
            cause = TurnCutCause("signal", "exited with code -15 (SIGTERM)", 5.0, "term", -15, "SIGTERM")
            return _ResolverTurnAttempt([], "Resolver turn failed: SIGTERM", "term", None, cause), None, []
        return _ResolverTurnAttempt([{"id": "FIND-001", "disposition": "applied"}], None, ""), None, []

    ctrl = ResolverSecondTry(str(repo), 1, pre_head, take_turn)
    assert ctrl.run_turn("first")[0].error is None
    assert calls == 1
    assert ctrl.run_turn("repair")[0].error is None
    assert calls == 3


@pytest.mark.parametrize(
    ("attempt", "park"),
    [
        (
            _ResolverTurnAttempt(
                [],
                "Resolver turn failed: stage",
                "",
                None,
                TurnCutCause("stage", "review stage budget exceeded", 10.0, ""),
            ),
            None,
        ),
        (
            _ResolverTurnAttempt(
                [],
                "Resolver turn failed: quota",
                "",
                QuotaStop(),
                TurnCutCause("quota", "usage limit reached", 10.0, ""),
            ),
            {"stage": "review"},
        ),
        (
            _ResolverTurnAttempt(
                [],
                "Resolver turn failed: exit 1",
                "",
                None,
                TurnCutCause("exit", "exited with code 1", 10.0, "", exit_code=1),
            ),
            None,
        ),
        (
            _ResolverTurnAttempt(
                [],
                "Resolver turn failed: no output",
                "",
                None,
                TurnCutCause("no_output", "produced no usable output", 0.0, ""),
            ),
            None,
        ),
        (
            _ResolverTurnAttempt(
                [],
                "Resolver turn moved HEAD off branch",
                "",
                None,
                TurnCutCause("signal", "exited with code -15 (SIGTERM)", 5.0, "", -15, "SIGTERM"),
                head_refused=True,
            ),
            None,
        ),
    ],
)
def test_non_retryable_ends_never_start_second_try(
    tmp_path: Path, attempt: _ResolverTurnAttempt, park: dict[str, Any] | None
) -> None:
    repo, _ = _init_repo(tmp_path)
    pre_head = _git(repo, "rev-parse", "HEAD")
    (repo / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")
    calls = 0

    def take_turn(_prompt: str) -> tuple[_ResolverTurnAttempt, dict[str, Any] | None, list[dict[str, Any]]]:
        nonlocal calls
        calls += 1
        return attempt, park, []

    ctrl = ResolverSecondTry(str(repo), 1, pre_head, take_turn)
    out, out_park, _ = ctrl.run_turn("prompt")
    assert calls == 1
    assert out == attempt
    assert out_park == park


@pytest.mark.parametrize(
    ("budget_seconds", "ticks", "expected_calls"),
    [
        (100.0, [0.0, 50.0, 50.0], 2),
        (100.0, [0.0, 120.0, 120.0], 1),
        (None, [0.0, 99999.0, 99999.0], 2),
    ],
)
def test_iteration_timer_governs_second_try(
    tmp_path: Path, budget_seconds: float | None, ticks: list[float], expected_calls: int
) -> None:
    repo, _ = _init_repo(tmp_path)
    pre_head = _git(repo, "rev-parse", "HEAD")
    (repo / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")
    it = iter(ticks)
    timer = StageTimer("review", budget_seconds, lambda: next(it, ticks[-1]))
    calls = 0

    def take_turn(_prompt: str) -> tuple[_ResolverTurnAttempt, dict[str, Any] | None, list[dict[str, Any]]]:
        nonlocal calls
        calls += 1
        if calls == 1:
            cause = TurnCutCause("signal", "exited with code -15 (SIGTERM)", 5.0, "", -15, "SIGTERM")
            return _ResolverTurnAttempt([], "Resolver turn failed: SIGTERM", "", None, cause), None, []
        return _ResolverTurnAttempt([{"id": "FIND-001", "disposition": "applied"}], None, ""), None, []

    ctrl = ResolverSecondTry(str(repo), 1, pre_head, take_turn, timer=timer)
    ctrl.run_turn("prompt")
    assert calls == expected_calls


def test_patch_copy_write_failure_refuses_second_try(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _ = _init_repo(tmp_path)
    pre_head = _git(repo, "rev-parse", "HEAD")
    (repo / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")
    monkeypatch.setattr(
        resolver_second_try,
        "_write_patch_copy",
        lambda *_a: (_ for _ in ()).throw(OSError("disk full")),
    )
    calls = 0

    def take_turn(_prompt: str) -> tuple[_ResolverTurnAttempt, dict[str, Any] | None, list[dict[str, Any]]]:
        nonlocal calls
        calls += 1
        cause = TurnCutCause("signal", "exited with code -15 (SIGTERM)", 5.0, "", -15, "SIGTERM")
        return _ResolverTurnAttempt([], "Resolver turn failed: SIGTERM", "", None, cause), None, []

    ctrl = ResolverSecondTry(str(repo), 1, pre_head, take_turn)
    out, _, _ = ctrl.run_turn("prompt")
    assert calls == 1
    assert out.error == "Resolver turn failed: SIGTERM"


def test_linked_worktree_patch_survives_overwrite_and_deletion(tmp_path: Path) -> None:
    main_repo, branch = _init_repo(tmp_path, "main_repo")
    linked = tmp_path / "linked_wt"
    _git(main_repo, "worktree", "add", "-b", f"{branch}-wt", str(linked), branch)
    pre_head = _git(linked, "rev-parse", "HEAD")
    wt_git_dir = Path(_git(linked, "rev-parse", "--absolute-git-dir"))
    saved_paths: list[Path] = []
    calls = 0

    def take_turn(prompt: str) -> tuple[_ResolverTurnAttempt, dict[str, Any] | None, list[dict[str, Any]]]:
        nonlocal calls
        calls += 1
        if calls == 1:
            (linked / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")
            (linked / "src" / "new_file.py").write_text("created = True\n", encoding="utf-8")
            cause = TurnCutCause("signal", "exited with code -15 (SIGTERM)", 4.0, "", -15, "SIGTERM")
            return _ResolverTurnAttempt([], "Resolver turn failed: SIGTERM", "", None, cause), None, []
        patches = list((wt_git_dir / "holon-resolver-partial").glob("*.patch"))
        assert len(patches) == 1
        saved_paths.append(patches[0])
        assert "src/app.py" in prompt and "src/new_file.py" in prompt
        os.chmod(patches[0], 0o644)
        patches[0].unlink()
        return _ResolverTurnAttempt([{"id": "FIND-001", "disposition": "applied"}], None, ""), None, []

    ctrl = ResolverSecondTry(str(linked), 1, pre_head, take_turn)
    out, _, _ = ctrl.run_turn("prompt")

    assert out.error is None
    assert saved_paths and saved_paths[0].is_file()
    patch_text = saved_paths[0].read_text(encoding="utf-8")
    assert "src/app.py" in patch_text and "src/new_file.py" in patch_text
    check = subprocess.run(["git", "apply", "--check", "--reverse", str(saved_paths[0])], cwd=linked, check=False)
    assert check.returncode == 0


def test_first_try_commit_stays_on_branch_and_counts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, branch = _init_repo(tmp_path)
    findings_file = _write_findings(tmp_path / "findings.json")
    result_file = tmp_path / "result.json"
    first_commit_sha: list[str] = []
    prompts: list[str] = []

    def fake_run_turn(cmd: list[str], cwd: str | None = None, **kwargs: Any) -> TurnResult:
        prompts.append(cmd[-1])
        if len(prompts) == 1:
            (repo / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")
            _git(repo, "add", "src/app.py")
            _git(repo, "commit", "-m", "partial commit from try 1")
            first_commit_sha.append(_git(repo, "rev-parse", "HEAD"))
            return TurnResult(returncode=-15, stderr="term after commit")
        (repo / "src" / "helper.py").write_text("helper = True\n", encoding="utf-8")
        _write_dispositions(repo)
        return TurnResult(returncode=0)

    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a: _FakeRunner())
    monkeypatch.setattr(review_loop_resolver, "run_turn", fake_run_turn)
    outcome = _run_resolver(repo, branch, result_file, findings_file, monkeypatch)

    assert len(prompts) == 2
    assert first_commit_sha[0] in prompts[1]
    assert outcome["exit_code"] == 0
    log = _git(repo, "log", "--oneline", "-n", "3")
    assert "partial commit from try 1" in log


def test_real_signal_and_leftover_process_cleanup_in_same_and_own_pgid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, branch = _init_repo(tmp_path)
    findings_file = _write_findings(tmp_path / "findings.json")
    result_file = tmp_path / "result.json"
    marker_same = tmp_path / "same_pgid_ready"
    marker_own = tmp_path / "own_pgid_ready"
    poison_file = repo / "src" / "poison.txt"
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1.8)"])
    agent_script = (
        "import os, signal, subprocess, sys, pathlib, time\n"
        f"repo = pathlib.Path({str(repo)!r})\n"
        "(repo / 'src' / 'app.py').write_text('value = 2\\n', encoding='utf-8')\n"
        "child_code = (\n"
        "  'import pathlib, time; '\n"
        "  'pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); '\n"
        "  'time.sleep(0.25); '\n"
        f"  'pathlib.Path({str(poison_file)!r}).write_text(\"poisoned\")'\n"
        ")\n"
        f"p1 = subprocess.Popen([sys.executable, '-c', 'import os, sys, ' + child_code, {str(marker_same)!r}])\n"
        "p2 = subprocess.Popen(\n"
        f"  [sys.executable, '-c', 'import os, sys, ' + child_code, {str(marker_own)!r}], start_new_session=True\n"
        ")\n"
        "deadline = time.monotonic() + 1.0\n"
        f"while time.monotonic() < deadline and not (pathlib.Path({str(marker_same)!r}).exists() "
        f"and pathlib.Path({str(marker_own)!r}).exists()):\n"
        "  time.sleep(0.02)\n"
        "time.sleep(0.15)\n"
        "os.kill(os.getpid(), signal.SIGTERM)\n"
    )
    turns = 0

    class _RealSignalRunner:
        def build_command(self, prompt: str, model: str) -> list[str]:
            nonlocal turns
            turns += 1
            if turns == 1:
                return [sys.executable, "-c", agent_script]
            finish_code = (
                "import json, pathlib, time\n"
                "time.sleep(0.35)\n"
                f"d = pathlib.Path({str(repo / '.holon' / 'review' / 'iter-1' / 'dispositions.json')!r})\n"
                "d.parent.mkdir(parents=True, exist_ok=True)\n"
                "d.write_text(json.dumps(["
                "{'id': 'FIND-001', 'disposition': 'applied'}, {'id': 'FIND-002', 'disposition': 'applied'}]))\n"
            )
            return [sys.executable, "-c", finish_code]

    try:
        monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a: _RealSignalRunner())
        monkeypatch.setattr(
            review_loop_resolver,
            "run_turn",
            lambda *a, **kw: run_turn(*a, **{**kw, "poll_interval": 0.05}),
        )
        outcome = _run_resolver(repo, branch, result_file, findings_file, monkeypatch)

        assert turns == 2
        assert outcome["exit_code"] == 0
        assert not poison_file.exists()
        assert unrelated.poll() is None
        for marker in (marker_same, marker_own):
            pid = int(marker.read_text(encoding="utf-8"))
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
    finally:
        unrelated.terminate()
        unrelated.wait(timeout=1.5)


def test_terminate_turn_processes_never_kills_self_or_parent() -> None:
    tracker = TurnProcessTracker(
        root_pid=os.getpid(),
        root_pgid=os.getpgid(0),
        seen_pids={os.getpid(), os.getppid(), 0, 1},
        seen_pgids={os.getpgid(0), 0, 1},
    )
    terminate_turn_processes(tracker, grace_seconds=0.05, poll_interval=0.01)
    assert os.kill(os.getpid(), 0) is None


def test_concurrent_resolvers_have_independent_second_tries(tmp_path: Path) -> None:
    repo_a, _ = _init_repo(tmp_path, "repo_a")
    repo_b, _ = _init_repo(tmp_path, "repo_b")
    head_a = _git(repo_a, "rev-parse", "HEAD")
    head_b = _git(repo_b, "rev-parse", "HEAD")
    counts = {"a": 0, "b": 0}

    def make_runner(key: str, repo: Path):
        def take_turn(_prompt: str) -> tuple[_ResolverTurnAttempt, dict[str, Any] | None, list[dict[str, Any]]]:
            counts[key] += 1
            if counts[key] == 1:
                (repo / "src" / "app.py").write_text(f"value = '{key}'\n", encoding="utf-8")
                cause = TurnCutCause("signal", "exited with code -15 (SIGTERM)", 3.0, "", -15, "SIGTERM")
                return _ResolverTurnAttempt([], "Resolver turn failed: SIGTERM", "", None, cause), None, []
            return _ResolverTurnAttempt([{"id": "FIND-001", "disposition": "applied"}], None, ""), None, []

        return take_turn

    ctrl_a = ResolverSecondTry(str(repo_a), 1, head_a, make_runner("a", repo_a))
    ctrl_b = ResolverSecondTry(str(repo_b), 1, head_b, make_runner("b", repo_b))
    assert ctrl_a.run_turn("prompt a")[0].error is None
    assert ctrl_b.run_turn("prompt b")[0].error is None
    assert counts == {"a": 2, "b": 2}
    assert ctrl_a.cut_tries[0]["patch_path"] != ctrl_b.cut_tries[0]["patch_path"]
    assert Path(ctrl_a.cut_tries[0]["patch_path"]).is_file()
    assert Path(ctrl_b.cut_tries[0]["patch_path"]).is_file()


def test_acceptance_check_and_saved_fix_check_do_not_retry_and_result_is_compatible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, branch = _init_repo(tmp_path)
    req_file = tmp_path / "req.json"
    res_file = tmp_path / "acc_res.json"
    req_file.write_text(
        json.dumps({"criteria": [{"text": "must work"}], "diff": "+x", "head_sha": _git(repo, "rev-parse", "HEAD")}),
        encoding="utf-8",
    )
    acc_calls = 0

    def fake_acc_turn(*_a: Any, **_kw: Any) -> None:
        nonlocal acc_calls
        acc_calls += 1
        cause = TurnCutCause("signal", "exited with code -15 (SIGTERM)", 2.0, "", -15, "SIGTERM")
        raise ResolverTurnError("Acceptance check agent exited with code -15 (SIGTERM) after 2s", "", cause=cause)

    monkeypatch.setattr(acceptance_check, "run_budgeted_turn", fake_acc_turn)
    acc_args = argparse.Namespace(
        acceptance_request_file=str(req_file), result_file=str(res_file), iteration=1, dry_run=False, json=False
    )
    code = acceptance_check.run(acc_args, str(repo), "fake-agent", "fake-model", branch)
    assert code == 1
    assert acc_calls == 1

    saved_args = argparse.Namespace(
        findings_file=None,
        result_file=str(tmp_path / "saved.json"),
        iteration=1,
        target=branch,
        targeted_review_tests=False,
    )
    saved_payload = saved_fix_check._check_saved_fix(saved_args, str(repo), branch)
    assert "cut_tries" not in saved_payload

    legacy = {
        "resolver": True,
        "dispositions": [],
        "head_sha": "abc123",
        "lint_passed": True,
        "tests_passed": True,
        "error": None,
        "exit_code": 0,
    }
    with_new = {**legacy, "cut_tries": [{"attempt": 1, "kind": "signal", "summary": "SIGTERM"}]}
    assert read_container_resolver_result(legacy, 0, "abc123") == read_container_resolver_result(with_new, 0, "abc123")
