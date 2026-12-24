from __future__ import annotations

import argparse
import contextlib
import dataclasses
import functools
import os
import subprocess
import sys
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from pathlib import Path
from typing import IO, Any

from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.intent_scope_check import ScopeEntry
from sandbox_executor.orchestration.flow_lease import default_lease_dir
from sandbox_executor.orchestration.flow_registry import FlowRecord, FlowRegistry, RecordOverlap
from sandbox_executor.orchestration.slot_launcher import SubprocessLauncher
from sandbox_executor.orchestration.slot_orchestrator import OrchestratorSeams

_sleep = time.sleep


def flow_registry_dir(args: argparse.Namespace) -> Path:
    lease_dir = getattr(args, "lease_dir", None)
    return Path(lease_dir) if lease_dir else default_lease_dir()


def watch_slots_registry_dir(args: argparse.Namespace, host_default: Callable[[], Path] = default_lease_dir) -> Path:
    if args.flow_lease_dir:
        return Path(args.flow_lease_dir)
    if args.lease_dir:
        return Path(args.lease_dir)
    return host_default()


def intent_scope_paths(intent_data: Any) -> tuple[str, ...]:
    scope = intent_data.get("scope") if isinstance(intent_data, dict) else None
    if not isinstance(scope, list):
        return ()
    parsed = [ScopeEntry.parse(entry).path for entry in scope if isinstance(entry, str)]
    return tuple(path for path in parsed if path)


def _flow_record(args: argparse.Namespace, context: Any, slug: str, host: str) -> FlowRecord:
    intent_path = getattr(args, "intent_file", None) or getattr(args, "checkpoint", None) or ""
    return FlowRecord(
        slug=slug,
        issue=str(getattr(context, "closing_issue", None) or ""),
        pid=os.getpid(),
        host=host,
        worktree=str(getattr(context, "target_worktree", "") or ""),
        intent_path=str(intent_path),
        scope=intent_scope_paths(getattr(context, "intent_data", None)),
        recorded_at=time.time(),
    )


def _overlap_lines(overlaps: Sequence[RecordOverlap]) -> list[str]:
    return [f"the launch's scope overlaps a {overlap.describe}" for overlap in overlaps]


def _claim_waiting_on_overlap(
    registry: FlowRegistry, record: FlowRecord, args: argparse.Namespace, refuse: bool
) -> None:
    # why: no deadline, matching refuse_overlapping_launch; a timed-out wait would only relaunch into the same refusal
    while overlaps := registry.claim(record, refuse_overlap=refuse):
        if getattr(args, "no_wait_on_overlap", False):
            raise CliRefusal("Error: " + "\n".join(_overlap_lines(overlaps)))
        poll = getattr(args, "overlap_poll_seconds", 60)
        print("\n".join([*_overlap_lines(overlaps), f"waiting; polling every {poll} s"]), file=sys.stderr)
        _sleep(poll)


@contextlib.contextmanager
def _held_record(
    registry: FlowRegistry, record: FlowRecord, args: argparse.Namespace, refuse: bool
) -> Generator[FlowRecord]:
    _claim_waiting_on_overlap(registry, record, args, refuse)
    try:
        yield record
    finally:
        registry.release(record)


def recorded_flow(
    args: argparse.Namespace, context: Any, slug: str, *, resumed: bool
) -> contextlib.AbstractContextManager[FlowRecord | None]:
    if getattr(args, "dry_run", False) or getattr(context, "dry_run", False):
        return contextlib.nullcontext()
    registry = FlowRegistry(flow_registry_dir(args))
    record = _flow_record(args, context, slug, registry.host)
    # why: a resume replays stages already admitted, so its own or a later record must never refuse it
    refuse = not resumed and not getattr(args, "allow_overlap", False)
    return _held_record(registry, record, args, refuse)


def spawn_with_lease_dir(
    lease_dir: Path, argv: Sequence[str], *, env: Mapping[str, str] | None = None, stderr: IO[bytes] | None = None
) -> subprocess.Popen[bytes]:
    flow_argv = [*argv, "--lease-dir", str(lease_dir)]
    return subprocess.Popen(flow_argv, env=env, stderr=stderr)


def open_pr_and_recorded_files(
    read_open_pr_files: Callable[[], frozenset[str] | None], registry: FlowRegistry
) -> frozenset[str] | None:
    open_pr_files = read_open_pr_files()
    # why: an unreadable GitHub keeps its refusal; joining the records would turn it into a blind launch
    if open_pr_files is None:
        return None
    return open_pr_files | registry.live_files()


def seams_reading_flow_registry(seams: OrchestratorSeams | None, registry_dir: Path) -> OrchestratorSeams:
    base = seams or OrchestratorSeams()
    plain_launcher = type(base.launcher) is SubprocessLauncher
    launcher = SubprocessLauncher(flow_lease_dir=registry_dir) if plain_launcher else base.launcher
    registry = FlowRegistry(registry_dir)
    read_files = functools.partial(open_pr_and_recorded_files, base.read_open_pr_files, registry)
    return dataclasses.replace(base, launcher=launcher, read_open_pr_files=read_files)


def table_seams(
    seams: OrchestratorSeams | None, registry_dir: Path, host_default_dir: Path
) -> OrchestratorSeams | None:
    # why: holon flow without --lease-dir records in the host default already, so plain table mode keeps its defaults
    if seams is None and registry_dir == host_default_dir:
        return None
    return seams_reading_flow_registry(seams, registry_dir)
