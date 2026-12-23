from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Sequence
from pathlib import Path

from sandbox_executor.orchestration.slot_readiness_check import HolonLaunchCheck
from sandbox_executor.orchestration.work_queue import WorkEntry

_ENTRY = WorkEntry(entry_id="42", pick_class="launch_ready")


def _intent_files(entry: WorkEntry) -> tuple[str, str]:
    return f"/intents/intent-{entry.entry_id}.json", f"/intents/coverage-{entry.entry_id}.json"


class _Run:
    def __init__(self, stdout: str, returncode: int = 0) -> None:
        self.stdout = stdout
        self.returncode = returncode
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        return subprocess.CompletedProcess(list(argv), self.returncode, self.stdout, "")


def _refusal_for(report: object, returncode: int = 0) -> str | None:
    run = _Run(report if isinstance(report, str) else json.dumps(report), returncode)
    return HolonLaunchCheck(run, "/work/tree", _intent_files, repo="owner/repo").refusal(_ENTRY)


def test_the_launch_check_argv_is_exact() -> None:
    run = _Run(json.dumps({"ok": True, "errors": [], "gates": []}))
    HolonLaunchCheck(run, "/work/tree", _intent_files, repo="owner/repo").refusal(_ENTRY)
    assert run.calls == [
        [
            "holon",
            "launch-check",
            "/intents/intent-42.json",
            "--target-worktree",
            "/work/tree",
            "--issue",
            "owner/repo#42",
            "--coverage",
            "/intents/coverage-42.json",
            "--full-suite",
            "deferred",
            "--json",
        ]
    ]


def test_an_ok_report_is_no_refusal() -> None:
    assert _refusal_for({"ok": True, "errors": [], "gates": [{"name": "ci", "status": "ok"}]}) is None


def test_a_refusal_joins_errors_and_failed_gates_on_one_line() -> None:
    report = {
        "ok": False,
        "errors": ["scope file missing:\n pkg/a.py"],
        "gates": [{"name": "base_ci", "status": "blocked"}, {"name": "overlap", "status": "ok"}],
    }
    refusal = _refusal_for(report, returncode=1)
    assert refusal == "scope file missing: pkg/a.py; gate base_ci blocked"
    assert "\n" not in refusal


def test_garbage_output_is_a_refusal_naming_the_exit_code() -> None:
    assert _refusal_for("Traceback", returncode=2) == "launch-check refused the intent (exit 2)"


def test_a_not_ok_report_without_reasons_is_still_a_refusal() -> None:
    assert _refusal_for({"ok": False}, returncode=1) == "launch-check refused the intent (exit 1)"


def test_a_launch_check_that_cannot_start_is_a_refusal() -> None:
    def missing(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("holon")

    refusal = HolonLaunchCheck(missing, "/work/tree", _intent_files, repo="owner/repo").refusal(_ENTRY)
    assert refusal is not None
    assert refusal.startswith("launch-check could not start")


def test_the_intent_written_at_stamp_is_the_newest_intent_file(tmp_path: Path) -> None:
    intent, coverage = tmp_path / "intent.json", tmp_path / "coverage.json"
    intent.write_text("{}", encoding="utf-8")
    coverage.write_text("{}", encoding="utf-8")
    os.utime(intent, (100.0, 100.0))
    os.utime(coverage, (200.0, 200.0))
    check = HolonLaunchCheck(_Run(""), "/work/tree", lambda entry: (str(intent), str(coverage)), repo="owner/repo")
    assert check.intent_written_at(_ENTRY) == 200.0
    unwritten = HolonLaunchCheck(_Run(""), "/work/tree", _intent_files, repo="owner/repo")
    assert unwritten.intent_written_at(_ENTRY) == 0.0
