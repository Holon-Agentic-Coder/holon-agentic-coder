from __future__ import annotations

import logging
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint.executor import outcome as executor_outcome
from sandbox_executor.entrypoint.executor.oom_reason import container_oom_cause
from sandbox_executor.flow import FlowContext, StageStatus
from sandbox_executor.launcher import docker_memory_admission, run_tracking
from sandbox_executor.launcher.run_tracking_wait import ContainerState, DockerRunWaitSeams, WaitTarget
from sandbox_executor.launcher.run_tracking_wait import wait_for_docker_run as wait_for_docker_run_loop
from sandbox_executor.turns import AuthoringOutcome, TurnResult

from tests.flow.stages.test_execute import EXECUTE, stage3_context, summary_row
from tests.flow.stages.test_execute_steps import prepared_stage

LIMIT_3584M = 3758096384
GIB = 1024**3
OOM_INSPECT_LINE = f"true|running|0|true|{LIMIT_3584M}"
REAL_SUBPROCESS_RUN = subprocess.run
REAL_POPEN = subprocess.Popen


@pytest.fixture(autouse=True)
def isolated_flow_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    run_tracking.end_run()
    try:
        yield
    finally:
        run_tracking.end_run()


class _ScriptedClient:
    pid = 4242

    def __init__(self, timeouts_before_exit: int) -> None:
        self.timeouts_before_exit = timeouts_before_exit

    def wait(self, timeout: float | None = None) -> int:
        if self.timeouts_before_exit > 0:
            self.timeouts_before_exit -= 1
            raise subprocess.TimeoutExpired("docker run", timeout or 0.0)
        return 0

    def poll(self) -> int | None:
        return None


def _refusing_popen(argv: list[str], **kwargs: Any) -> Any:
    if argv[0] == "docker":
        raise AssertionError("a refused docker run must never start a client")
    return REAL_POPEN(argv, **kwargs)


def _quick_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_tracking, "DOCKER_POLL_INTERVAL_SECONDS", 0.0)


def test_inspect_output_carries_the_oom_flag_and_memory_limit() -> None:
    state = run_tracking._parse_inspect_output(OOM_INSPECT_LINE)

    assert state == ContainerState(True, "running", 0, oom_killed=True, memory_limit_bytes=LIMIT_3584M)


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("false|exited|0", ContainerState(False, "exited", 0)),
        ("false|exited|137|<no value>|abc", ContainerState(False, "exited", 137)),
        ("false|exited|137|false|0", ContainerState(False, "exited", 137)),
    ],
)
def test_legacy_and_unreadable_oom_fields_still_parse(line: str, expected: ContainerState) -> None:
    assert run_tracking._parse_inspect_output(line) == expected


def test_a_four_field_inspect_line_is_not_a_state() -> None:
    assert run_tracking._parse_inspect_output("false|exited|0|true") is None


def test_inspect_container_asks_docker_for_the_oom_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[list[str]] = []

    def fake_inspect(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        asked.append(argv)
        return subprocess.CompletedProcess(argv, 0, f"{OOM_INSPECT_LINE}\n", "")

    monkeypatch.setattr(run_tracking.subprocess, "run", fake_inspect)

    state = run_tracking._inspect_container("docker", "holon-x-executor-r-1", None)

    assert state == ContainerState(True, "running", 0, oom_killed=True, memory_limit_bytes=LIMIT_3584M)
    assert "{{.State.OOMKilled}}" in asked[0][3] and "{{.HostConfig.Memory}}" in asked[0][3]


def test_wait_loop_reports_an_oom_kill_seen_while_the_container_runs() -> None:
    recorded: list[tuple[str, int]] = []
    seams = DockerRunWaitSeams(
        logger=logging.getLogger(__name__),
        inspect_container=lambda _bin, _name, _env: run_tracking._parse_inspect_output(OOM_INSPECT_LINE),
        stop_client=lambda _proc, _own_group: None,
        record_pending_removal=lambda _name: None,
        poll_interval_seconds=lambda: 0.0,
        removal_grace_seconds=lambda: 0.0,
        post_exit_poll_interval_seconds=lambda: 0.0,
        post_exit_removal_grace_seconds=lambda: 0.0,
        record_oom_kill=lambda name, limit: recorded.append((name, limit)),
    )
    target = WaitTarget(proc=_ScriptedClient(1), docker_bin="docker", name="holon-x-executor-r-1", own_group=False)  # type: ignore[arg-type]

    assert wait_for_docker_run_loop(target, None, seams) == (0, False)
    assert recorded == [("holon-x-executor-r-1", LIMIT_3584M)]


def test_the_active_run_hands_out_observed_oom_kills_once(monkeypatch: pytest.MonkeyPatch) -> None:
    _quick_waits(monkeypatch)
    run_tracking.start_run("x", "r")
    monkeypatch.setattr(
        run_tracking, "_inspect_container", lambda *_a: run_tracking._parse_inspect_output(OOM_INSPECT_LINE)
    )
    target = WaitTarget(proc=_ScriptedClient(2), docker_bin="docker", name="holon-x-executor-r-1", own_group=False)  # type: ignore[arg-type]

    wait_for_docker_run_loop(target, None, run_tracking._docker_run_wait_seams())

    assert run_tracking.take_oom_kills() == {"holon-x-executor-r-1": LIMIT_3584M}
    assert run_tracking.take_oom_kills() == {}


def test_a_refused_docker_run_starts_nothing_and_the_check_is_one_shot(monkeypatch: pytest.MonkeyPatch) -> None:
    run_tracking.start_run("x", "r")
    name = run_tracking.container_identity_args("executor")[1]
    run_cmd = ["docker", "run", "--name", name, "--memory", "3584m", "img"]
    checked: list[tuple[str, list[str]]] = []

    def refuse(docker_bin: str, cmd: Any, _env: Any) -> str:
        checked.append((docker_bin, list(cmd)))
        return "Stage 3 memory admission refused: full"

    monkeypatch.setattr(run_tracking.subprocess, "Popen", _refusing_popen)
    run_tracking.set_admission_check(refuse)

    assert run_tracking.run_tracked(run_cmd) == run_tracking.ADMISSION_REFUSED_EXIT_CODE
    assert checked == [("docker", run_cmd)]
    assert run_tracking.take_admission_refusal() == "Stage 3 memory admission refused: full"
    assert run_tracking.take_admission_refusal() is None
    active = run_tracking.active_run()
    assert active is not None and name not in active.container_names

    started: list[list[str]] = []

    def recording_popen(cmd: list[str], **_kwargs: Any) -> Any:
        started.append(cmd)
        raise OSError("stop after the launch was attempted")

    monkeypatch.setattr(run_tracking.subprocess, "Popen", recording_popen)
    with pytest.raises(OSError, match="stop after the launch"):
        run_tracking.run_tracked(run_cmd)
    assert started == [run_cmd] and len(checked) == 1


def _fake_docker_for_full_vm(holders: list[str]) -> Any:
    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[0] != "docker":
            return REAL_SUBPROCESS_RUN(argv, **kwargs)
        if argv[1] == "info":
            return subprocess.CompletedProcess(argv, 0, f"{8 * GIB}\n", "")
        if argv[1] == "ps":
            return subprocess.CompletedProcess(argv, 0, "".join(f"{name}\n" for name in holders), "")
        lines = "".join(f"/{name}|{LIMIT_3584M}\n" for name in argv[4:])
        return subprocess.CompletedProcess(argv, 0, lines, "")

    return fake_run


def _dispatch_executor_with(ctx: FlowContext, monkeypatch: pytest.MonkeyPatch, dispatch: Any) -> Any:
    held: list[set[str]] = []
    with monkeypatch.context() as mp:
        mp.setattr(f"{EXECUTE}._dispatch_role", dispatch)
        mp.setattr(f"{EXECUTE}.hold_unrecorded_executions", lambda _c, _p, before: held.append(before) or before)
        mp.setattr(f"{EXECUTE}.publish_new_child_branches", lambda *_a, **_kw: None)
        stage = prepared_stage(ctx, exit_code=-1)
        return stage, stage.dispatch_executor(), held


def test_stage3_refuses_and_names_the_holders_when_the_vm_is_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    holders = ["holon-a-executor-r1-1", "holon-b-reviewer-r2-1"]
    monkeypatch.setattr(docker_memory_admission.subprocess, "run", _fake_docker_for_full_vm(holders))
    monkeypatch.setattr(run_tracking.subprocess, "Popen", _refusing_popen)
    run_tracking.start_run("x", "r")
    entered: list[str] = []

    def launching_dispatch(_context: FlowContext, role: str, _args: list[str]) -> int:
        entered.append(role)
        identity = run_tracking.container_identity_args(role)
        return run_tracking.run_tracked(["docker", "run", "--rm", *identity, "--memory=3584m", "img"])

    _, result, held = _dispatch_executor_with(stage3_context(tmp_path), monkeypatch, launching_dispatch)

    assert entered == ["executor"] and held == []
    assert result is not None and result.status == StageStatus.FAILED
    assert result.payload["dispatched"] is False and result.payload["memory_admission"] == "refused"
    assert all(f"{name} 3584 MiB" in str(result.error) for name in holders)
    assert "Docker VM total of 8 GiB" in str(result.error)


def test_stage3_names_an_observed_oom_kill_as_the_failure_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_tracking.start_run("x", "r")

    def oom_killed_dispatch(_context: FlowContext, _role: str, _args: list[str]) -> int:
        run_tracking.record_oom_kill("holon-x-executor-r-1", LIMIT_3584M)
        return 137

    stage, result, _ = _dispatch_executor_with(stage3_context(tmp_path), monkeypatch, oom_killed_dispatch)

    assert result is not None and result.payload["oom_killed"] is True
    assert result.error == (
        "Execute stage failed: executor container holon-x-executor-r-1 was OOM-killed (Docker State.OOMKilled true) "
        "at its 3584 MiB memory limit; exit code 137."
    )
    assert stage.state.oom_reason is not None


def test_stage3_keeps_the_generic_exit_message_without_an_oom_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_tracking.start_run("x", "r")

    _, result, _ = _dispatch_executor_with(stage3_context(tmp_path), monkeypatch, lambda *_a: 137)

    assert result is not None and result.error == "Execute stage failed: executor agent exited with code 137."
    assert "oom_killed" not in result.payload


def test_stage3_ignores_an_oom_kill_recorded_before_the_executor_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_tracking.start_run("x", "r")
    run_tracking.record_oom_kill("holon-x-planner-r-1", LIMIT_3584M)

    _, result, _ = _dispatch_executor_with(stage3_context(tmp_path), monkeypatch, lambda *_a: 137)

    assert result is not None and result.error == "Execute stage failed: executor agent exited with code 137."
    assert "oom_killed" not in result.payload


def test_stage3_prefixes_a_recorded_failure_with_the_oom_reason(tmp_path: Path) -> None:
    stage = prepared_stage(stage3_context(tmp_path), summary_row=summary_row("failure"))
    stage.state.oom_reason = (
        "executor container c was OOM-killed (Docker State.OOMKilled true) at its 4 GiB memory limit"
    )

    result = stage.record_execution()

    assert result.error == (
        "Execute stage failed: executor agent recorded status 'failure': executor container c was OOM-killed "
        "(Docker State.OOMKilled true) at its 4 GiB memory limit; did it"
    )


def _cgroup(tmp_path: Path, oom_kills: int, memory_max: str) -> str:
    (tmp_path / "memory.events").write_text(f"low 0\nhigh 0\nmax 3\noom 1\noom_kill {oom_kills}\n", encoding="utf-8")
    (tmp_path / "memory.max").write_text(f"{memory_max}\n", encoding="utf-8")
    return str(tmp_path)


def test_a_sigkilled_agent_with_a_cgroup_oom_kill_names_the_limit(tmp_path: Path) -> None:
    cause = container_oom_cause(-9, _cgroup(tmp_path, 1, str(LIMIT_3584M)))

    assert cause == "the agent was OOM-killed at the container's 3584 MiB memory limit"


def test_an_unlimited_cgroup_names_the_kernel_oom_kill(tmp_path: Path) -> None:
    assert container_oom_cause(-9, _cgroup(tmp_path, 2, "max")) == "the agent was OOM-killed by the kernel"


@pytest.mark.parametrize(("returncode", "oom_kills"), [(1, 1), (-9, 0), (137, 3)])
def test_no_oom_cause_without_both_a_sigkill_and_a_cgroup_oom_kill(
    tmp_path: Path, returncode: int, oom_kills: int
) -> None:
    assert container_oom_cause(returncode, _cgroup(tmp_path, oom_kills, str(LIMIT_3584M))) is None


def test_missing_cgroup_files_give_no_oom_cause(tmp_path: Path) -> None:
    assert container_oom_cause(-9, str(tmp_path / "absent")) is None


def test_classify_execution_outcome_names_the_cgroup_oom_kill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cgroup_dir = _cgroup(tmp_path, 1, str(LIMIT_3584M))
    monkeypatch.setattr(executor_outcome, "container_oom_cause", lambda rc: container_oom_cause(rc, cgroup_dir))

    status, summary, _, _ = executor_outcome.classify_execution_outcome(AuthoringOutcome(turns=[TurnResult(-9)]))

    assert status == "failure"
    assert summary == (
        "Plan execution failed with exit code -9 (the agent was OOM-killed at the container's 3584 MiB memory limit)"
    )
