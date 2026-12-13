import contextlib
import os
import re
import signal
import subprocess
import sys
import time

import pytest
from sandbox_executor import turn_process_table, turn_supervision, turns
from sandbox_executor.budgets import BudgetBreach, TurnBudgets
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.turns import TurnResult, record_budget_failure

from tests.test_turn_supervisor import (
    CHILD_PID,
    MINUTE,
    VALID_PLAN,
    FakeProcFs,
    Harness,
)
from tests.test_turn_supervisor import (
    TestSuperviseAuthoringTurn as _AuthoringHarness,
)


@pytest.fixture
def authoring_harness():
    harness = _AuthoringHarness()
    harness.setUp()
    try:
        yield harness
    finally:
        harness.doCleanups()


class TestSuperviseAuthoringTurn:
    def test_salvage_plus_successful_resume_records_nothing(self, authoring_harness):
        stall = BudgetBreach("plan", "stall", 90, 95)
        half = VALID_PLAN.split("## Step 1")[0]
        outcome = authoring_harness.supervise(
            [
                authoring_harness.write(half, breach=stall),
                authoring_harness.write("## Step 1" + VALID_PLAN.split("## Step 1")[1]),
            ]
        )
        assert outcome.follow_up == "resume"
        assert outcome.budget_failure is None
        assert outcome.report.complete
        assert authoring_harness.prompts[1].startswith("CONTEXT")
        assert "partial" in authoring_harness.prompts[1]
        assert not os.path.exists(authoring_harness.ledger)

    def test_salvage_plus_failed_resume_writes_exactly_one_budget_record(self, authoring_harness):
        turn_breach = BudgetBreach("plan", "turn", 300, 301)
        outcome = authoring_harness.supervise(
            [
                authoring_harness.write("# Plan for I-1\n", breach=turn_breach),
                authoring_harness.write(None, breach=turn_breach),
            ]
        )
        assert len(outcome.turns) == 2
        assert outcome.budget_failure is turn_breach
        # why: salvage: the partial plan stays on disk untouched.
        with open(authoring_harness.path) as f:
            assert f.read() == "# Plan for I-1\n"

        record_budget_failure(authoring_harness.ledger, outcome.budget_failure, record_id="P-1", target="plans/P-1.md")
        lines = read_merged_rows(authoring_harness.ledger)
        assert len(lines) == 1
        record = lines[0]
        assert re.search(r"^ACT-BUDGET-\d+-[0-9a-f]{8}$", record["action_id"])
        assert record["entry_type"] == "action"
        assert record["outcome"] == "failure"
        assert record["category"] == "budget"
        assert record["stage"] == "plan"
        assert record["budget_name"] == "turn"
        assert record["budget_seconds"] == 300
        assert record["elapsed_seconds"] == 301
        assert record["execution_id"] == "P-1"

    def test_no_resume_when_stage_has_no_time_left(self, authoring_harness):
        stage_breach = BudgetBreach("plan", "stage", 2100, 2100)
        authoring_harness.clock.now = 2100
        outcome = authoring_harness.supervise([authoring_harness.write("# Plan for I-1\n", breach=stage_breach)])
        assert len(outcome.turns) == 1
        assert outcome.budget_failure is stage_breach

    def test_no_reprompt_when_stage_has_no_time_left(self, authoring_harness):
        # why: a re-prompt launched at the stage ceiling would breach the stage budget on its first poll.
        def finish_at_ceiling():
            with open(authoring_harness.path, "a", encoding="utf-8") as f:
                f.write("# Plan for I-1\n")
            authoring_harness.clock.now = 2100
            return TurnResult(returncode=0)

        outcome = authoring_harness.supervise([finish_at_ceiling])
        assert len(outcome.turns) == 1
        assert outcome.follow_up is None
        assert outcome.budget_failure is None

    def test_breach_with_usable_artefact_is_not_a_failure(self, authoring_harness):
        stall = BudgetBreach("plan", "stall", 90, 95)
        outcome = authoring_harness.supervise([authoring_harness.write(VALID_PLAN, breach=stall)])
        assert len(outcome.turns) == 1
        assert outcome.budget_failure is None

    def test_clean_turn_with_complete_file_runs_once(self, authoring_harness):
        outcome = authoring_harness.supervise([authoring_harness.write(VALID_PLAN)])
        assert len(outcome.turns) == 1
        assert outcome.follow_up is None

    def test_clean_turn_without_file_does_not_reprompt(self, authoring_harness):
        outcome = authoring_harness.supervise([authoring_harness.write(None)])
        assert len(outcome.turns) == 1
        assert not outcome.report.exists


class TestProcessSampler:
    def test_descendants_include_the_tree_and_the_group_but_not_the_runner(self):
        runner, tool, new_session_child, reparented, unrelated = 100, 101, 102, 103, 200
        table = {
            runner: (1, runner, 50.0, 0.0),
            tool: (runner, runner, 2.0, 0.0),
            new_session_child: (tool, new_session_child, 3.0, 0.0),
            reparented: (1, runner, 4.0, 0.0),
            unrelated: (1, unrelated, 9.0, 0.0),
        }
        assert turns.descendant_cpu_seconds(runner, lambda: table) == {
            tool: 2.0,
            new_session_child: 3.0,
            reparented: 4.0,
        }
        assert turns.descendant_cpu_seconds(runner, lambda: None) is None

    def test_reaped_children_cpu_counts_but_the_runners_own_cpu_does_not(self):
        runner, reaping_shell, unrelated = 100, 101, 200
        table = {
            runner: (1, runner, 50.0, 7.0),
            reaping_shell: (runner, runner, 0.5, 30.0),
            unrelated: (1, unrelated, 9.0, 9.0),
        }
        assert turns.descendant_cpu_seconds(runner, lambda: table) == {runner: 7.0, reaping_shell: 30.5}
        table[runner] = (1, runner, 50.0, 0.0)
        assert turns.descendant_cpu_seconds(runner, lambda: table) == {reaping_shell: 30.5}

    def test_wrapper_spawned_agent_binary_is_not_tool_progress(self):
        # why: the codex Node wrapper spawns the native codex binary, which parents the tools.
        wrapper, agent, agent_tool, wrapper_child, nested_codex = 100, 101, 102, 103, 104
        table = {
            wrapper: (1, wrapper, 1.0, 0.0),
            agent: (wrapper, wrapper, 80.0, 6.0),
            agent_tool: (agent, wrapper, 4.0, 0.0),
            wrapper_child: (wrapper, wrapper, 2.0, 0.0),
        }
        names = {wrapper: "MainThread", agent: "codex", agent_tool: "bash", wrapper_child: "git"}
        assert turns.descendant_cpu_seconds(wrapper, lambda: table, name_of=names.get) == {
            agent: 6.0,
            agent_tool: 4.0,
            wrapper_child: 2.0,
        }
        table[nested_codex] = (agent_tool, wrapper, 9.0, 0.0)
        names[nested_codex] = "codex"
        assert turns.descendant_cpu_seconds(wrapper, lambda: table, name_of=names.get)[nested_codex] == 9.0
        assert (
            turns.descendant_cpu_seconds(wrapper, lambda: table, name_of=names.get, agent_names=frozenset())[agent]
            == 86.0
        )
        table[agent] = (wrapper, wrapper, 80.0, 0.0)
        assert agent not in turns.descendant_cpu_seconds(wrapper, lambda: table, name_of=names.get)

    def test_process_name_reads_proc_comm(self, tmp_path):
        proc_dir = tmp_path / "77"
        proc_dir.mkdir()
        (proc_dir / "comm").write_text("codex\n")
        assert turns.process_name(77, proc_root=str(tmp_path)) == "codex"
        assert turns.process_name(78, proc_root=str(tmp_path)) is None

    @pytest.mark.parametrize(
        ("sample", "is_progress"),
        [({1: 1.25, 3: 0.25}, True), ({1: 1.25, 3: 0.24}, False)],
    )
    def test_tool_cpu_progress_counts_new_processes_in_full_and_ignores_exits(self, sample, is_progress):
        state = turn_supervision._SupervisionState(
            budgets=TurnBudgets(),
            start=0.0,
            last_activity=0.0,
            last_progress=0.0,
            turn_observable=False,
            streaming=True,
            seen_tools={1: 1.0, 2: 5.0},
        )
        config = turns.TurnConfig(tool_sampler=lambda _pid: dict(sample), child_lister=None)
        turn_supervision._poll_tool_progress(state, config, CHILD_PID, 10.0)
        assert (state.last_progress == 10.0) is is_progress
        assert state.streaming is not is_progress
        assert state.seen_tools == sample

    def test_ps_time_formats(self):
        assert turn_process_table._parse_cpu_time("0:01.14") == 1.14
        assert turn_process_table._parse_cpu_time("197:36.23") == 197 * 60 + 36.23
        assert turn_process_table._parse_cpu_time("01:02:03") == 3723.0
        assert turn_process_table._parse_cpu_time("2-00:00:01") == 2 * 86400 + 1.0
        assert turn_process_table._parse_ps_table("  1     0     1 197:36.23\n 42 1 42 0:00.50\nbogus\n") == {
            1: (0, 1, 197 * 60 + 36.23, 0.0),
            42: (1, 42, 0.5, 0.0),
        }

    def test_proc_table_parses_linux_stat_files(self, tmp_path, monkeypatch):
        stat = "77 (py thon) (x) S 42 77 77 0 -1 0 0 0 0 0 250 50 120 30 20 0 1 0 0 0 0\n"
        proc_dir = tmp_path / "77"
        proc_dir.mkdir()
        (proc_dir / "stat").write_text(stat)
        (tmp_path / "self").mkdir()
        monkeypatch.setattr(turn_process_table.os, "sysconf", lambda _name: 100)
        assert turn_process_table._proc_table(str(tmp_path)) == {77: (42, 77, 3.0, 1.5)}
        assert turn_process_table._proc_table(str(tmp_path / "missing")) is None


# why: CPU of descendants that finished between two samples only shows up in cutime/cstime on Linux.
class TestReapedChildrenProgress:
    SHELL_PID = CHILD_PID + 1

    def run_with(self, tmp_path, monkeypatch, runner_cpu, shell_reaped):
        h = Harness(exit_at=10 * MINUTE)
        proc_fs = FakeProcFs(tmp_path / "proc", monkeypatch)

        def tick(now):
            proc_fs.write(CHILD_PID, 1, CHILD_PID, runner_cpu(now), 0.0)
            # why: the tool's shell stays alive while each short command it runs exits before any sample sees it.
            proc_fs.write(self.SHELL_PID, CHILD_PID, CHILD_PID, 0.01, shell_reaped(now))

        tick(0)
        h.on_tick = tick
        h.tool_sampler = proc_fs.sampler
        return h.run(turn=300, stall=90, watch_path=str(tmp_path / "notes.md"))

    def test_loop_of_short_processes_counts_as_progress(self, tmp_path, monkeypatch):
        result = self.run_with(
            tmp_path, monkeypatch, runner_cpu=lambda now: 1.0, shell_reaped=lambda now: 0.3 * int(now / 0.3)
        )
        assert result.breach is None
        assert result.returncode == 0

    def test_idle_runner_still_breaches(self, tmp_path, monkeypatch):
        result = self.run_with(tmp_path, monkeypatch, runner_cpu=lambda now: 1.0, shell_reaped=lambda now: 2.0)
        assert result.breach.budget_name == "turn"
        assert result.breach.elapsed_seconds >= 300

    def test_runners_own_cpu_is_not_progress(self, tmp_path, monkeypatch):
        result = self.run_with(tmp_path, monkeypatch, runner_cpu=lambda now: now, shell_reaped=lambda now: 2.0)
        assert result.breach.budget_name == "turn"
        assert result.breach.elapsed_seconds >= 300


class TestProcessSamplerOnThisHost:
    def test_busy_grandchild_is_sampled_on_this_host(self):
        # why: the only real process in this module: it proves the real sampler works on this host (/proc or ps).
        # why: polling until the sample exceeds the asserted 0.3 s makes a loaded host slower, never wrong.
        busy = "import time\nend = time.time() + 30\nwhile time.process_time() < 3.0 and time.time() < end: pass\n"
        proc = subprocess.Popen(
            ["/bin/sh", "-c", f'"{sys.executable}" -c "$0"; sleep 0.5', busy], start_new_session=True
        )
        try:
            deadline = time.monotonic() + 20
            while True:
                sample = turns.descendant_cpu_seconds(proc.pid)
                if sample is None or (sample and max(sample.values()) > 0.3) or time.monotonic() > deadline:
                    break
                time.sleep(0.05)
            if sample is None:
                pytest.skip("no /proc and no ps on this host")
            assert proc.pid not in sample
            assert sample, "the busy child was not found"
            assert max(sample.values()) > 0.3
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
