from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections.abc import Callable
from functools import partial

from sandbox_executor.flow_run_log import resolve_flow_log_directory, resolve_flow_run_slug

ORDER = 62
DETACH_OPTION = "--detach"
CLI_PACKAGE = "sandbox_executor.cli"
UNRESOLVED_EXIT_CODE = 2
UNRESOLVED_MESSAGE = "cannot detach: the flow slug or the flow log directory could not be resolved"

FlowRun = Callable[[argparse.Namespace], int | None]


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    flow_parser = subparsers.choices["flow"]
    flow_parser.add_argument(
        DETACH_OPTION,
        action="store_true",
        help="run the flow in a new background session, print its PID and log path, and exit",
    )
    foreground_run: FlowRun = flow_parser.get_default("_run")
    flow_parser.set_defaults(_run=partial(_run_or_detach, foreground_run))


def _run_or_detach(foreground_run: FlowRun, args: argparse.Namespace) -> int | None:
    if getattr(args, "detach", False):
        return run(args, spawn=spawn_detached_flow)
    return foreground_run(args)


def detached_command(argv: list[str]) -> list[str]:
    return [sys.executable, "-m", CLI_PACKAGE, *(arg for arg in argv if arg != DETACH_OPTION)]


def spawn_detached_flow(command: list[str], cwd: str, log_path: str) -> int:
    # why: refusals, tracebacks and grandchild fd output bypass the recording tee, so the raw fds must append to the log
    with open(log_path, "ab") as log:
        child = subprocess.Popen(
            command,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            # why: a new session leaves the terminal's process group, so a terminal SIGHUP keeps the flow alive
            start_new_session=True,
            close_fds=True,
        )
    return child.pid


def run(
    args: argparse.Namespace,
    argv: list[str] | None = None,
    spawn: Callable[..., int] = spawn_detached_flow,
) -> int:
    slug = resolve_flow_run_slug(args)
    directory = resolve_flow_log_directory(args)
    if not slug or not directory:
        print(UNRESOLVED_MESSAGE, file=sys.stderr)
        return UNRESOLVED_EXIT_CODE
    os.makedirs(directory, exist_ok=True)
    log_path = os.path.join(directory, f"{slug}.log")
    command = detached_command(argv if argv is not None else sys.argv[1:])
    pid = spawn(command, cwd=os.getcwd(), log_path=log_path)
    print(f"detached flow {slug}: pid={pid} log={log_path}", flush=True)
    return 0
