from __future__ import annotations

import contextlib
import io
import logging
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor import turn_process_table, turn_streams, turn_supervision, turns
from sandbox_executor.budgets import DEFAULT_TURN_SECONDS, BudgetBreach, StageTimer, TurnBudgets
from sandbox_executor.cli import _run_docker, run_docker_container
from sandbox_executor.flow import probe_ci_checks
from sandbox_executor.turn_supervision import build_turn_env, silence_window
from sandbox_executor.turns import (
    TurnConfig,
    TurnRequest,
    run_turn,
)

from tests import test_turn_supervisor
from tests.test_turn_supervisor import CHILD_PID, MINUTE, FakeClock, Harness, TickStream


def _fake_proc(stdout: bytes = b"") -> SimpleNamespace:
    return SimpleNamespace(
        stdout=io.BytesIO(stdout),
        stderr=io.BytesIO(b""),
        returncode=0,
        poll=lambda: 0,
        wait=lambda: 0,
        pid=9999,
    )


def _recording_popen_factory(
    stdout: bytes = b"",
) -> tuple[Callable[..., SimpleNamespace], list[tuple[list[str], dict[str, object]]]]:
    calls: list[tuple[list[str], dict[str, object]]] = []

    def factory(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        calls.append((cmd, kwargs))
        return _fake_proc(stdout=stdout)

    return factory, calls


class TestTurnExecutionEnvironment:
    def test_build_turn_env_default_injects_docker_cli_hints(self) -> None:
        env = build_turn_env()
        assert "DOCKER_CLI_HINTS" in env
        assert env["DOCKER_CLI_HINTS"] == "false"
        if "PATH" in os.environ:
            assert env["PATH"] == os.environ["PATH"]

    def test_build_turn_env_preserves_and_merges_custom_env(self) -> None:
        caller_env = {"MY_CUSTOM_VAR": "custom_value_42", "ANOTHER_KEY": "sample"}
        effective_env = build_turn_env(caller_env)
        assert effective_env["MY_CUSTOM_VAR"] == "custom_value_42"
        assert effective_env["ANOTHER_KEY"] == "sample"
        assert effective_env["DOCKER_CLI_HINTS"] == "false"
        assert "DOCKER_CLI_HINTS" not in caller_env

    def test_run_turn_injects_docker_cli_hints_default(self) -> None:
        factory, calls = _recording_popen_factory()

        result = run_turn(
            ["echo", "hello"],
            env=None,
            popen_factory=factory,
            clock=lambda: 0.0,
            sleeper=lambda _: None,
            tool_sampler=None,
            child_lister=None,
        )

        assert result.returncode == 0
        assert len(calls) == 1
        passed_env = calls[0][1].get("env")
        assert isinstance(passed_env, dict)
        assert passed_env.get("DOCKER_CLI_HINTS") == "false"

    def test_run_turn_preserves_and_merges_custom_env(self) -> None:
        factory, calls = _recording_popen_factory()

        custom_env = {"MY_VAR": "value123"}
        result = run_turn(
            ["echo", "hello"],
            env=custom_env,
            popen_factory=factory,
            clock=lambda: 0.0,
            sleeper=lambda _: None,
            tool_sampler=None,
            child_lister=None,
        )

        assert result.returncode == 0
        assert len(calls) == 1
        passed_env = calls[0][1].get("env")
        assert isinstance(passed_env, dict)
        assert passed_env.get("MY_VAR") == "value123"
        assert passed_env.get("DOCKER_CLI_HINTS") == "false"

    def test_cli_docker_helpers_propagate_cli_hints(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

        def fake_run(*args: object, **kwargs: object) -> SimpleNamespace:
            calls.append((args, kwargs))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(subprocess, "run", fake_run)

        _run_docker("ps")
        assert calls
        docker_call_kwargs = calls[-1][1]
        assert "env" in docker_call_kwargs
        docker_env = docker_call_kwargs["env"]
        assert isinstance(docker_env, dict)
        assert docker_env.get("DOCKER_CLI_HINTS") == "false"

        calls.clear()
        monkeypatch.setattr(shutil, "which", lambda _cmd: "/usr/bin/docker")
        monkeypatch.setattr("sandbox_executor.cli.git_flow.sandbox_worktree_mounts", lambda *_a, **_kw: [])
        monkeypatch.setattr("sandbox_executor.launcher.mounts.get_agent_session_mounts", lambda *_a, **_kw: [])

        code = run_docker_container(
            "planner",
            "holon/agent-antigravity",
            ["branch", "agent", "model"],
            agent_id="antigravity",
            target_worktree="/tmp/worktree",
        )
        assert code == 0
        assert calls
        container_cmd = calls[-1][0][0]
        container_env = calls[-1][1].get("env")

        assert isinstance(container_cmd, list)
        assert "-e" in container_cmd
        assert "DOCKER_CLI_HINTS=false" in container_cmd
        assert isinstance(container_env, dict)
        assert container_env.get("DOCKER_CLI_HINTS") == "false"

    def test_non_zero_exit_error_logging_cleanliness(self, monkeypatch: pytest.MonkeyPatch) -> None:
        gordon_hint = "What's next: Debug this container error with Gordon -> docker ai ..."
        error_message = "container execution failed: process returned exit code 1"

        def fake_run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                args=["docker", "run"],
                returncode=1,
                stdout="",
                stderr=error_message,
            )

        monkeypatch.setattr(subprocess, "run", fake_run)
        res = _run_docker("run", "fake_image")
        assert res.returncode == 1
        assert gordon_hint not in res.stderr
        assert "docker ai" not in res.stderr

    def test_flow_subprocess_environments_contain_docker_cli_hints(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[dict[str, object]] = []

        def fake_run(*_args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(kwargs)
            return subprocess.CompletedProcess(
                args=["gh", "pr", "checks"],
                returncode=0,
                stdout="[]",
                stderr="",
            )

        monkeypatch.setattr(shutil, "which", lambda _cmd: "/usr/bin/gh")
        monkeypatch.setattr(subprocess, "run", fake_run)

        probe_ci_checks(".", "dummy-branch")
        assert calls
        passed_env = calls[-1].get("env")
        assert isinstance(passed_env, dict)
        assert passed_env.get("DOCKER_CLI_HINTS") == "false"


class TestUnlimitedTurnSupervision:
    def _progressing(self, harness: Harness, tmp_path: Path, every: int = MINUTE) -> str:
        path = tmp_path / "notes.md"

        def grow(now: float) -> None:
            if int(now) % every == 0:
                with path.open("a", encoding="utf-8") as handle:
                    handle.write(f"section at {now}\n")

        harness.on_tick = grow
        return str(path)

    def test_progressing_runner_past_an_hour_is_never_stopped_when_unlimited(self, tmp_path: Path) -> None:
        h = Harness(exit_at=3 * 3600)
        path = self._progressing(h, tmp_path)
        timer = StageTimer("execute", None, clock=h.clock)
        result = h.run(turn=None, stall=90, watch_path=path, stage_timer=timer)
        assert result.breach is None
        assert h.signals == []
        assert h.clock.now >= 3 * 3600

    def test_streaming_runner_that_goes_silent_is_still_stalled(self) -> None:
        stream = TickStream()
        h = Harness(exit_at=None, stdout=stream)
        h.on_tick = lambda now: stream.feed(b"tok ") if now <= 60 else None
        timer = StageTimer("execute", None, clock=h.clock)
        result = h.run(turn=None, stall=90, stage_timer=timer)
        assert result.breach is not None
        assert result.breach.budget_name == "stall"
        assert result.breach.budget_seconds == 90
        assert h.clock.now < 60 + 120
        assert h.signals == [(CHILD_PID, signal.SIGTERM)]

    def test_finite_turn_limit_still_fires_under_an_unlimited_stage(self, tmp_path: Path) -> None:
        stream = TickStream()
        h = Harness(exit_at=None, stdout=stream)
        h.on_tick = lambda _now: stream.feed(b"tok ")
        timer = StageTimer("execute", None, clock=h.clock)
        result = h.run(turn=300, stall=90, watch_path=str(tmp_path / "plan.md"), stage_timer=timer)
        assert result.breach is not None
        assert result.breach.budget_name == "turn"
        assert h.clock.now < 400

    def test_non_streaming_silence_window_falls_back_to_the_default_turn(self) -> None:
        assert silence_window(TurnBudgets(turn_seconds=None, stall_seconds=90), streaming=False) == 3600
        assert silence_window(TurnBudgets(turn_seconds=None, stall_seconds=90), streaming=True) == 90
        assert silence_window(TurnBudgets(turn_seconds=300, stall_seconds=90), streaming=False) == 300
        h = Harness(exit_at=None)
        result = h.run(turn=None, stall=90)
        assert result.breach is not None
        assert result.breach.budget_name == "stall"
        assert result.breach.budget_seconds == DEFAULT_TURN_SECONDS
        assert h.clock.now < DEFAULT_TURN_SECONDS + 30


class TestUnlimitedAuthoringTurn:
    def test_resume_runs_under_an_unlimited_stage_however_long_it_ran(self) -> None:
        # why: accessing TestSuperviseAuthoringTurn via module attribute keeps pytest from re-collecting it
        harness = test_turn_supervisor.TestSuperviseAuthoringTurn("test_no_resume_when_stage_has_no_time_left")
        harness.setUp()
        try:
            harness.timer = StageTimer("plan", None, clock=harness.clock)
            harness.clock.now = 30 * 24 * 3600
            stall = BudgetBreach("plan", "stall", 90, 95)
            outcome = harness.supervise([harness.write("# Plan for I-1\n", breach=stall), harness.write(None)])
            assert outcome.follow_up == "resume"
            assert len(outcome.turns) == 2
        finally:
            harness.doCleanups()


class TestBackgroundCommandOnThisHost:
    def test_backgrounded_sleep_is_named_after_the_runner_exits(self, caplog: pytest.LogCaptureFixture) -> None:
        if turn_process_table.process_table() is None:
            pytest.skip("no /proc and no ps on this host")
        spawn = (
            "import subprocess\n"
            "d = subprocess.DEVNULL\n"
            "subprocess.Popen(['sleep', '30'], stdin=d, stdout=d, stderr=d)\n"
        )
        started: list[subprocess.Popen[bytes]] = []

        def popen(cmd: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
            proc = subprocess.Popen(cmd, **kwargs)  # type: ignore[call-overload]
            started.append(proc)
            return proc

        try:
            with caplog.at_level(logging.WARNING, logger="sandbox_executor.turns"):
                result = run_turn(
                    [sys.executable, "-c", spawn],
                    popen_factory=popen,
                    poll_interval=0.05,
                    turn_budgets=TurnBudgets(turn_seconds=15.0, stall_seconds=15.0),
                )
        finally:
            for proc in started:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
        assert result.breach is None
        assert result.returncode == 0
        assert "sleep 30" in result.background_commands
        assert any("background" in rec.getMessage() and "sleep 30" in rec.getMessage() for rec in caplog.records), (
            caplog.records
        )

    def test_backgrounded_sleep_completes_with_redirected_non_tty_output(self, tmp_path: Path) -> None:
        if turn_process_table.process_table() is None:
            pytest.skip("no /proc and no ps on this host")
        stdout_path = tmp_path / "stdout.log"
        stderr_path = tmp_path / "stderr.log"
        child_script = "\n".join(
            [
                "import contextlib, os, signal, subprocess, sys",
                "from sandbox_executor.budgets import TurnBudgets",
                "from sandbox_executor.turns import run_turn",
                "spawn = (",
                "    'import subprocess; d = subprocess.DEVNULL; '",
                "    \"subprocess.Popen(['sleep', '30'], stdin=d, stdout=d, stderr=d)\"",
                ")",
                "started = []",
                "def popen(cmd, **kwargs):",
                "    proc = subprocess.Popen(cmd, **kwargs)",
                "    started.append(proc)",
                "    return proc",
                "try:",
                "    result = run_turn(",
                "        [sys.executable, '-c', spawn],",
                "        popen_factory=popen,",
                "        poll_interval=0.05,",
                "        turn_budgets=TurnBudgets(turn_seconds=15.0, stall_seconds=15.0),",
                "    )",
                "finally:",
                "    for proc in started:",
                "        with contextlib.suppress(ProcessLookupError):",
                "            os.killpg(proc.pid, signal.SIGKILL)",
                "assert result.breach is None, result.breach",
                "assert result.returncode == 0, result.returncode",
                "assert 'sleep 30' in result.background_commands, result.background_commands",
                "sys.stdout.write('completed-non-tty\\n')",
            ]
        )
        with (
            stdout_path.open("w", encoding="utf-8") as out_handle,
            stderr_path.open("w", encoding="utf-8") as err_handle,
        ):
            completed = subprocess.run(
                [sys.executable, "-c", child_script],
                stdin=subprocess.DEVNULL,
                stdout=out_handle,
                stderr=err_handle,
                timeout=30,
                check=False,
            )
        stderr_text = stderr_path.read_text(encoding="utf-8")
        assert completed.returncode == 0, stderr_text
        assert "completed-non-tty" in stdout_path.read_text(encoding="utf-8")


class TestTurnConfigAndRequest:
    def test_turn_config_defaults_and_immutability(self) -> None:
        cfg = TurnConfig()
        assert cfg.stdin_file is None
        assert cfg.turn_budgets is None
        assert cfg.stage_timer is None
        assert cfg.stage == "turn"
        assert cfg.watch_path is None
        assert cfg.watch_tree is None
        assert cfg.cwd is None
        assert cfg.env is None
        assert cfg.poll_interval == turns.POLL_INTERVAL_SECONDS
        assert cfg.grace_seconds == turns.TERMINATION_GRACE_SECONDS
        assert cfg.tool_sampler is turns.descendant_cpu_seconds
        assert cfg.child_lister is turns.descendant_commands
        with pytest.raises(FrozenInstanceError):
            cfg.stage = "plan"  # type: ignore[misc]

    def test_run_turn_with_turn_config_passes_env_cwd_and_hooks(self) -> None:
        factory, calls = _recording_popen_factory(stdout=b"ok\n")
        ticks = iter([10.0, 12.5])
        slept: list[float] = []
        cfg = TurnConfig(
            cwd="/tmp/work",
            env={"CUSTOM_KEY": "abc"},
            clock=lambda: next(ticks),
            sleeper=slept.append,
            popen_factory=factory,
            tool_sampler=None,
            child_lister=None,
        )
        result = run_turn(["echo", "hi"], config=cfg)
        assert result.returncode == 0
        assert result.stdout == "ok\n"
        assert result.elapsed_seconds == 2.5
        assert len(calls) == 1
        call_kwargs = calls[0][1]
        assert call_kwargs["cwd"] == "/tmp/work"
        passed_env = call_kwargs["env"]
        assert isinstance(passed_env, dict)
        assert passed_env["CUSTOM_KEY"] == "abc"
        assert passed_env["DOCKER_CLI_HINTS"] == "false"

    def test_run_turn_with_turn_request_and_keyword_overrides(self) -> None:
        factory, calls = _recording_popen_factory(stdout=b"ok\n")
        base = TurnConfig(
            cwd="/tmp/base",
            env={"BASE": "1"},
            clock=lambda: 0.0,
            sleeper=lambda _: None,
            popen_factory=factory,
            tool_sampler=None,
            child_lister=None,
        )
        request = TurnRequest(cmd=["echo", "req"], config=base)
        result = run_turn(request, cwd="/tmp/override")
        assert result.returncode == 0
        assert calls[0][0] == ["echo", "req"]
        assert calls[0][1]["cwd"] == "/tmp/override"
        passed_env = calls[0][1]["env"]
        assert isinstance(passed_env, dict)
        assert passed_env["DOCKER_CLI_HINTS"] == "false"

        with pytest.raises(TypeError):
            run_turn(["echo", "bad"], config=base, unknown_option=True)

    def test_run_turn_rejects_turn_request_combined_with_config(self) -> None:
        request = TurnRequest(cmd=["echo", "hi"], config=TurnConfig())
        with pytest.raises(TypeError):
            run_turn(request, config=TurnConfig())


class TestDecomposedTurnHelpers:
    def _harness_config(self, h: Harness, **overrides: object) -> TurnConfig:
        return TurnConfig(
            stage="plan",
            clock=h.clock,
            sleeper=h.sleeper,
            popen_factory=h.popen,
            killpg=h.killpg,
            getpgid=h.getpgid,
            tool_sampler=h.tool_sampler,
            child_lister=h.child_lister,
            **overrides,  # type: ignore[arg-type]
        )

    def test_run_turn_enforces_breaches_via_turn_config_and_turn_request(self, tmp_path: Path) -> None:
        stream = TickStream()
        h_turn = Harness(exit_at=None, stdout=stream)
        h_turn.on_tick = lambda _now: stream.feed(b"tok ")
        turn_cfg = self._harness_config(
            h_turn,
            turn_budgets=TurnBudgets(turn_seconds=300, stall_seconds=90),
            watch_path=str(tmp_path / "plan.md"),
        )
        turn_res = run_turn(["agent"], config=turn_cfg)
        assert turn_res.breach is not None
        assert turn_res.breach.budget_name == "turn"

        stall_stream = TickStream()
        h_stall = Harness(exit_at=None, stdout=stall_stream)
        h_stall.on_tick = lambda now: stall_stream.feed(b"tok ") if now <= 20 else None
        stall_req = TurnRequest(
            cmd=["agent"],
            config=self._harness_config(h_stall, turn_budgets=TurnBudgets(turn_seconds=300, stall_seconds=60)),
        )
        stall_res = run_turn(stall_req)
        assert stall_res.breach is not None
        assert stall_res.breach.budget_name == "stall"

        h_stage = Harness(exit_at=None)
        timer = StageTimer("plan", 30, clock=h_stage.clock)
        stage_req = TurnRequest(
            cmd=["agent"],
            config=self._harness_config(
                h_stage,
                turn_budgets=TurnBudgets(turn_seconds=300, stall_seconds=0),
                stage_timer=timer,
            ),
        )
        stage_res = run_turn(stage_req)
        assert stage_res.breach is not None
        assert stage_res.breach.budget_name == "stage"

    def test_resolve_turn_request_variants_and_errors(self) -> None:
        kw_req = turns._resolve_turn_request(["cmd"], None, {"stage": "execute", "cwd": "/tmp"})
        assert kw_req.cmd == ["cmd"]
        assert kw_req.config.stage == "execute"
        assert kw_req.config.cwd == "/tmp"

        base = TurnConfig(stage="review", cwd="/work")
        cfg_req = turns._resolve_turn_request(["cmd"], base, {})
        assert cfg_req.config is base

        over_req = turns._resolve_turn_request(["cmd"], base, {"cwd": "/override"})
        assert over_req.config.stage == "review"
        assert over_req.config.cwd == "/override"

        wrapped = TurnRequest(cmd=["wrapped"], config=base)
        same_req = turns._resolve_turn_request(wrapped, None, {})
        assert same_req.cmd == ["wrapped"]
        assert same_req.config is base

        with pytest.raises(TypeError):
            turns._resolve_turn_request(wrapped, base, {})
        with pytest.raises(TypeError):
            turns._resolve_turn_request(["cmd"], base, {"nonexistent_field": 1})

    def test_evaluate_breach_priority_and_no_breach(self) -> None:
        clock = FakeClock()
        timer = StageTimer("plan", 100, clock=clock)
        cfg = TurnConfig(
            stage="plan",
            turn_budgets=TurnBudgets(turn_seconds=50, stall_seconds=20),
            stage_timer=timer,
            watch_path="/tmp/fake",
        )
        state = turn_supervision._init_supervision_state(cfg, start=0.0)
        state.streaming = True

        assert turn_supervision._evaluate_breach(state, cfg, now=10.0) is None

        clock.now = 120.0
        turn_first = turn_supervision._evaluate_breach(state, cfg, now=120.0)
        assert turn_first is not None
        assert turn_first.budget_name == "turn"

        state.last_progress = 110.0
        stall_second = turn_supervision._evaluate_breach(state, cfg, now=120.0)
        assert stall_second is not None
        assert stall_second.budget_name == "stall"

        state.last_activity = 115.0
        stage_third = turn_supervision._evaluate_breach(state, cfg, now=120.0)
        assert stage_third is not None
        assert stage_third.budget_name == "stage"

    def test_poll_progress_and_tool_progress_reset_streaming_and_last_progress(self, tmp_path: Path) -> None:
        watch_dir = tmp_path / "watch"
        tree_dir = tmp_path / "tree"
        watch_dir.mkdir()
        tree_dir.mkdir()
        watch_path = watch_dir / "artefact.md"
        tree_file = tree_dir / "src.py"
        samples = [{5001: 0.0}, {5001: 1.0}]
        cfg = TurnConfig(
            watch_path=str(watch_path),
            watch_tree=str(tree_dir),
            tool_sampler=lambda _pid: samples.pop(0),
            child_lister=lambda _pid: {5001: "pytest"},
        )
        state = turn_supervision._init_supervision_state(cfg, start=0.0)
        reader_out = SimpleNamespace(count=0)
        reader_err = SimpleNamespace(count=0)

        reader_out.count = 12
        turn_supervision._poll_progress(state, cfg, [reader_out, reader_err], CHILD_PID, now=1.0)
        assert state.streaming
        assert state.last_activity == 1.0
        assert state.last_progress == 0.0
        assert state.live_children == {5001: "pytest"}

        watch_path.write_text("content\n", encoding="utf-8")
        turn_supervision._poll_progress(state, cfg, [reader_out, reader_err], CHILD_PID, now=5.0)
        assert not state.streaming
        assert state.last_progress == 5.0

        reader_out.count = 24
        turn_supervision._poll_progress(state, cfg, [reader_out, reader_err], CHILD_PID, now=11.0)
        assert not state.streaming
        assert state.last_progress == 11.0

        reader_out.count = 36
        tree_file.write_text("x = 1\n", encoding="utf-8")
        newer_mtime_ns = max(state.seen_tree or 0, os.stat(tree_file).st_mtime_ns) + 1_000_000_000
        os.utime(tree_file, ns=(newer_mtime_ns, newer_mtime_ns))
        turn_supervision._poll_progress(state, cfg, [reader_out, reader_err], CHILD_PID, now=20.0)
        assert not state.streaming
        assert state.last_progress == 20.0
        assert state.seen_tree == newer_mtime_ns

    def test_spawn_turn_process_with_and_without_stdin_file(self, tmp_path: Path) -> None:
        stdin_path = tmp_path / "prompt.txt"
        stdin_path.write_bytes(b"hello stdin")

        captured: list[dict[str, object]] = []

        def fake_popen(cmd: list[str], **kwargs: object) -> SimpleNamespace:
            record = dict(kwargs)
            if "stdin" in kwargs:
                record["stdin_bytes"] = kwargs["stdin"].read()  # type: ignore[union-attr]
            captured.append(record)
            return SimpleNamespace()

        with_stdin = TurnRequest(
            cmd=["agent"],
            config=TurnConfig(stdin_file=str(stdin_path), cwd=str(tmp_path), popen_factory=fake_popen),
        )
        turn_supervision._spawn_turn_process(with_stdin)
        assert captured[-1]["stdin_bytes"] == b"hello stdin"
        assert captured[-1]["start_new_session"]

        without_stdin = TurnRequest(
            cmd=["agent"],
            config=TurnConfig(stdin_file=str(tmp_path / "missing.txt"), popen_factory=fake_popen),
        )
        turn_supervision._spawn_turn_process(without_stdin)
        assert "stdin" not in captured[-1]
        assert captured[-1]["start_new_session"]


class _FakeDrainReader:
    def __init__(self, payload: str, *, alive_until_signal: int | None = None) -> None:
        self._payload = payload
        self._alive_until_signal = alive_until_signal
        self._alive = alive_until_signal is not None

    def join(self, timeout: float | None = None) -> None:
        del timeout

    def is_alive(self) -> bool:
        return self._alive

    def on_signal(self, sig: int) -> None:
        if self._alive_until_signal is not None and sig == self._alive_until_signal:
            self._alive = False

    def text(self) -> str:
        return self._payload


class TestDrainReaders:
    def test_drain_readers_completes_without_killpg(self) -> None:
        signals: list[tuple[int, int]] = []
        readers = [_FakeDrainReader("out"), _FakeDrainReader("err")]
        cfg = TurnConfig(killpg=lambda pgid, sig: signals.append((pgid, sig)), getpgid=lambda _pid: 100)

        out, err = turn_streams._drain_readers(SimpleNamespace(pid=200), readers, cfg)

        assert (out, err) == ("out", "err")
        assert signals == []

    def test_drain_readers_terminates_with_sigterm_without_sigkill(self) -> None:
        signals: list[tuple[int, int]] = []
        readers = [_FakeDrainReader("out", alive_until_signal=signal.SIGTERM), _FakeDrainReader("err")]

        def fake_killpg(pgid: int, sig: int) -> None:
            signals.append((pgid, sig))
            for reader in readers:
                reader.on_signal(sig)

        cfg = TurnConfig(killpg=fake_killpg, getpgid=lambda _pid: 100)

        out, err = turn_streams._drain_readers(SimpleNamespace(pid=200), readers, cfg)

        assert (out, err) == ("out", "err")
        assert signals == [(200, signal.SIGTERM)]

    def test_drain_readers_escalates_to_sigkill_and_logs_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        signals: list[tuple[int, int]] = []
        readers = [_FakeDrainReader("partial-out", alive_until_signal=-1), _FakeDrainReader("partial-err")]
        cfg = TurnConfig(killpg=lambda pgid, sig: signals.append((pgid, sig)), getpgid=lambda _pid: 100)

        with caplog.at_level(logging.WARNING, logger="sandbox_executor.turns"):
            out, err = turn_streams._drain_readers(SimpleNamespace(pid=200), readers, cfg)

        assert (out, err) == ("partial-out", "partial-err")
        assert signals == [(200, signal.SIGTERM), (200, signal.SIGKILL)]
        assert any("Agent pipes still open after SIGKILL" in r.getMessage() for r in caplog.records)

    def test_drain_readers_skips_killpg_when_pgid_matches_own(self) -> None:
        signals: list[tuple[int, int]] = []
        readers = [_FakeDrainReader("out", alive_until_signal=-1), _FakeDrainReader("err")]
        cfg = TurnConfig(killpg=lambda pgid, sig: signals.append((pgid, sig)), getpgid=lambda _pid: 200)

        out, err = turn_streams._drain_readers(SimpleNamespace(pid=200), readers, cfg)

        assert (out, err) == ("out", "err")
        assert signals == []


class _ChunkReader:
    def __init__(self) -> None:
        self.count = 0
        self._pending: list[bytes] = []

    def push(self, data: bytes) -> None:
        self._pending.append(data)
        self.count += len(data)

    def drain_new_chunks(self) -> tuple[int, list[bytes]]:
        chunks = self._pending
        self._pending = []
        return self.count, chunks


class TestStreamEventClassification:
    @pytest.mark.parametrize(
        ("line", "expected"),
        [
            ('{"event":"step_update","step_update":{"step_type":"thinking"}}', "thinking"),
            ('{"type":"content_block_delta","delta":{"type":"thinking_delta","thinking":"..."}}', "thinking"),
            ('{"event":"step_update","step_update":{"step_type":"tool_call"}}', "tool_call"),
            ('{"type":"tool_use","name":"bash"}', "tool_call"),
            ('{"event":"init"}', "keep_alive"),
            ('{"type":"ping"}', "keep_alive"),
            (": keep-alive", "keep_alive"),
            ("event: heartbeat", "keep_alive"),
            ('{"event":"agent_response","delta":{"type":"text_delta","text":"hi"}}', "text"),
            ("plain token", "text"),
            ("   ", "none"),
        ],
    )
    def test_stream_line_kind_classifies_events(self, line: str, expected: str) -> None:
        assert turn_streams._stream_line_kind(line) == expected

    def test_poll_progress_updates_liveness_and_streaming_by_event_kind(self, tmp_path: Path) -> None:
        cfg = TurnConfig(watch_path=str(tmp_path / "plan.md"), tool_sampler=None, child_lister=None)
        state = turn_supervision._init_supervision_state(cfg, start=0.0)
        reader_out, reader_err = _ChunkReader(), _ChunkReader()

        reader_out.push(b'{"event":"init"}\n')
        turn_supervision._poll_progress(state, cfg, [reader_out, reader_err], CHILD_PID, now=10.0)
        assert state.last_activity == 10.0
        assert state.last_progress == 0.0
        assert not state.streaming

        reader_out.push(b"plain text\n")
        turn_supervision._poll_progress(state, cfg, [reader_out, reader_err], CHILD_PID, now=20.0)
        assert state.last_activity == 20.0
        assert state.last_progress == 0.0
        assert state.streaming

        reader_out.push(b'{"event":"step_update","step_update":{"step_type":"thinking"}}\n')
        turn_supervision._poll_progress(state, cfg, [reader_out, reader_err], CHILD_PID, now=30.0)
        assert state.last_activity == 30.0
        assert state.last_progress == 0.0
        assert not state.streaming

        reader_out.push(b'{"event":"step_update","step_update":{"step_type":"tool_call"}}\n')
        turn_supervision._poll_progress(state, cfg, [reader_out, reader_err], CHILD_PID, now=40.0)
        assert state.last_activity == 40.0
        assert state.last_progress == 40.0
        assert not state.streaming

    def test_stream_reader_drain_new_chunks_returns_atomic_count_and_chunks(self) -> None:
        payload = b'{"event":"step_update","step_update":{"step_type":"thinking"}}\n'
        reader = turn_streams._StreamReader(io.BytesIO(payload))
        reader.start()
        reader.join(timeout=2.0)

        count, chunks = reader.drain_new_chunks()
        assert count == len(payload)
        assert chunks == [payload]
        assert reader.drain_new_chunks() == (len(payload), [])

    def test_empty_chunks_with_changed_count_does_not_flip_streaming(self, tmp_path: Path) -> None:
        cfg = TurnConfig(watch_path=str(tmp_path / "plan.md"), tool_sampler=None, child_lister=None)
        state = turn_supervision._init_supervision_state(cfg, start=0.0)
        reader_out, reader_err = _ChunkReader(), _ChunkReader()

        reader_out.count = 42
        turn_supervision._poll_progress(state, cfg, [reader_out, reader_err], CHILD_PID, now=15.0)
        assert state.last_activity == 15.0
        assert not state.streaming

    def test_split_json_thinking_and_tool_call_events_buffered_per_reader(self, tmp_path: Path) -> None:
        cfg = TurnConfig(watch_path=str(tmp_path / "plan.md"), tool_sampler=None, child_lister=None)
        state = turn_supervision._init_supervision_state(cfg, start=0.0)
        reader_out, reader_err = _ChunkReader(), _ChunkReader()

        reader_out.push(b'{"event":"step_update",')
        turn_supervision._poll_progress(state, cfg, [reader_out, reader_err], CHILD_PID, now=10.0)
        assert state.last_activity == 10.0
        assert not state.streaming

        reader_out.push(b'"step_update":{"step_type":"thinking"}}\n')
        turn_supervision._poll_progress(state, cfg, [reader_out, reader_err], CHILD_PID, now=20.0)
        assert state.last_activity == 20.0
        assert not state.streaming

        reader_out.push(b'{"event":"step_update","step_update":')
        reader_err.push(b'{"type":"ping"}\n')
        turn_supervision._poll_progress(state, cfg, [reader_out, reader_err], CHILD_PID, now=30.0)
        assert state.last_activity == 30.0
        assert state.last_progress == 0.0
        assert not state.streaming

        reader_out.push(b'{"step_type":"tool_call"}}\n')
        turn_supervision._poll_progress(state, cfg, [reader_out, reader_err], CHILD_PID, now=40.0)
        assert state.last_activity == 40.0
        assert state.last_progress == 40.0
        assert not state.streaming

    def test_poll_batch_processes_stream_kinds_in_arrival_order(self, tmp_path: Path) -> None:
        cfg = TurnConfig(watch_path=str(tmp_path / "plan.md"), tool_sampler=None, child_lister=None)
        state = turn_supervision._init_supervision_state(cfg, start=0.0)
        reader_out, reader_err = _ChunkReader(), _ChunkReader()

        reader_out.push(b'plain text\n{"event":"step_update","step_update":{"step_type":"thinking"}}\n')
        turn_supervision._poll_progress(state, cfg, [reader_out, reader_err], CHILD_PID, now=10.0)
        assert not state.streaming

        reader_out.push(b'{"event":"step_update","step_update":{"step_type":"thinking"}}\nmore text\n')
        turn_supervision._poll_progress(state, cfg, [reader_out, reader_err], CHILD_PID, now=20.0)
        assert state.streaming
