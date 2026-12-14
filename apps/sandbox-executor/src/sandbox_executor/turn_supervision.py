import contextlib
import logging
import os
import signal
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from sandbox_executor.budgets import DEFAULT_TURN_SECONDS, BudgetBreach, Clock, Sleeper, StageTimer, TurnBudgets
from sandbox_executor.turn_process_table import ChildLister, ToolSampler
from sandbox_executor.turn_streams import _extract_reader_lines, _stream_line_kind, _StreamReader

# why: the turn logger name is shared so every warning caplog assertion on it keeps matching after the split.
logger = logging.getLogger("sandbox_executor.turns")

# why: executor turns edit many files, not just their notes, so the whole tree is scanned, but at most this often.
TREE_SCAN_INTERVAL_SECONDS = 15.0
# why: 5 % of one core between samples counts as tool progress, so idle helpers that wake up now and then do not.
TOOL_SCAN_INTERVAL_SECONDS = 10.0
TOOL_CPU_PROGRESS_SECONDS = 0.5
_TREE_SKIP_DIRS = frozenset({".git", ".venv", "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache"})


class _TurnConfig(Protocol):
    @property
    def stdin_file(self) -> str | None: ...

    @property
    def turn_budgets(self) -> TurnBudgets | None: ...

    @property
    def stage_timer(self) -> StageTimer | None: ...

    @property
    def stage(self) -> str: ...

    @property
    def watch_path(self) -> str | None: ...

    @property
    def watch_tree(self) -> str | None: ...

    @property
    def cwd(self) -> str | None: ...

    @property
    def env(self) -> Mapping[str, str] | None: ...

    @property
    def clock(self) -> Clock: ...

    @property
    def sleeper(self) -> Sleeper: ...

    @property
    def popen_factory(self) -> Callable[..., Any]: ...

    @property
    def killpg(self) -> Callable[[int, int], None]: ...

    @property
    def getpgid(self) -> Callable[[int], int]: ...

    @property
    def poll_interval(self) -> float: ...

    @property
    def grace_seconds(self) -> float: ...

    @property
    def tool_sampler(self) -> ToolSampler | None: ...

    @property
    def child_lister(self) -> ChildLister | None: ...


class _TurnRequest(Protocol):
    @property
    def cmd(self) -> list[str]: ...

    @property
    def config(self) -> _TurnConfig: ...


def _file_state(path: str | None) -> tuple[int, int] | None:
    if not path:
        return None
    try:
        info = os.stat(path)
    except OSError:
        return None
    return info.st_size, info.st_mtime_ns


def _tree_mtime(root: str | None) -> int | None:
    if not root or not os.path.isdir(root):
        return None
    newest = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _TREE_SKIP_DIRS]
        for name in filenames:
            try:
                newest = max(newest, os.stat(os.path.join(dirpath, name)).st_mtime_ns)
            except OSError:
                continue
    return newest


# why: only the group the child leads is signalled, so the entrypoint and its salvage path survive.
def _terminate_group(proc: Any, config: _TurnConfig) -> None:
    try:
        child_pgid = config.getpgid(proc.pid)
    except (ProcessLookupError, OSError):
        child_pgid = None
    try:
        own_pgid = config.getpgid(0)
    except OSError:
        own_pgid = None

    def send(sig: int) -> None:
        if child_pgid is not None and child_pgid != own_pgid:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                config.killpg(child_pgid, sig)
        else:
            logger.warning("Agent shares the entrypoint process group; signalling the agent process only")
            with contextlib.suppress(OSError):
                proc.send_signal(sig)

    send(signal.SIGTERM)
    deadline = config.clock() + config.grace_seconds
    while proc.poll() is None and config.clock() < deadline:
        config.sleeper(config.poll_interval)
    if proc.poll() is None:
        send(signal.SIGKILL)
    try:
        proc.wait(timeout=config.grace_seconds)
    except subprocess.TimeoutExpired:
        logger.warning("Agent process %s did not exit after SIGKILL", getattr(proc, "pid", "?"))


# why: docker's promotional and diagnostic hints would otherwise pollute captured agent output.
def build_turn_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    effective_env = dict(os.environ) if env is None else dict(env)
    effective_env["DOCKER_CLI_HINTS"] = "false"
    return effective_env


# why: a non-streaming runner cannot signal liveness mid-response, so it gets the turn budget, and silence stays bounded
# why: by DEFAULT_TURN_SECONDS when the turn timeout is unlimited.
def silence_window(budgets: TurnBudgets, streaming: bool) -> float:
    if streaming:
        return budgets.stall_seconds
    turn = DEFAULT_TURN_SECONDS if budgets.turn_seconds is None else budgets.turn_seconds
    return max(budgets.stall_seconds, turn)


def _turn_breach(
    budgets: TurnBudgets, turn_observable: bool, now: float, last_progress: float, stage: str
) -> BudgetBreach | None:
    if budgets.turn_seconds is None or not turn_observable or now - last_progress < budgets.turn_seconds:
        return None
    return BudgetBreach(stage, "turn", budgets.turn_seconds, now - last_progress)


def _live_children(child_lister: ChildLister | None, pid: int) -> dict[int, str]:
    if child_lister is None:
        return {}
    try:
        return child_lister(pid) or {}
    except (OSError, subprocess.SubprocessError):
        return {}


# why: a command backgrounded with `&` stays in the runner's process group and cannot report back after the turn.
def _report_background_commands(child_lister: ChildLister | None, pid: int) -> tuple[str, ...]:
    leftovers = _live_children(child_lister, pid)
    if leftovers:
        logger.warning(
            "Agent turn ended with background command(s) still running: %s; a backgrounded command cannot report back "
            "after the turn ends, so run tests and lint in the foreground",
            "; ".join(f"{command} (pid {child})" for child, command in sorted(leftovers.items())),
        )
    return tuple(leftovers[child] for child in sorted(leftovers))


@dataclass
class _SupervisionState:
    budgets: TurnBudgets
    start: float
    last_activity: float
    last_progress: float
    turn_observable: bool
    streaming: bool = False
    seen_counts: list[int] = field(default_factory=lambda: [0, 0])
    partial_lines: list[bytes] = field(default_factory=lambda: [b"", b""])
    seen_file: tuple[int, int] | None = None
    seen_tree: int | None = None
    last_tree_scan: float = 0.0
    seen_tools: dict[int, float] | None = None
    last_tool_scan: float | None = None
    live_children: dict[int, str] = field(default_factory=dict)


def _init_supervision_state(config: _TurnConfig, start: float) -> _SupervisionState:
    return _SupervisionState(
        budgets=config.turn_budgets or TurnBudgets(),
        start=start,
        last_activity=start,
        # why: streamed output does not close a response, so only artefact, tree or tool progress resets this.
        last_progress=start,
        turn_observable=bool(config.watch_path or config.watch_tree),
        # why: the shorter stall window is a meaningful liveness check only once the runner streamed in this response.
        streaming=False,
        seen_file=_file_state(config.watch_path),
        seen_tree=_tree_mtime(config.watch_tree),
        last_tree_scan=start,
    )


def _spawn_turn_process(request: _TurnRequest) -> Any:
    cfg = request.config
    popen_kwargs: dict[str, Any] = {
        "cwd": cfg.cwd,
        "env": build_turn_env(cfg.env),
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "start_new_session": True,
    }
    if cfg.stdin_file is not None and os.path.exists(cfg.stdin_file):
        with open(cfg.stdin_file, "rb") as stdin_stream:
            return cfg.popen_factory(request.cmd, stdin=stdin_stream, **popen_kwargs)
    return cfg.popen_factory(request.cmd, **popen_kwargs)


def _poll_tool_progress(state: _SupervisionState, config: _TurnConfig, pid: int, now: float) -> None:
    if config.tool_sampler is None and config.child_lister is None:
        return
    if state.last_tool_scan is not None and now - state.last_tool_scan < TOOL_SCAN_INTERVAL_SECONDS:
        return
    state.last_tool_scan = now
    state.live_children = _live_children(config.child_lister, pid)
    sample = config.tool_sampler(pid) if config.tool_sampler is not None else None
    if sample is None:
        return
    # why: a tool call is a response boundary, so its CPU time is progress, not part of a response.
    if (
        state.seen_tools is not None
        and sum(max(0.0, cpu - state.seen_tools.get(child, 0.0)) for child, cpu in sample.items())
        >= TOOL_CPU_PROGRESS_SECONDS
    ):
        state.last_activity, state.last_progress, state.streaming = now, now, False
    state.seen_tools = sample


def _apply_stream_lines(state: _SupervisionState, lines: list[str], now: float) -> None:
    for line in lines:
        kind = _stream_line_kind(line)
        if kind == "tool_call":
            state.last_progress, state.streaming = now, False
        elif kind in ("text", "thinking"):
            state.streaming = kind == "text"


def _poll_stream_activity(state: _SupervisionState, readers: list[_StreamReader], now: float) -> None:
    for idx, reader in enumerate(readers):
        if not hasattr(reader, "drain_new_chunks"):
            if reader.count != state.seen_counts[idx]:
                state.seen_counts[idx], state.last_activity, state.streaming = reader.count, now, True
            continue
        count, chunks = reader.drain_new_chunks()
        if count == state.seen_counts[idx] and not chunks:
            continue
        state.seen_counts[idx], state.last_activity = count, now
        if chunks:
            lines, state.partial_lines[idx] = _extract_reader_lines(state.partial_lines[idx], chunks)
            _apply_stream_lines(state, lines, now)


def _poll_progress(
    state: _SupervisionState, config: _TurnConfig, readers: list[_StreamReader], pid: int, now: float
) -> None:
    _poll_stream_activity(state, readers, now)
    file_state = _file_state(config.watch_path)
    if file_state is not None and file_state != state.seen_file:
        state.seen_file, state.last_activity, state.last_progress, state.streaming = file_state, now, now, False
    if config.watch_tree and now - state.last_tree_scan >= TREE_SCAN_INTERVAL_SECONDS:
        state.last_tree_scan = now
        tree_state = _tree_mtime(config.watch_tree)
        if tree_state is not None and tree_state != state.seen_tree:
            state.seen_tree, state.last_activity, state.last_progress, state.streaming = tree_state, now, now, False
    _poll_tool_progress(state, config, pid, now)


def _evaluate_breach(state: _SupervisionState, config: _TurnConfig, now: float) -> BudgetBreach | None:
    # why: a live child (a quiet foreground tool or a persistent helper) disables the short streaming stall window,
    # why: leaving the turn timeout to bound the turn.
    stall_window = silence_window(state.budgets, state.streaming and not state.live_children)
    breach = _turn_breach(state.budgets, state.turn_observable, now, state.last_progress, config.stage)
    if breach is not None:
        return breach
    if state.budgets.stall_seconds > 0 and now - state.last_activity >= stall_window:
        return BudgetBreach(config.stage, "stall", stall_window, now - state.last_activity)
    if config.stage_timer is not None and config.stage_timer.breached():
        return config.stage_timer.breach()
    return None


def _supervise_process(
    proc: Any, readers: list[_StreamReader], config: _TurnConfig, state: _SupervisionState
) -> BudgetBreach | None:
    breach: BudgetBreach | None = None
    try:
        while proc.poll() is None:
            now = config.clock()
            _poll_progress(state, config, readers, proc.pid, now)
            breach = _evaluate_breach(state, config, now)
            if breach is not None:
                logger.warning("Stopping agent turn: %s", breach.describe())
                if state.live_children:
                    logger.warning(
                        "Live command(s) at stop: %s",
                        "; ".join(f"{command} (pid {child})" for child, command in sorted(state.live_children.items())),
                    )
                _terminate_group(proc, config)
                break
            config.sleeper(config.poll_interval)
    except BaseException:
        # why: never leave the agent's process group running when supervision itself fails or is interrupted.
        with contextlib.suppress(Exception):
            if proc.poll() is None:
                _terminate_group(proc, config)
        raise
    return breach
