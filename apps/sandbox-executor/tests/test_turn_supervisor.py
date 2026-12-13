import io
import os
import queue
import signal
import tempfile
from dataclasses import dataclass
from typing import Any

import pytest
from sandbox_executor import turn_process_table, turn_streams, turns
from sandbox_executor.artefacts import PLAN_SPEC
from sandbox_executor.budgets import StageTimer, TurnBudgets
from sandbox_executor.turn_streams import parse_stop_reason
from sandbox_executor.turns import (
    TurnResult,
    run_turn,
    supervise_authoring_turn,
)

CHILD_PID = 4242
OWN_PGID = 1
MINUTE = 60


class TickStream:
    def __init__(self):
        self.chunks = queue.Queue()
        self.closed = False

    def feed(self, data):
        self.chunks.put(data)
        self.chunks.join()

    def close(self):
        # why: the EOF sentinel wakes a reader blocked in read1 at once, instead of on its next poll.
        self.closed = True
        self.chunks.put(b"")

    def read1(self, size):
        while True:
            try:
                data = self.chunks.get(timeout=0.01)
            except queue.Empty:
                if self.closed:
                    return b""
                continue
            self.chunks.task_done()
            return data


# why: run_turn waits READER_JOIN_TIMEOUT_SECONDS of real time for EOF; joining in the fake killpg removes that race.
class RecordedReaders(list):
    def __enter__(self):
        recorded = self
        self._original = turn_streams._StreamReader

        class Reader(self._original):
            def __init__(self, stream):
                super().__init__(stream)
                recorded.append(self)

        turn_streams._StreamReader = Reader
        return self

    def __exit__(self, *exc):
        turn_streams._StreamReader = self._original

    def join(self):
        for reader in self:
            # why: a safety net only; the pipe is already at EOF, so this returns at once.
            reader.join(timeout=5.0)


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


@dataclass(frozen=True)
class ProcScript:
    exit_at: Any = None
    returncode: int = 0
    stdout: Any = b""
    stderr: bytes = b""
    ignores_sigterm: bool = False


class FakeProc:
    def __init__(self, clock, script: ProcScript):
        self.clock = clock
        self.exit_at = script.exit_at
        self.final_returncode = script.returncode
        self.pid = CHILD_PID
        self.stdout = script.stdout if isinstance(script.stdout, TickStream) else io.BytesIO(script.stdout)
        self.stderr = io.BytesIO(script.stderr)
        self.ignores_sigterm = script.ignores_sigterm
        self.returncode = None
        self.popen_kwargs = {}

    def poll(self):
        if self.returncode is None and self.exit_at is not None and self.clock() >= self.exit_at:
            self.returncode = self.final_returncode
        return self.returncode

    def signal(self, sig):
        if sig == signal.SIGTERM and self.ignores_sigterm:
            return
        self.returncode = -sig
        if isinstance(self.stdout, TickStream):
            self.stdout.close()

    def send_signal(self, sig):
        self.signal(sig)

    def wait(self, timeout=None):
        return self.poll()


class Harness:
    def __init__(self, **proc_kwargs):
        self.clock = FakeClock()
        self.proc = FakeProc(self.clock, ProcScript(**proc_kwargs))
        self.signals = []
        self.sleeps = 0
        self.on_tick = None
        # why: None models a host without /proc or ps.
        self.tool_cpu = {}
        # why: faked so no test depends on the host process table.
        self.children = {}

    def tool_sampler(self, pid):
        self.sampled_pid = pid
        return None if self.tool_cpu is None else dict(self.tool_cpu)

    def child_lister(self, pid):
        return None if self.children is None else dict(self.children)

    def popen(self, cmd, **kwargs):
        self.proc.popen_kwargs = kwargs
        return self.proc

    def sleeper(self, seconds):
        self.sleeps += 1
        self.clock.now += seconds
        if self.on_tick:
            self.on_tick(self.clock.now)

    def killpg(self, pgid, sig):
        self.signals.append((pgid, sig))
        if pgid == CHILD_PID:
            self.proc.signal(sig)

    def getpgid(self, pid):
        return CHILD_PID if pid == CHILD_PID else OWN_PGID

    def run(self, turn=300, stall=90, getpgid=None, **watch: Any):
        return run_turn(
            ["agent", "-p", "prompt"],
            turn_budgets=TurnBudgets(turn_seconds=turn, stall_seconds=stall),
            stage="plan",
            **watch,
            clock=self.clock,
            sleeper=self.sleeper,
            popen_factory=self.popen,
            killpg=self.killpg,
            getpgid=getpgid or self.getpgid,
            tool_sampler=self.tool_sampler,
            child_lister=self.child_lister,
        )


class FakeProcFs:
    def __init__(self, tmp_path, monkeypatch):
        self._root = os.fspath(tmp_path)
        monkeypatch.setattr(turn_process_table.os, "sysconf", lambda _name: 100)

    def write(self, pid, ppid, pgid, own_seconds, reaped_seconds):
        os.makedirs(os.path.join(self._root, str(pid)), exist_ok=True)
        own, reaped = int(own_seconds * 100), int(reaped_seconds * 100)
        with open(os.path.join(self._root, str(pid), "stat"), "w") as f:
            f.write(f"{pid} (sh) S {ppid} {pgid} {pgid} 0 -1 0 0 0 0 0 {own} 0 {reaped} 0 20 0 1 0 0 0 0\n")

    def sampler(self, pid):
        return turns.descendant_cpu_seconds(pid, lambda: turn_process_table._proc_table(self._root))


VALID_PLAN = (
    "# Plan for I-1\n\n## Overall Plan Metrics\n\n| metric | value |\n| --- | --- |\n| p_success_pred | 0.8 |\n"
    "| entropy_pred | 2 |\n| impact_pred | 10 |\n| cost_pred | 1 |\n| learning_value_pred | 1 |\n| ev_pred | 6 |\n\n"
    "## Step 1: Work\n\n" + "Detail. " * 120 + "\n\n### Strategy Rationale\n\nBecause.\n"
)


class TestSuperviseAuthoringTurn:
    # why: test_turns.py instantiates this helper by module attribute; __test__ = False prevents duplicate collection.
    __test__ = False

    def __init__(self, _method_name=None):
        self._cleanups = []

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self._cleanups.append(tmp.cleanup)
        self.tmp = tmp.name
        self.path = os.path.join(tmp.name, "plan.md")
        self.ledger = os.path.join(tmp.name, "holon-knowledge", "ledger", "executions.jsonl")
        self.clock = FakeClock()
        self.timer = StageTimer("plan", 2100, clock=self.clock)
        self.prompts = []

    def doCleanups(self):
        while self._cleanups:
            self._cleanups.pop()()

    def supervise(self, scripted_turns):
        scripted = list(scripted_turns)

        def run(cmd, **kwargs):
            self.prompts.append(cmd[-1])
            return scripted.pop(0)()

        return supervise_authoring_turn(
            lambda text: ["agent", text],
            "ORIGINAL",
            artefact_path=self.path,
            artefact_rel="plans/P-1.md",
            spec=PLAN_SPEC,
            stage="plan",
            turn_budgets=TurnBudgets(),
            stage_timer=self.timer,
            run=run,
            context="CONTEXT",
        )

    def write(self, content, breach=None):
        def turn():
            if content is not None:
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(content)
            return TurnResult(returncode=-15 if breach else 0, breach=breach)

        return turn


class TestRunTurn:
    def _run_default_budgets(self, h, stage, timer, watch_path):
        return run_turn(
            ["agent", "-p", "prompt"],
            turn_budgets=TurnBudgets(),
            stage_timer=timer,
            stage=stage,
            watch_path=watch_path,
            clock=h.clock,
            sleeper=h.sleeper,
            popen_factory=h.popen,
            tool_sampler=h.tool_sampler,
            child_lister=h.child_lister,
            killpg=h.killpg,
            getpgid=h.getpgid,
        )

    def _run_lingering(self, h, killpg, getpgid=None):
        return run_turn(
            ["agent", "-p", "prompt"],
            turn_budgets=TurnBudgets(turn_seconds=300, stall_seconds=90),
            clock=h.clock,
            sleeper=h.sleeper,
            popen_factory=h.popen,
            tool_sampler=h.tool_sampler,
            child_lister=h.child_lister,
            killpg=killpg,
            getpgid=getpgid or h.getpgid,
        )

    def test_clean_turn_captures_output_and_starts_new_session(self):
        h = Harness(exit_at=5, stdout=b"hello\n", stderr=b"warn\n")
        result = h.run()
        assert result.breach is None
        assert result.returncode == 0
        assert result.stdout == "hello\n"
        assert result.stderr == "warn\n"
        assert h.proc.popen_kwargs["start_new_session"]
        assert h.signals == []

    def test_turn_timeout_breach_terminates_the_process_group(self, tmp_path):
        # why: tokens keep streaming (no stall) but no tool call lands on disk, so only the turn budget can fire.
        stream = TickStream()
        h = Harness(exit_at=None, stdout=stream)
        path = str(tmp_path / "plan.md")
        h.on_tick = lambda now: stream.feed(b"tok ")
        result = h.run(turn=300, stall=90, watch_path=path)
        assert result.breach is not None
        assert result.breach.budget_name == "turn"
        assert result.breach.budget_seconds == 300
        assert result.breach.elapsed_seconds >= 300
        assert h.clock.now < 400
        assert h.signals == [(CHILD_PID, signal.SIGTERM)]
        assert result.returncode == -signal.SIGTERM
        assert result.stdout.startswith("tok ")

    def test_long_process_with_steady_artefact_progress_is_not_killed(self, tmp_path):
        # why: C1: a 30-minute runner in a 45-minute stage writing every minute must finish under default budgets.
        h = Harness(exit_at=30 * MINUTE)
        path = str(tmp_path / "notes.md")

        def grow(now):
            if int(now) % MINUTE == 0:
                with open(path, "a") as f:
                    f.write(f"section at {now}\n")

        h.on_tick = grow
        timer = StageTimer("execute", 45 * MINUTE, clock=h.clock)
        result = self._run_default_budgets(h, "execute", timer, path)
        assert result.breach is None
        assert result.returncode == 0
        assert h.signals == []
        assert result.elapsed_seconds >= 30 * MINUTE

    def test_long_process_with_working_tree_progress_only_is_not_killed(self, tmp_path):
        # why: executor shape: notes written once, then only the working tree changes inside the stall window.
        h = Harness(exit_at=30 * MINUTE)
        source = str(tmp_path / "module.py")

        def edit(now):
            if int(now) % 75 == 0:
                with open(source, "a") as f:
                    f.write("# edit\n")
                os.utime(source, ns=(int(now * 1e9) + 1, int(now * 1e9) + 1))

        h.on_tick = edit
        result = h.run(
            turn=300, stall=90, watch_tree=str(tmp_path), stage_timer=StageTimer("execute", 2700, clock=h.clock)
        )
        assert result.breach is None
        assert result.returncode == 0

    def test_silent_process_that_stops_progressing_is_stopped_by_the_turn_budget(self, tmp_path):
        # why: a non-streaming runner cannot signal liveness mid-response, so it gets the full turn budget.
        h = Harness(exit_at=None)
        path = str(tmp_path / "notes.md")

        def grow(now):
            if now <= 10 * MINUTE and int(now) % MINUTE == 0:
                with open(path, "a") as f:
                    f.write("section\n")

        h.on_tick = grow
        result = h.run(turn=300, stall=90, watch_path=path, stage_timer=StageTimer("execute", 2700, clock=h.clock))
        assert result.breach.budget_name == "turn"
        assert result.breach.budget_seconds == 300
        assert h.clock.now >= 10 * MINUTE + 300
        assert h.clock.now < 10 * MINUTE + 330
        assert h.signals == [(CHILD_PID, signal.SIGTERM)]

    def test_silent_runner_with_slow_responses_gets_the_full_turn_budget(self, tmp_path):
        # why: I2: claude -p / pi -p print nothing until exit; 200 s responses must survive the 90 s stall window.
        h = Harness(exit_at=20 * MINUTE)
        path = str(tmp_path / "plan.md")

        def grow(now):
            if int(now) % 200 == 0:
                with open(path, "a") as f:
                    f.write(f"section at {now}\n")

        h.on_tick = grow
        timer = StageTimer("plan", 35 * MINUTE, clock=h.clock)
        result = self._run_default_budgets(h, "plan", timer, path)
        assert result.breach is None
        assert result.returncode == 0
        assert h.signals == []

    def test_silent_runner_without_progress_is_stopped_by_the_turn_budget(self, tmp_path):
        h = Harness(exit_at=None)
        result = h.run(turn=300, stall=90, watch_path=str(tmp_path / "plan.md"))
        assert result.breach.budget_name == "turn"
        assert result.breach.elapsed_seconds >= 300
        assert h.clock.now < 330

    def test_long_tool_call_within_a_turn_is_not_a_breach(self, tmp_path):
        # why: without tool progress the 300 s turn clock would fire at 300 s, in the middle of the 190 s test run.
        h = Harness(exit_at=420)
        path = str(tmp_path / "notes.md")

        def tick(now):
            if 150 < now <= 340:
                h.tool_cpu[5001] = h.tool_cpu.get(5001, 0.0) + 0.9
            elif now == 400:
                with open(path, "a") as f:
                    f.write("## Tests Run\n")

        h.on_tick = tick
        result = h.run(turn=300, stall=90, watch_path=path, stage_timer=StageTimer("execute", 2700, clock=h.clock))
        assert result.breach is None
        assert result.returncode == 0
        assert h.signals == []
        assert h.sampled_pid == CHILD_PID

    def test_long_tool_call_is_not_judged_by_the_streaming_stall_window(self, tmp_path):
        # why: a runner that streamed before starting a tool is silent while it runs; that is not a stall.
        stream = TickStream()
        h = Harness(exit_at=300, stdout=stream)

        def tick(now):
            if now <= 20:
                stream.feed(b"tok ")
            elif now <= 210:
                h.tool_cpu[5001] = h.tool_cpu.get(5001, 0.0) + 1.0
            elif now >= 300:
                # why: an open pipe would make this a lingering pipe holder case costing READER_JOIN_TIMEOUT_SECONDS.
                stream.close()

        h.on_tick = tick
        result = h.run(turn=300, stall=90, watch_path=str(tmp_path / "notes.md"))
        assert result.breach is None
        assert result.returncode == 0
        assert h.signals == []

    def test_idle_runner_with_idle_descendants_still_breaches_the_turn_budget(self, tmp_path):
        # why: a long-lived helper that wakes up below the CPU threshold is not tool progress.
        h = Harness(exit_at=None)
        h.tool_cpu = {5002: 3.0}

        def tick(now):
            h.tool_cpu[5002] += 0.001

        h.on_tick = tick
        result = h.run(turn=300, stall=90, watch_path=str(tmp_path / "notes.md"))
        assert result.breach.budget_name == "turn"
        assert h.clock.now < 330

    def test_busy_tool_that_never_ends_is_bounded_by_the_stage_ceiling(self, tmp_path):
        h = Harness(exit_at=None)

        def tick(now):
            h.tool_cpu[5003] = h.tool_cpu.get(5003, 0.0) + 1.0

        h.on_tick = tick
        timer = StageTimer("execute", 20 * MINUTE, clock=h.clock)
        result = h.run(turn=300, stall=90, watch_path=str(tmp_path / "notes.md"), stage_timer=timer)
        assert result.breach.budget_name == "stage"

    def test_unavailable_process_table_keeps_artefact_only_progress(self, tmp_path):
        h = Harness(exit_at=None)
        h.tool_cpu = None
        result = h.run(turn=300, stall=90, watch_path=str(tmp_path / "notes.md"))
        assert result.breach.budget_name == "turn"

    def test_streaming_runner_that_goes_silent_is_stalled(self, tmp_path):
        # why: a runner that streams tokens has shown it can signal liveness, so the stall window bounds its silence.
        stream = TickStream()
        h = Harness(exit_at=None, stdout=stream)
        h.on_tick = lambda now: stream.feed(b"tok ") if now <= 60 else None
        result = h.run(turn=300, stall=90, watch_path=str(tmp_path / "plan.md"))
        assert result.breach.budget_name == "stall"
        assert result.breach.budget_seconds == 90
        assert h.clock.now >= 60 + 90
        assert h.clock.now < 60 + 120
        assert h.signals == [(CHILD_PID, signal.SIGTERM)]

    def test_artefact_progress_resets_the_streaming_stall_window(self, tmp_path):
        # why: output marks only the current response as streaming; the next prefill gets the turn budget again.
        stream = TickStream()
        h = Harness(exit_at=None, stdout=stream)
        path = str(tmp_path / "plan.md")

        def tick(now):
            if now <= 30:
                stream.feed(b"tok ")
            elif now == 40:
                with open(path, "a") as f:
                    f.write("section\n")

        h.on_tick = tick
        result = h.run(turn=300, stall=90, watch_path=path)
        assert result.breach.budget_name == "turn"
        assert h.clock.now >= 40 + 300
        assert h.clock.now < 40 + 330

    def test_stage_ceiling_bounds_a_progressing_process(self, tmp_path):
        h = Harness(exit_at=None)
        path = str(tmp_path / "plan.md")

        def grow(now):
            if int(now) % MINUTE == 0:
                with open(path, "a") as f:
                    f.write("section\n")

        h.on_tick = grow
        timer = StageTimer("plan", 35 * MINUTE, clock=h.clock)
        result = h.run(turn=300, stall=90, watch_path=path, stage_timer=timer)
        assert result.breach.budget_name == "stage"
        assert result.breach.budget_seconds == 35 * MINUTE
        assert h.clock.now >= 35 * MINUTE
        assert h.signals == [(CHILD_PID, signal.SIGTERM)]

    def test_turn_budget_is_not_applied_without_an_observable_response_boundary(self):
        h = Harness(exit_at=20 * MINUTE)
        result = h.run(turn=300, stall=0)
        assert result.breach is None

    def test_supervisor_failure_terminates_the_process_group(self):
        h = Harness(exit_at=None)

        def explode(now):
            if now >= 5:
                raise KeyboardInterrupt

        h.on_tick = explode
        with pytest.raises(KeyboardInterrupt):
            h.run(turn=300, stall=0)
        assert h.signals == [(CHILD_PID, signal.SIGTERM)]
        assert h.proc.returncode is not None

    def test_silent_stall_window_is_never_stricter_than_the_turn_budget(self):
        # why: nothing could have signalled liveness, so silence is bounded by max(stall, turn) and reported as a stall.
        h = Harness(exit_at=None)
        result = h.run(turn=300, stall=90)
        assert result.breach.budget_name == "stall"
        assert result.breach.budget_seconds == 300
        assert result.breach.elapsed_seconds >= 300
        assert h.clock.now < 330

    def test_lingering_pipe_holder_group_is_terminated_after_exit(self, monkeypatch):
        # why: N5: a descendant keeping stdout open must not hide the agent's exit; the agent's exit status is kept.
        stream = TickStream()
        h = Harness(exit_at=5, stdout=stream)
        signals = []
        readers = RecordedReaders()

        def killpg(pgid, sig):
            signals.append((pgid, sig))
            stream.close()
            readers.join()

        monkeypatch.setattr(turn_streams, "READER_JOIN_TIMEOUT_SECONDS", 0.05)
        try:
            with readers:
                result = self._run_lingering(h, killpg)
        finally:
            stream.close()
        assert signals == [(CHILD_PID, signal.SIGTERM)]
        assert result.breach is None
        assert result.returncode == 0

    def test_lingering_pipe_holder_ignoring_sigterm_gets_sigkill(self, monkeypatch):
        stream = TickStream()
        h = Harness(exit_at=5, stdout=stream)
        signals = []
        readers = RecordedReaders()

        def killpg(pgid, sig):
            signals.append((pgid, sig))
            if sig == signal.SIGKILL:
                stream.close()
                readers.join()

        monkeypatch.setattr(turn_streams, "READER_JOIN_TIMEOUT_SECONDS", 0.05)
        try:
            with readers:
                result = self._run_lingering(h, killpg)
        finally:
            stream.close()
        assert signals == [(CHILD_PID, signal.SIGTERM), (CHILD_PID, signal.SIGKILL)]
        assert result.returncode == 0

    def test_lingering_pipe_holder_that_survives_sigkill_does_not_hang(self, monkeypatch):
        stream = TickStream()
        h = Harness(exit_at=5, stdout=stream)
        signals = []
        monkeypatch.setattr(turn_streams, "READER_JOIN_TIMEOUT_SECONDS", 0.05)
        try:
            result = self._run_lingering(h, lambda pgid, sig: signals.append((pgid, sig)))
        finally:
            stream.close()
        assert signals == [(CHILD_PID, signal.SIGTERM), (CHILD_PID, signal.SIGKILL)]
        assert result.returncode == 0

    def test_lingering_pipe_holder_never_signals_its_own_process_group(self, monkeypatch):
        stream = TickStream()
        h = Harness(exit_at=5, stdout=stream)
        signals = []
        monkeypatch.setattr(turn_streams, "READER_JOIN_TIMEOUT_SECONDS", 0.05)
        try:
            result = self._run_lingering(
                h, lambda pgid, sig: signals.append((pgid, sig)), getpgid=lambda pid: CHILD_PID
            )
        finally:
            stream.close()
        assert signals == []
        assert result.returncode == 0

    def test_stall_averted_by_artefact_growth(self, tmp_path):
        h = Harness(exit_at=200)
        path = str(tmp_path / "plan.md")

        def grow(now):
            if int(now) % 60 == 0:
                with open(path, "a") as f:
                    f.write("section\n")

        h.on_tick = grow
        result = h.run(turn=300, stall=90, watch_path=path)
        assert result.breach is None
        assert result.returncode == 0
        assert h.signals == []

    def test_zero_stall_disables_stall_detection(self):
        h = Harness(exit_at=200)
        result = h.run(turn=300, stall=0)
        assert result.breach is None

    def test_stage_ceiling_breach(self):
        h = Harness(exit_at=None)
        timer = StageTimer("plan", 30, clock=h.clock)
        result = h.run(turn=300, stall=0, stage_timer=timer)
        assert result.breach.budget_name == "stage"
        assert result.breach.budget_seconds == 30

    def test_sigkill_after_grace_when_sigterm_is_ignored(self):
        h = Harness(exit_at=None, ignores_sigterm=True)
        result = h.run(turn=300, stall=10)
        assert h.signals == [(CHILD_PID, signal.SIGTERM), (CHILD_PID, signal.SIGKILL)]
        assert result.returncode == -signal.SIGKILL

    def test_never_signals_its_own_process_group(self):
        h = Harness(exit_at=None)
        result = h.run(turn=300, stall=10, getpgid=lambda pid: OWN_PGID)
        assert h.signals == []
        assert result.returncode == -signal.SIGTERM

    def test_start_failure_is_reported_not_raised(self):
        h = Harness()

        def failing_popen(cmd, **kwargs):
            raise FileNotFoundError("agent")

        result = run_turn(["agent"], popen_factory=failing_popen, clock=h.clock, sleeper=h.sleeper)
        assert result.returncode == 127

    def test_stop_reason_parsing(self):
        assert parse_stop_reason('{"stopReason":"length"}') == "length"
        assert parse_stop_reason('{"stop_reason": "max_tokens"}') == "max_tokens"
        # why: prose the agent merely printed is not a runner-reported truncation.
        assert parse_stop_reason("stop_reason=max_tokens") is None
        assert parse_stop_reason("all good") is None
        assert TurnResult(returncode=1, stop_reason="length").truncated

    @pytest.mark.parametrize(
        "payload",
        [
            b'{"event":"step_update","step_update":{"step_type":"thinking"}}\n',
            b'{"type":"content_block_delta","delta":{"type":"thinking_delta","thinking":"..."}}\n',
        ],
    )
    def test_streamed_thinking_events_keep_active_turn_alive_past_stall_window(self, tmp_path, payload):
        stream = TickStream()
        h = Harness(exit_at=220, stdout=stream)

        def tick(now):
            if now in (40, 100, 160):
                stream.feed(payload)
            elif now >= 220:
                stream.close()

        h.on_tick = tick
        result = h.run(turn=300, stall=90, watch_path=str(tmp_path / "plan.md"))
        assert result.breach is None
        assert result.returncode == 0
        assert h.signals == []

    @pytest.mark.parametrize("payload", [b'{"event":"init"}\n', b'{"type":"ping"}\n', b": keep-alive\n"])
    def test_streamed_keepalive_events_refresh_liveness_without_short_stall_kill(self, tmp_path, payload):
        stream = TickStream()
        h = Harness(exit_at=220, stdout=stream)

        def tick(now):
            if now == 10:
                stream.feed(payload)
            elif now >= 220:
                stream.close()

        h.on_tick = tick
        result = h.run(turn=300, stall=90, watch_path=str(tmp_path / "plan.md"))
        assert result.breach is None
        assert result.returncode == 0
        assert h.signals == []

    @pytest.mark.parametrize(
        "payload",
        [
            b'{"event":"step_update","step_update":{"step_type":"tool_call"}}\n',
            b'{"type":"tool_use","name":"bash"}\n',
        ],
    )
    def test_streamed_tool_call_events_reset_turn_and_stall_clocks(self, tmp_path, payload):
        stream = TickStream()
        h = Harness(exit_at=420, stdout=stream)

        def tick(now):
            if now in (150, 280):
                stream.feed(payload)
            elif now >= 420:
                stream.close()

        h.on_tick = tick
        result = h.run(turn=300, stall=90, watch_path=str(tmp_path / "plan.md"))
        assert result.breach is None
        assert result.returncode == 0
        assert h.signals == []

    def test_runaway_thinking_stream_without_progress_still_breaches_turn_budget(self, tmp_path):
        stream = TickStream()
        h = Harness(exit_at=None, stdout=stream)

        def tick(now):
            if int(now) % 30 == 0:
                stream.feed(b'{"event":"step_update","step_update":{"step_type":"thinking"}}\n')

        h.on_tick = tick
        result = h.run(turn=300, stall=90, watch_path=str(tmp_path / "plan.md"))
        assert result.breach is not None
        assert result.breach.budget_name == "turn"
        assert h.clock.now >= 300
        assert h.clock.now < 330

    def test_text_stream_stall_breach_describe_includes_env_var(self, tmp_path):
        stream = TickStream()
        h = Harness(exit_at=None, stdout=stream)
        h.on_tick = lambda now: stream.feed(b"tok ") if now <= 20 else None
        result = h.run(turn=300, stall=90, watch_path=str(tmp_path / "plan.md"))
        assert result.breach is not None
        assert result.breach.budget_name == "stall"
        assert "HOLON_TURN_STALL_SECONDS" in result.breach.describe()
