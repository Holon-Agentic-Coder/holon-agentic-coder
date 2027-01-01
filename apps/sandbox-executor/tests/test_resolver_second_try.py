from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import json
import os
import subprocess
import sys
import time
import types
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.acceptance_contract import acceptance_request
from sandbox_executor.budgets import BudgetBreach, StageTimer
from sandbox_executor.entrypoint import acceptance_check, resolver_second_try, review_loop, review_loop_resolver
from sandbox_executor.entrypoint.resolver_second_try import (
    PartialCopyError,
    ResolverSecondTry,
    TurnCutCause,
    TurnEndSnapshot,
    TurnProcessTracker,
    build_second_try_prompt,
    classify_turn_cut_cause,
)
from sandbox_executor.entrypoint.resolver_second_try_support import save_partial_copy
from sandbox_executor.entrypoint.review_loop_resolver import ResolverTurnError, _ResolverTurnAttempt
from sandbox_executor.resolver_result import RESOLVER_RESULT_MARKER, read_container_resolver_result
from sandbox_executor.turns import TurnResult

from tests.flow.helpers import _git
from tests.leak_assertions import make_gh_probe


class _StubRunner:
    def __init__(self, cmd: list[str] | None = None) -> None:
        self.cmd = cmd or ["fake-agent"]

    def build_command(self, prompt: str, model: str) -> list[str]:
        return [*self.cmd, model, prompt]


def _init_repo(tmp_path: Path, name: str = "repo", branch: str = "feat-branch") -> Path:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", branch)
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("value = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo


def _write_findings(path: Path, findings: list[dict[str, Any]] | None = None) -> Path:
    rows = findings or [
        {
            "id": "FIND-001",
            "severity": "important",
            "path": "src/app.py",
            "line": 1,
            "summary": "Fix value in src/app.py",
            "suggested_fix": "Set value = 2",
        },
        {
            "id": "FIND-002",
            "severity": "nit",
            "path": "src/app.py",
            "line": 1,
            "summary": "Keep helper clean",
            "suggested_fix": "Add helper.py",
        },
    ]
    path.write_text(json.dumps({"findings": rows}), encoding="utf-8")
    return path


def _resolver_args(result_file: Path, branch: str = "feat-branch", iteration: int = 1) -> argparse.Namespace:
    return argparse.Namespace(
        findings_file=None,
        result_file=str(result_file),
        iteration=iteration,
        dry_run=False,
        target=branch,
        json=False,
    )


def _patch_uv(monkeypatch: pytest.MonkeyPatch, repo: Path, *, fail_if_contains: str | None = None) -> None:
    real_run = review_loop.run_cmd

    def _run(args: list[str], *positional: Any, **options: Any) -> subprocess.CompletedProcess[str]:
        if args[0] != "uv":
            return real_run(args, *positional, **options)
        if fail_if_contains and args[-1] != "lint":
            text = (repo / "src" / "app.py").read_text(encoding="utf-8")
            if fail_if_contains in text:
                return subprocess.CompletedProcess(
                    args, 1, "FAILED tests/test_app.py::test_val - AssertionError\n1 failed in 0.1s", ""
                )
        return subprocess.CompletedProcess(args, 0, "1 passed in 0.1s", "")

    monkeypatch.setattr(review_loop, "run_cmd", _run)


def _run_mode(repo: Path, result_file: Path, branch: str = "feat-branch", iteration: int = 1) -> dict[str, Any]:
    args = _resolver_args(result_file, branch=branch, iteration=iteration)
    with contextlib.suppress(SystemExit):
        review_loop._run_resolver_mode(args, str(repo), branch, "fake-agent", "fake-model")
    return json.loads(result_file.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "case",
    [
        (TurnResult(returncode=-15, breach=BudgetBreach("turn", "stall", 90.0, 91.2), stderr="idle"), "stall", "90s"),
        (TurnResult(returncode=-15, breach=BudgetBreach("turn", "turn", 600.0, 601.0), stderr="busy"), "turn", "600s"),
        (TurnResult(returncode=-9, stderr="killed"), "signal", "SIGKILL"),
        (TurnResult(returncode=-15, stderr="terminated"), "signal", "SIGTERM"),
        (TurnResult(returncode=137, stderr="killed 137"), "signal", "SIGKILL"),
        (TurnResult(returncode=143, stderr="terminated 143"), "signal", "SIGTERM"),
    ],
)
def test_second_try_succeeds_for_every_cut_off_kind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: tuple[TurnResult, str, str],
) -> None:
    first_result, expected_kind, expected_marker = case
    repo = _init_repo(tmp_path)
    result_file = _write_findings(tmp_path / "result.json")
    _patch_uv(monkeypatch, repo)
    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a: _StubRunner())
    monkeypatch.setattr(review_loop_resolver, "_cgroup_dir", str(tmp_path / "no-cgroup"))
    prompts: list[str] = []
    seen_on_try2: dict[str, str] = {}

    def _fake_run_turn(cmd: list[str], cwd: str | None = None, **_kw: Any) -> TurnResult:
        prompts.append(cmd[-1])
        disp_path = repo / ".holon" / "review" / "iter-1" / "dispositions.json"
        if len(prompts) == 1:
            (repo / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")
            (repo / "src" / "helper.py").write_text("helper = 1\n", encoding="utf-8")
            return first_result
        seen_on_try2["app"] = (repo / "src" / "app.py").read_text(encoding="utf-8")
        seen_on_try2["helper"] = (repo / "src" / "helper.py").read_text(encoding="utf-8")
        (repo / "src" / "app.py").write_text("value = 3\n", encoding="utf-8")
        disp_path.parent.mkdir(parents=True, exist_ok=True)
        disp_path.write_text(
            json.dumps([{"id": "FIND-001", "disposition": "applied"}, {"id": "FIND-002", "disposition": "applied"}]),
            encoding="utf-8",
        )
        return TurnResult(returncode=0)

    monkeypatch.setattr(review_loop_resolver, "run_turn", _fake_run_turn)
    outcome = _run_mode(repo, result_file)
    err_log = capsys.readouterr().err

    assert len(prompts) == 2
    assert seen_on_try2 == {"app": "value = 2\n", "helper": "helper = 1\n"}
    assert outcome["exit_code"] == 0
    assert outcome["tests_passed"] is True
    assert len(outcome["cut_turns"]) == 1
    cut = outcome["cut_turns"][0]
    assert cut["kind"] == expected_kind
    assert expected_marker in cut["reason"]
    assert expected_marker in err_log
    patch_path = Path(cut["patch_path"])
    assert patch_path.is_file()
    assert patch_path.parent.name == "holon-resolver-partial"
    assert "FIND-001" in prompts[1] and "FIND-002" in prompts[1]
    assert "src/app.py" in prompts[1] and "src/helper.py" in prompts[1]
    assert str(patch_path) in prompts[1]
    assert "not tested" in prompts[1].lower()
    assert "passed the tests" not in prompts[1].lower()
    assert _git(repo, "show", "HEAD:src/app.py") == "value = 3"


def test_real_child_process_ended_by_signal_gets_second_try(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path)
    result_file = _write_findings(tmp_path / "result.json")
    _patch_uv(monkeypatch, repo)
    monkeypatch.setattr(review_loop_resolver, "_cgroup_dir", str(tmp_path / "no-cgroup"))
    marker = tmp_path / "try_count"
    script = tmp_path / "fake_agent.py"
    script.write_text(
        "import json, os, signal, sys\n"
        "from pathlib import Path\n"
        f"marker = Path({str(marker)!r})\n"
        f"repo = Path({str(repo)!r})\n"
        "count = int(marker.read_text()) + 1 if marker.exists() else 1\n"
        "marker.write_text(str(count))\n"
        "if count == 1:\n"
        "    (repo / 'src' / 'app.py').write_text('value = 2\\n')\n"
        "    os.kill(os.getpid(), signal.SIGTERM)\n"
        "assert (repo / 'src' / 'app.py').read_text() == 'value = 2\\n'\n"
        "(repo / 'src' / 'app.py').write_text('value = 4\\n')\n"
        "d = repo / '.holon' / 'review' / 'iter-1' / 'dispositions.json'\n"
        "d.parent.mkdir(parents=True, exist_ok=True)\n"
        "rows = [{'id': 'FIND-001', 'disposition': 'applied'}, {'id': 'FIND-002', 'disposition': 'applied'}]\n"
        "d.write_text(json.dumps(rows))\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a: _StubRunner([sys.executable, str(script)]))

    outcome = _run_mode(repo, result_file)

    assert marker.read_text(encoding="utf-8") == "2"
    assert outcome["exit_code"] == 0
    assert outcome["cut_turns"][0]["signal_name"] == "SIGTERM"
    assert _git(repo, "show", "HEAD:src/app.py") == "value = 4"


def test_first_try_with_no_edits_still_gets_second_try(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path)
    result_file = _write_findings(tmp_path / "result.json")
    _patch_uv(monkeypatch, repo)
    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a: _StubRunner())
    calls = 0

    def _fake_run_turn(cmd: list[str], **_kw: Any) -> TurnResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            return TurnResult(returncode=-15, stderr="cut before editing")
        (repo / "src" / "app.py").write_text("value = 9\n", encoding="utf-8")
        disp = repo / ".holon" / "review" / "iter-1" / "dispositions.json"
        disp.parent.mkdir(parents=True, exist_ok=True)
        disp.write_text(
            json.dumps([{"id": "FIND-001", "disposition": "applied"}, {"id": "FIND-002", "disposition": "applied"}]),
            encoding="utf-8",
        )
        return TurnResult(returncode=0)

    monkeypatch.setattr(review_loop_resolver, "run_turn", _fake_run_turn)
    outcome = _run_mode(repo, result_file)

    assert calls == 2
    assert outcome["exit_code"] == 0
    assert outcome["cut_turns"][0]["patch_path"] is None


def test_second_try_leaving_red_test_is_not_committed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path)
    pre_head = _git(repo, "rev-parse", "HEAD")
    result_file = _write_findings(tmp_path / "result.json")
    _patch_uv(monkeypatch, repo, fail_if_contains="broken")
    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a: _StubRunner())
    calls = 0

    def _fake_run_turn(cmd: list[str], **_kw: Any) -> TurnResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            (repo / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")
            return TurnResult(returncode=-15)
        (repo / "src" / "app.py").write_text("broken = True\n", encoding="utf-8")
        disp = repo / ".holon" / "review" / "iter-1" / "dispositions.json"
        disp.parent.mkdir(parents=True, exist_ok=True)
        disp.write_text(
            json.dumps([{"id": "FIND-001", "disposition": "applied"}, {"id": "FIND-002", "disposition": "applied"}]),
            encoding="utf-8",
        )
        return TurnResult(returncode=0)

    monkeypatch.setattr(review_loop_resolver, "run_turn", _fake_run_turn)
    outcome = _run_mode(repo, result_file)

    assert outcome["exit_code"] == 1
    assert outcome["tests_passed"] is False
    assert _git(repo, "rev-parse", "HEAD") == pre_head


def test_local_commit_from_first_try_stays_and_is_named_in_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    result_file = _write_findings(tmp_path / "result.json")
    _patch_uv(monkeypatch, repo)
    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a: _StubRunner())
    prompts: list[str] = []

    def _fake_run_turn(cmd: list[str], **_kw: Any) -> TurnResult:
        prompts.append(cmd[-1])
        if len(prompts) == 1:
            (repo / "src" / "committed.py").write_text("x = 1\n", encoding="utf-8")
            _git(repo, "add", "src/committed.py")
            _git(repo, "commit", "-m", "partial commit")
            (repo / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")
            return TurnResult(returncode=143)
        disp = repo / ".holon" / "review" / "iter-1" / "dispositions.json"
        disp.parent.mkdir(parents=True, exist_ok=True)
        disp.write_text(
            json.dumps([{"id": "FIND-001", "disposition": "applied"}, {"id": "FIND-002", "disposition": "applied"}]),
            encoding="utf-8",
        )
        return TurnResult(returncode=0)

    monkeypatch.setattr(review_loop_resolver, "run_turn", _fake_run_turn)
    outcome = _run_mode(repo, result_file)

    assert outcome["exit_code"] == 0
    assert "src/committed.py" in prompts[1]
    assert "src/app.py" in prompts[1]
    assert _git(repo, "show", "HEAD:src/committed.py") == "x = 1"


def test_single_budget_across_first_and_repair_turns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path)
    result_file = _write_findings(tmp_path / "result.json")
    _patch_uv(monkeypatch, repo, fail_if_contains="broken")
    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a: _StubRunner())
    calls = 0

    def _fake_run_turn(cmd: list[str], **_kw: Any) -> TurnResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            (repo / "src" / "app.py").write_text("broken = 1\n", encoding="utf-8")
            return TurnResult(returncode=-15)
        if calls == 2:
            disp = repo / ".holon" / "review" / "iter-1" / "dispositions.json"
            disp.parent.mkdir(parents=True, exist_ok=True)
            disp.write_text(
                json.dumps(
                    [{"id": "FIND-001", "disposition": "applied"}, {"id": "FIND-002", "disposition": "applied"}]
                ),
                encoding="utf-8",
            )
            return TurnResult(returncode=0)
        return TurnResult(returncode=-15)

    monkeypatch.setattr(review_loop_resolver, "run_turn", _fake_run_turn)
    outcome = _run_mode(repo, result_file)

    assert calls == 3
    assert outcome["exit_code"] == 1
    assert len(outcome["cut_turns"]) == 2


def test_repair_turn_gets_second_try_when_first_turn_did_not_use_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    result_file = _write_findings(tmp_path / "result.json")
    _patch_uv(monkeypatch, repo, fail_if_contains="broken")
    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a: _StubRunner())
    calls = 0

    def _fake_run_turn(cmd: list[str], **_kw: Any) -> TurnResult:
        nonlocal calls
        calls += 1
        disp = repo / ".holon" / "review" / "iter-1" / "dispositions.json"
        disp.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            [{"id": "FIND-001", "disposition": "applied"}, {"id": "FIND-002", "disposition": "applied"}]
        )
        if calls == 1:
            (repo / "src" / "app.py").write_text("broken = 1\n", encoding="utf-8")
            disp.write_text(payload, encoding="utf-8")
            return TurnResult(returncode=0)
        if calls == 2:
            return TurnResult(returncode=143)
        (repo / "src" / "app.py").write_text("value = 7\n", encoding="utf-8")
        disp.write_text(payload, encoding="utf-8")
        return TurnResult(returncode=0)

    monkeypatch.setattr(review_loop_resolver, "run_turn", _fake_run_turn)
    outcome = _run_mode(repo, result_file)

    assert calls == 3
    assert outcome["exit_code"] == 0
    assert len(outcome["cut_turns"]) == 1


def test_two_cut_tries_never_start_third_try_and_preserve_copy_and_both_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    pre_head = _git(repo, "rev-parse", "HEAD")
    result_file = _write_findings(tmp_path / "result.json")
    _patch_uv(monkeypatch, repo)
    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a: _StubRunner())
    calls = 0

    def _fake_run_turn(cmd: list[str], **_kw: Any) -> TurnResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            (repo / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")
            return TurnResult(returncode=-15, stderr="first cut")
        return TurnResult(returncode=137, stderr="second cut")

    monkeypatch.setattr(review_loop_resolver, "run_turn", _fake_run_turn)
    outcome = _run_mode(repo, result_file)

    assert calls == 2
    assert outcome["exit_code"] == 1
    assert _git(repo, "rev-parse", "HEAD") == pre_head
    assert "SIGTERM" in outcome["error"]
    assert "SIGKILL" in outcome["error"]
    patch_path = Path(outcome["cut_turns"][0]["patch_path"])
    assert patch_path.is_file()
    assert str(patch_path) in outcome["error"]


@pytest.mark.parametrize(
    ("elapsed", "budget", "expected_calls"),
    [
        (10.0, 60.0, 2),
        (60.0, 60.0, 1),
        (999.0, None, 2),
    ],
)
def test_stage_timer_gating_with_stand_in_clock(
    tmp_path: Path, elapsed: float, budget: float | None, expected_calls: int
) -> None:
    repo = _init_repo(tmp_path)
    now = [0.0]
    timer = StageTimer("review", budget, clock=lambda: now[0])
    calls = 0

    def _wrapped(_prompt: str) -> tuple[_ResolverTurnAttempt, dict[str, Any] | None, list[dict[str, Any]]]:
        nonlocal calls
        calls += 1
        if calls == 1:
            now[0] = elapsed
            cause = TurnCutCause("signal", 5.0, "", "ended by signal SIGTERM (code -15)", -15, "SIGTERM")
            return _ResolverTurnAttempt([], "Resolver turn failed: cut", "", turn_cause=cause), None, []
        return _ResolverTurnAttempt([{"id": "FIND-001", "disposition": "applied"}], None, ""), None, []

    controller = ResolverSecondTry(str(repo), "feat-branch", 1, _git(repo, "rev-parse", "HEAD"), _wrapped, timer=timer)
    controller.take_turn("prompt")
    assert calls == expected_calls


@pytest.mark.parametrize(
    "turn_result",
    [
        TurnResult(returncode=-15, breach=BudgetBreach("review", "stage", 600.0, 601.0)),
        TurnResult(returncode=1, stderr="ordinary failure"),
        TurnResult(returncode=2, stderr="ordinary failure 2"),
        TurnResult(returncode=127, stderr="not found"),
        TurnResult(returncode=0, stdout="no dispositions written"),
    ],
)
def test_non_eligible_ends_do_not_start_second_try(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, turn_result: TurnResult
) -> None:
    repo = _init_repo(tmp_path)
    result_file = _write_findings(tmp_path / "result.json")
    _patch_uv(monkeypatch, repo)
    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a: _StubRunner())
    calls = 0

    def _fake_run_turn(cmd: list[str], **_kw: Any) -> TurnResult:
        nonlocal calls
        calls += 1
        return turn_result

    monkeypatch.setattr(review_loop_resolver, "run_turn", _fake_run_turn)
    outcome = _run_mode(repo, result_file)

    assert calls == 1
    assert outcome["exit_code"] == 1


def test_usage_limit_parks_instead_of_starting_second_try(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path)
    result_file = _write_findings(tmp_path / "result.json")
    _patch_uv(monkeypatch, repo)
    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a: _StubRunner())
    monkeypatch.setattr(review_loop_resolver, "step_down_for_quota", lambda *_a, **_kw: None)
    calls = 0

    def _fake_run_turn(cmd: list[str], **_kw: Any) -> TurnResult:
        nonlocal calls
        calls += 1
        return TurnResult(returncode=1, stderr="You've hit your session limit")

    monkeypatch.setattr(review_loop_resolver, "run_turn", _fake_run_turn)
    outcome = _run_mode(repo, result_file)

    assert calls == 1
    assert outcome["exit_code"] == 1
    assert "quota_park" in outcome


def test_head_refused_blocks_second_try(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path)
    result_file = _write_findings(tmp_path / "result.json")
    _patch_uv(monkeypatch, repo)
    calls = 0

    @contextlib.contextmanager
    def _refusing_guard(*_a: Any, **_kw: Any) -> Any:
        class _Guard:
            refused = True
            outcome = types.SimpleNamespace(message="HEAD moved off branch")

        yield _Guard()

    def _fake_agent(*_a: Any) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        cause = TurnCutCause("signal", 3.0, "", "ended by signal SIGTERM (code -15)", -15, "SIGTERM")
        raise ResolverTurnError("Resolver agent exited with code -15 (SIGTERM) after 3s", turn_cause=cause)

    monkeypatch.setattr(review_loop, "head_guard", _refusing_guard)
    monkeypatch.setattr(review_loop, "_run_resolver_agent", _fake_agent)
    outcome = _run_mode(repo, result_file)

    assert calls == 1
    assert outcome["exit_code"] == 1


def test_copy_write_failure_blocks_second_try(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path)
    result_file = _write_findings(tmp_path / "result.json")
    _patch_uv(monkeypatch, repo)
    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a: _StubRunner())
    monkeypatch.setattr(
        resolver_second_try, "save_partial_copy", lambda *_a: (_ for _ in ()).throw(PartialCopyError("disk full"))
    )
    calls = 0

    def _fake_run_turn(cmd: list[str], **_kw: Any) -> TurnResult:
        nonlocal calls
        calls += 1
        (repo / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")
        return TurnResult(returncode=-15)

    monkeypatch.setattr(review_loop_resolver, "run_turn", _fake_run_turn)
    outcome = _run_mode(repo, result_file)

    assert calls == 1
    assert outcome["exit_code"] == 1


def test_partial_copy_in_linked_worktree_leaves_real_index_untouched(tmp_path: Path) -> None:
    main_repo = _init_repo(tmp_path, name="main-repo", branch="main")
    wt = tmp_path / "linked-wt"
    _git(main_repo, "worktree", "add", "-b", "wt-branch", str(wt))
    (wt / "src" / "app.py").write_text("value = 42\n", encoding="utf-8")
    (wt / "src" / "brand_new.py").write_text("new = True\n", encoding="utf-8")

    patch_path = Path(save_partial_copy(str(wt), 1, ["src/app.py", "src/brand_new.py"]))

    assert patch_path.is_file()
    assert patch_path.parent.name == "holon-resolver-partial"
    assert _git(wt, "diff", "--cached", "--name-only") == ""
    content = patch_path.read_text(encoding="utf-8")
    assert "src/app.py" in content and "src/brand_new.py" in content


def test_oom_delta_classification_and_unreadable_cgroup(tmp_path: Path) -> None:
    cgroup = tmp_path / "cgroup"
    cgroup.mkdir()
    (cgroup / "memory.events").write_text("low 0\noom_kill 1\n", encoding="utf-8")
    (cgroup / "memory.max").write_text(str(4096 * 1024 * 1024), encoding="utf-8")

    no_kill = classify_turn_cut_cause(TurnEndSnapshot(10.0, "", -9, oom_before=0, oom_after=0, cgroup_dir=str(cgroup)))
    assert no_kill.kind == "signal" and "memory" not in no_kill.description.lower()

    earlier_kill = classify_turn_cut_cause(
        TurnEndSnapshot(10.0, "", -9, oom_before=1, oom_after=1, cgroup_dir=str(cgroup))
    )
    assert earlier_kill.kind == "signal" and "memory" not in earlier_kill.description.lower()

    during_kill = classify_turn_cut_cause(
        TurnEndSnapshot(10.0, "", 137, oom_before=0, oom_after=1, cgroup_dir=str(cgroup))
    )
    assert during_kill.kind == "oom"
    assert "memory" in during_kill.description.lower()
    assert "4096 MiB" in during_kill.description
    oom_prompt = build_second_try_prompt("Task", during_kill, ["src/app.py"], "/tmp/p.patch")
    assert "not run many commands at a time" in oom_prompt

    missing_cgroup = classify_turn_cut_cause(
        TurnEndSnapshot(10.0, "", -9, oom_before=0, oom_after=1, cgroup_dir=str(tmp_path / "missing"))
    )
    assert missing_cgroup.kind == "oom" and missing_cgroup.memory_limit_mib is None


def test_secret_in_cut_try_output_is_redacted_in_log_and_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _init_repo(tmp_path)
    result_file = _write_findings(tmp_path / "result.json")
    _patch_uv(monkeypatch, repo)
    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a: _StubRunner())
    secret = make_gh_probe()
    calls = 0

    def _fake_run_turn(cmd: list[str], **_kw: Any) -> TurnResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            return TurnResult(returncode=143, stderr=f"token={secret}")
        (repo / "src" / "app.py").write_text("value = 5\n", encoding="utf-8")
        disp = repo / ".holon" / "review" / "iter-1" / "dispositions.json"
        disp.parent.mkdir(parents=True, exist_ok=True)
        disp.write_text(
            json.dumps([{"id": "FIND-001", "disposition": "applied"}, {"id": "FIND-002", "disposition": "applied"}]),
            encoding="utf-8",
        )
        return TurnResult(returncode=0)

    monkeypatch.setattr(review_loop_resolver, "run_turn", _fake_run_turn)
    outcome = _run_mode(repo, result_file)
    err_log = capsys.readouterr().err

    assert secret not in err_log
    assert secret not in json.dumps(outcome)
    assert "SIGTERM" in outcome["cut_turns"][0]["reason"]


def test_process_cleanup_terminates_group_and_detached_children_only(tmp_path: Path) -> None:
    marker_group = tmp_path / "late_group.txt"
    marker_detached = tmp_path / "late_detached.txt"
    ready_file = tmp_path / "pids.json"
    agent_script = tmp_path / "spawn_children.py"
    child_group = f"import time; from pathlib import Path; time.sleep(0.5); Path({str(marker_group)!r}).write_text('x')"
    child_detached = (
        f"import time; from pathlib import Path; time.sleep(0.5); Path({str(marker_detached)!r}).write_text('x')"
    )
    agent_script.write_text(
        "import json, subprocess, sys, time\n"
        "from pathlib import Path\n"
        f"g = subprocess.Popen([sys.executable, '-c', {child_group!r}])\n"
        f"d = subprocess.Popen([sys.executable, '-c', {child_detached!r}], start_new_session=True)\n"
        f"Path({str(ready_file)!r}).write_text(json.dumps({{'group': g.pid, 'detached': d.pid}}))\n"
        "time.sleep(1.5)\n",
        encoding="utf-8",
    )
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1.5)"], start_new_session=True)
    tracker = TurnProcessTracker()
    agent = tracker.popen_factory([sys.executable, str(agent_script)], start_new_session=True)
    try:
        deadline = time.monotonic() + 1.5
        while not ready_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        child_pids = json.loads(ready_file.read_text(encoding="utf-8"))
        tracker.child_lister(agent.pid)
        # why: verify own PID/PGID and parent PID/PGID are always protected even if recorded.
        tracker._record_pid(os.getpid())
        tracker._record_pid(os.getppid())
        tracker.terminate_tracked_processes(grace_seconds=0.3)
        time.sleep(0.6)

        assert not marker_group.exists()
        assert not marker_detached.exists()
        assert unrelated.poll() is None
        for pid in (agent.pid, child_pids["group"], child_pids["detached"]):
            with contextlib.suppress(ChildProcessError, OSError):
                os.waitpid(pid, os.WNOHANG)
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
    finally:
        with contextlib.suppress(OSError):
            unrelated.kill()
            unrelated.wait(timeout=1.0)
        with contextlib.suppress(OSError):
            agent.kill()
            agent.wait(timeout=1.0)


def test_concurrent_resolvers_have_independent_second_tries_and_copies(tmp_path: Path) -> None:
    repo_a = _init_repo(tmp_path, name="repo-a", branch="branch-a")
    repo_b = _init_repo(tmp_path, name="repo-b", branch="branch-b")

    def _run_one(repo: Path, branch: str, marker: str) -> tuple[int, list[dict[str, Any]]]:
        calls = 0

        def _wrapped(_prompt: str) -> tuple[_ResolverTurnAttempt, dict[str, Any] | None, list[dict[str, Any]]]:
            nonlocal calls
            calls += 1
            if calls == 1:
                (repo / "src" / "app.py").write_text(f"value = {marker!r}\n", encoding="utf-8")
                cause = TurnCutCause("signal", 2.0, "", "ended by signal SIGTERM (code -15)", -15, "SIGTERM")
                return _ResolverTurnAttempt([], "Resolver turn failed: cut", "", turn_cause=cause), None, []
            return _ResolverTurnAttempt([{"id": "FIND-001", "disposition": "applied"}], None, ""), None, []

        ctrl = ResolverSecondTry(str(repo), branch, 1, _git(repo, "rev-parse", "HEAD"), _wrapped)
        attempt, _, _ = ctrl.take_turn("prompt")
        assert attempt.error is None
        return calls, ctrl.cut_turns

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        fa = pool.submit(_run_one, repo_a, "branch-a", "A")
        fb = pool.submit(_run_one, repo_b, "branch-b", "B")
        calls_a, cuts_a = fa.result()
        calls_b, cuts_b = fb.result()

    assert (calls_a, calls_b) == (2, 2)
    assert cuts_a[0]["patch_path"] != cuts_b[0]["patch_path"]
    assert Path(cuts_a[0]["patch_path"]).is_file()
    assert Path(cuts_b[0]["patch_path"]).is_file()


def test_acceptance_check_starts_no_second_try(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path)
    head_sha = _git(repo, "rev-parse", "HEAD")
    req_file = tmp_path / "acceptance_req.json"
    result_file = tmp_path / "acceptance.json"
    req_file.write_text(
        json.dumps(acceptance_request(("c1",), "diff --git a/src/app.py b/src/app.py\n", head_sha)),
        encoding="utf-8",
    )
    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a: _StubRunner())
    calls = 0

    def _fake_run_turn(cmd: list[str], **_kw: Any) -> TurnResult:
        nonlocal calls
        calls += 1
        return TurnResult(returncode=-15, stderr="killed")

    monkeypatch.setattr(review_loop_resolver, "run_turn", _fake_run_turn)
    args = argparse.Namespace(
        acceptance_request_file=str(req_file),
        result_file=str(result_file),
        target="feat-branch",
        json=False,
    )
    code = acceptance_check.run(args, str(repo), "fake-agent", "fake-model", "feat-branch")

    assert calls == 1
    assert code == 1


def test_result_reader_accepts_legacy_and_cut_turns_payloads() -> None:
    legacy = {
        RESOLVER_RESULT_MARKER: True,
        "dispositions": [{"id": "FIND-001", "disposition": "applied"}],
        "head_sha": "abc123",
        "lint_passed": True,
        "tests_passed": True,
        "error": None,
    }
    with_cuts = {**legacy, "cut_turns": [{"try_number": 1, "kind": "signal", "reason": "SIGTERM"}]}
    assert read_container_resolver_result(legacy, 0, "base") == read_container_resolver_result(with_cuts, 0, "base")
