from __future__ import annotations

import argparse
import functools
import shlex
from pathlib import Path

from sandbox_executor.orchestration.slot_job_queue import UNSAFE_ID_CHARS, CommandJobQueue
from sandbox_executor.orchestration.slot_model_jobs import DEFAULT_JOB_TIMEOUT_SECONDS, ModelJobDispatcher
from sandbox_executor.orchestration.slot_orchestrator import OrchestratorSeams
from sandbox_executor.orchestration.slot_stage_runner import SlotStageRunner
from sandbox_executor.orchestration.work_queue import WorkEntry

MODEL_JOBS_DIR = "model-jobs"
_MISSING_INTENT_DIR = "watch-slots: --job-command requires --intent-dir"


def add_stage_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--job-command",
        type=shlex.split,
        default=None,
        help="Command that runs one model job; it is called with the job file and the result file paths appended "
        "and turns on the draft, verify and diagnose stages in table mode.",
    )
    parser.add_argument(
        "--intent-dir", default=None, help="Directory the draft stage writes intent files into (needs --job-command)."
    )
    parser.add_argument(
        "--job-timeout-seconds",
        type=float,
        default=DEFAULT_JOB_TIMEOUT_SECONDS,
        help=f"Seconds to wait for one model job before stopping it (default: {DEFAULT_JOB_TIMEOUT_SECONDS:g}).",
    )


def require_intent_dir(args: argparse.Namespace) -> None:
    if args.job_command and not args.intent_dir:
        raise SystemExit(_MISSING_INTENT_DIR)


def intent_files_in(intent_dir: Path, entry: WorkEntry) -> tuple[str, str]:
    token = UNSAFE_ID_CHARS.sub("-", entry.entry_id)
    return str(intent_dir / f"intent-{token}.json"), str(intent_dir / f"intent-coverage-{token}.json")


def stage_seams(args: argparse.Namespace, state_dir: Path) -> OrchestratorSeams | None:
    if not args.job_command:
        return None
    require_intent_dir(args)
    queue = CommandJobQueue(state_dir / MODEL_JOBS_DIR, args.job_command)
    dispatcher = ModelJobDispatcher(queue, args.job_timeout_seconds)
    intent_files = functools.partial(intent_files_in, Path(args.intent_dir))
    return OrchestratorSeams(stage_runner=SlotStageRunner(dispatcher, intent_files))
