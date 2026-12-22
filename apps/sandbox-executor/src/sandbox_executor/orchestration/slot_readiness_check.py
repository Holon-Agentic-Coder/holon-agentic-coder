from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.work_queue import WorkEntry

CommandRunner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]
IntentFiles = Callable[[WorkEntry], tuple[str, str]]

GATE_OK = "ok"


def run_command(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), capture_output=True, text=True, check=False)


def _report(stdout: str) -> dict[str, Any] | None:
    try:
        report = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    return report if isinstance(report, dict) else None


def _failed_gate_names(report: dict[str, Any]) -> list[str]:
    gates = report.get("gates")
    listed = gates if isinstance(gates, list) else []
    return [
        f"gate {gate.get('name')} {gate.get('status')}"
        for gate in listed
        if isinstance(gate, dict) and gate.get("status") != GATE_OK
    ]


class HolonLaunchCheck:
    def __init__(
        self, run: CommandRunner, target_worktree: str | Path, intent_files: IntentFiles, *, repo: str
    ) -> None:
        self._run = run
        self._target_worktree = str(target_worktree)
        self._intent_files = intent_files
        self._repo = repo

    def argv(self, entry: WorkEntry) -> list[str]:
        intent_path, coverage_path = self._intent_files(entry)
        return [
            "holon",
            "launch-check",
            intent_path,
            "--target-worktree",
            self._target_worktree,
            "--issue",
            f"{self._repo}#{entry.entry_id}",
            "--coverage",
            coverage_path,
            "--full-suite",
            "deferred",
            "--json",
        ]

    def intent_written_at(self, entry: WorkEntry) -> float:
        stamps = []
        for path in self._intent_files(entry):
            try:
                stamps.append(Path(path).stat().st_mtime)
            except OSError:
                continue
        return max(stamps, default=0.0)

    def refusal(self, entry: WorkEntry) -> str | None:
        try:
            completed = self._run(self.argv(entry))
        except (OSError, subprocess.SubprocessError) as exc:
            start_failure = " ".join(str(exc).split())
            return f"launch-check could not start; {start_failure}" if start_failure else "launch-check could not start"
        report = _report(completed.stdout)
        if report is not None and report.get("ok") is True:
            return None
        errors = report.get("errors") if report is not None else None
        reasons = [*(errors if isinstance(errors, list) else []), *(_failed_gate_names(report) if report else [])]
        joined = "; ".join(" ".join(str(reason).split()) for reason in reasons if str(reason).strip())
        return joined or f"launch-check refused the intent (exit {completed.returncode})"
