# why: a turn is one assistant response, not a runner process; a non-streaming CLI shows a response boundary only via
# why: its side effects (artefact growth, a working-tree change, tool CPU), so the turn budget runs between those.
import logging
import os
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from sandbox_executor import turn_process_table, turn_streams, turn_supervision
from sandbox_executor.artefacts import ArtefactReport, ArtefactSpec, build_reprompt, validate_artefact
from sandbox_executor.budgets import BudgetBreach, Clock, Sleeper, StageTimer, TurnBudgets
from sandbox_executor.flow_observability import record_turn_observability
from sandbox_executor.ledger import ActionRecord, append_action_record, generate_action_id
from sandbox_executor.review_scoped_guard import default_targeted_turn_env
from sandbox_executor.runner_dispatch_tables import WRAPPED_AGENT_PROCESS_NAMES
from sandbox_executor.turn_telemetry import (
    TokenUsage,
    ToolCallStats,
    aggregate_token_usage,
    aggregate_tool_call_stats,
)
from sandbox_executor.turn_telemetry import parse_token_usage as parse_token_usage
from sandbox_executor.turn_telemetry import parse_tool_call_stats as parse_tool_call_stats

logger = logging.getLogger(__name__)

TERMINATION_GRACE_SECONDS = 10.0
POLL_INTERVAL_SECONDS = 1.0

_TRUNCATION_REASONS = frozenset({"length", "max_tokens", "maxtokens"})


@dataclass
class TurnResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""
    breach: BudgetBreach | None = None
    elapsed_seconds: float = 0.0
    stop_reason: str | None = None
    background_commands: tuple[str, ...] = ()
    token_usage: TokenUsage | None = None
    tool_call_stats: ToolCallStats | None = None
    start_error: str | None = None
    tool_calls: tuple[dict[str, Any], ...] = ()

    @property
    def truncated(self) -> bool:
        return (self.stop_reason or "").lower() in _TRUNCATION_REASONS


def process_name(pid: int, proc_root: str = "/proc") -> str | None:
    comm_path = os.path.join(proc_root, str(pid), "comm")
    try:
        with open(comm_path, encoding="utf-8", errors="replace") as handle:
            return handle.read().strip() or None
    except OSError as exc:
        logger.debug("Unable to read %s for pid %s (%s): %s", comm_path, pid, type(exc).__name__, exc)
    if os.path.isdir(proc_root):
        return None
    try:
        result = subprocess.run(
            ["ps", "-o", "comm=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=turn_process_table.PS_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    name = result.stdout.strip() if result.returncode == 0 else ""
    return os.path.basename(name)[:15] or None


def descendant_cpu_seconds(
    root_pid: int,
    table_source: Callable[[], turn_process_table.ProcessTable | None] = turn_process_table.process_table,
    name_of: Callable[[int], str | None] = process_name,
    agent_names: frozenset[str] = WRAPPED_AGENT_PROCESS_NAMES,
) -> dict[int, float] | None:
    table = table_source()
    if table is None:
        return None
    members = turn_process_table._descendant_members(table, root_pid)
    agent_pids = turn_process_table._agent_pids(table, root_pid, name_of, agent_names)
    sample = {pid: table[pid][2] + table[pid][3] for pid in members - agent_pids if pid in table}
    for pid in agent_pids:
        reaped = table[pid][3] if pid in table else 0.0
        if reaped > 0:
            sample[pid] = reaped
    return sample


def descendant_commands(
    root_pid: int,
    table_source: Callable[[], turn_process_table.ProcessTable | None] = turn_process_table.process_table,
    name_of: Callable[[int], str | None] = process_name,
    command_of: Callable[[int], str | None] = turn_process_table.process_command,
    agent_names: frozenset[str] = WRAPPED_AGENT_PROCESS_NAMES,
) -> dict[int, str] | None:
    table = table_source()
    if table is None:
        return None
    members = turn_process_table._descendant_members(table, root_pid) - turn_process_table._agent_pids(
        table, root_pid, name_of, agent_names
    )
    commands = {pid: command_of(pid) for pid in sorted(members) if pid in table}
    return {pid: command for pid, command in commands.items() if command}


@dataclass(frozen=True)
class TurnConfig:
    stdin_file: str | None = None
    turn_budgets: TurnBudgets | None = None
    stage_timer: StageTimer | None = None
    stage: str = "turn"
    watch_path: str | None = None
    watch_tree: str | None = None
    cwd: str | None = None
    env: Mapping[str, str] | None = None
    clock: Clock = time.monotonic
    sleeper: Sleeper = time.sleep
    popen_factory: Callable[..., Any] = subprocess.Popen
    killpg: Callable[[int, int], None] = os.killpg
    getpgid: Callable[[int], int] = os.getpgid
    poll_interval: float = POLL_INTERVAL_SECONDS
    grace_seconds: float = TERMINATION_GRACE_SECONDS
    tool_sampler: turn_process_table.ToolSampler | None = descendant_cpu_seconds
    child_lister: turn_process_table.ChildLister | None = descendant_commands


@dataclass(frozen=True)
class TurnRequest:
    cmd: list[str]
    config: TurnConfig = field(default_factory=TurnConfig)


def _resolve_turn_request(
    cmd: list[str] | TurnRequest,
    config: TurnConfig | None,
    kwargs: Mapping[str, Any],
) -> TurnRequest:
    if isinstance(cmd, TurnRequest):
        if config is not None:
            raise TypeError("Pass either a TurnRequest or config, not both")
        resolved = replace(cmd.config, **kwargs) if kwargs else cmd.config
        return TurnRequest(cmd=cmd.cmd, config=resolved)
    base = config if config is not None else TurnConfig()
    resolved = replace(base, **kwargs) if kwargs else base
    return TurnRequest(cmd=cmd, config=resolved)


def run_turn(
    cmd: list[str] | TurnRequest,
    *,
    config: TurnConfig | None = None,
    **kwargs: Any,
) -> TurnResult:
    request = _resolve_turn_request(cmd, config, kwargs)
    cfg = request.config
    if cfg.env is None and (guard_env := default_targeted_turn_env(cfg.cwd)) is not None:
        cfg = replace(cfg, env=guard_env)
        request = TurnRequest(cmd=request.cmd, config=cfg)
    start = cfg.clock()
    started_utc = datetime.now(UTC).isoformat()
    try:
        proc = turn_supervision._spawn_turn_process(request)
    except OSError as exc:
        result = TurnResult(
            returncode=127,
            stderr=f"Failed to start agent: {exc}",
            elapsed_seconds=max(0.0, cfg.clock() - start),
            start_error=exc.strerror or str(exc),
        )
        record_turn_observability(cfg, result, "", started_utc, cmd=request.cmd)
        return result

    readers = turn_streams._start_stream_readers(proc)
    state = turn_supervision._init_supervision_state(cfg, start)
    breach = turn_supervision._supervise_process(proc, readers, cfg, state)
    # why: observed before the pipe-holder path below may stop the leftovers.
    background_commands = (
        turn_supervision._report_background_commands(cfg.child_lister, proc.pid) if breach is None else ()
    )
    raw_stdout, raw_stderr = turn_streams._drain_readers(proc, readers, cfg)
    stdout, stderr, stop_reason, token_usage, stats = turn_streams._decoded_turn_output(raw_stdout, raw_stderr)
    result = TurnResult(
        returncode=proc.returncode if proc.returncode is not None else -1,
        stdout=stdout,
        stderr=stderr,
        breach=breach,
        elapsed_seconds=max(0.0, cfg.clock() - start),
        stop_reason=stop_reason,
        background_commands=background_commands,
        token_usage=token_usage,
        tool_call_stats=stats,
    )
    record = record_turn_observability(cfg, result, raw_stdout, started_utc, cmd=request.cmd)
    result.tool_calls = tuple(record["tool_calls"])
    return result


@dataclass
class AuthoringOutcome:
    turns: list[TurnResult] = field(default_factory=list)
    report: ArtefactReport | None = None
    follow_up: str | None = None
    budget_failure: BudgetBreach | None = None

    @property
    def last(self) -> TurnResult:
        return self.turns[-1]

    @property
    def first(self) -> TurnResult:
        return self.turns[0]

    @property
    def breach(self) -> BudgetBreach | None:
        breaches = [result.breach for result in self.turns if result.breach is not None]
        return breaches[-1] if breaches else None

    @property
    def token_usage(self) -> TokenUsage | None:
        return aggregate_token_usage(result.token_usage for result in self.turns)

    @property
    def tool_call_stats(self) -> ToolCallStats | None:
        return aggregate_tool_call_stats(result.tool_call_stats for result in self.turns)

    @property
    def elapsed_seconds(self) -> float:
        return sum(max(0.0, result.elapsed_seconds) for result in self.turns)


TurnRunner = Callable[..., TurnResult]


# why: runner CLIs start every invocation as a fresh session, so the context is prepended to the one follow-up; callers
# why: whose follow-up cannot finish the stage's real work treat a breach of the first turn as a failure regardless.
def supervise_authoring_turn(  # noqa: PLR0913
    build_cmd: Callable[[str], list[str]],
    prompt: str,
    *,
    artefact_path: str,
    artefact_rel: str,
    spec: ArtefactSpec,
    stage: str,
    turn_budgets: TurnBudgets,
    stage_timer: StageTimer,
    run: TurnRunner = run_turn,
    modify_code: bool = True,
    context: str = "",
    watch_tree: str | None = None,
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
    stdin_file: str | None = None,
    prompt_file: str | None = None,
    on_turn_boundary: Callable[[int], str | None] | None = None,
) -> AuthoringOutcome:
    outcome = AuthoringOutcome()

    def turn(text: str) -> TurnResult:
        if prompt_file is not None:
            prompt_dir = os.path.dirname(os.path.abspath(prompt_file))
            if prompt_dir:
                os.makedirs(prompt_dir, exist_ok=True)
            with open(prompt_file, "w", encoding="utf-8") as pf:
                pf.write(text)
        result = run(
            build_cmd(text),
            stdin_file=stdin_file,
            turn_budgets=turn_budgets,
            stage_timer=stage_timer,
            stage=stage,
            watch_path=artefact_path,
            watch_tree=watch_tree,
            cwd=cwd,
            env=env,
        )
        outcome.turns.append(result)
        return result

    def run_follow_up(instruction: str) -> TurnResult:
        notice = (on_turn_boundary(len(outcome.turns)) or "").strip() if on_turn_boundary is not None else ""
        full_instruction = f"{instruction}\n\n{notice}" if notice else instruction
        return turn(f"{context}\n\n{full_instruction}" if context else full_instruction)

    first = turn(prompt)
    report = validate_artefact(artefact_path, spec)
    if first.breach is not None:
        logger.warning(
            "Agent turn breached its %s budget; salvaged %s bytes of %s",
            first.breach.budget_name,
            report.size,
            artefact_rel,
        )
        if not report.complete and stage_timer.has_time_left():
            outcome.follow_up = "resume"
            run_follow_up(build_reprompt(report.missing_labels(), artefact_rel, partial=True, modify_code=modify_code))
            report = validate_artefact(artefact_path, spec)
    elif report.exists and not report.complete and stage_timer.has_time_left():
        outcome.follow_up = "reprompt"
        logger.info("Re-prompting once for missing content: %s", report.describe())
        run_follow_up(build_reprompt(report.missing_labels(), artefact_rel, modify_code=modify_code))
        report = validate_artefact(artefact_path, spec)

    outcome.report = report
    breaches = [result.breach for result in outcome.turns if result.breach is not None]
    if breaches and not report.usable:
        outcome.budget_failure = breaches[-1]
    return outcome


# why: the single writer of the ACT-BUDGET action, so a stage failure yields exactly one record.
def record_budget_failure(  # noqa: PLR0913
    ledger_path: str,
    breach: BudgetBreach,
    *,
    record_id: str,
    target: str,
    clock_elapsed: float | None = None,
    reason: str = "resume did not recover",
) -> dict[str, Any]:
    context = breach.describe()
    if clock_elapsed is not None:
        context += f"; stage elapsed {clock_elapsed:.1f} s"
    record = ActionRecord(
        action_id=generate_action_id("ACT-BUDGET"),
        execution_id=record_id,
        action=f"{breach.stage} stage stopped: {breach.budget_name} budget exceeded and {reason}",
        category="budget",
        target=target,
        outcome="failure",
        event_type="budget_breach",
        labels=["budget", breach.stage, breach.budget_name],
        error_context=context,
        stage=breach.stage,
        budget_name=breach.budget_name,
        budget_seconds=round(breach.budget_seconds, 3),
        elapsed_seconds=round(breach.elapsed_seconds, 3),
    )
    os.makedirs(os.path.dirname(ledger_path) or ".", exist_ok=True)
    return append_action_record(ledger_path, record)
