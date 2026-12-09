from __future__ import annotations

import logging
import os
import pathlib
import re
import shutil
import subprocess
from datetime import datetime

import pytest
from sandbox_executor import review_ensemble
from sandbox_executor.review_ensemble import ReviewerResult, run_reviewer

from tests.test_review_ensemble import FakeTurnRunner, make_request, report, seams

DISPATCHER = pathlib.Path(__file__).resolve().parent.parent / "entrypoint" / "role_dispatcher.sh"
UTC_STAMP = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z) ")
START_LINE = "Reviewer 1 (claude-agent, model=model-x) starting iteration 1"
COMPLETED_LINE = "Reviewer 1 (claude-agent) COMPLETED in 7.250s: critical 0, important 0, nit 0"


@pytest.fixture
def no_log_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(review_ensemble.logger, "hasHandlers", lambda: False)


def _stamped_lines(output: str) -> list[str]:
    return [line for line in output.splitlines() if UTC_STAMP.match(line)]


def _run_completed_reviewer(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> ReviewerResult:
    timestamps = iter([10.0, 17.25])
    monkeypatch.setattr(review_ensemble.time, "monotonic", lambda: next(timestamps))
    turn_runner = FakeTurnRunner(tmp_path, [("write", report("All good."))])
    return run_reviewer(make_request(tmp_path), 1, "claude-agent", "model-x", **seams(turn_runner))


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not available")
def test_dispatcher_exports_pythonunbuffered(tmp_path: pathlib.Path) -> None:
    env = {key: value for key, value in os.environ.items() if key != "HOLON_ROLE"}
    env["HOLON_ROOT_CA_PATH"] = str(tmp_path / "absent-ca.crt")
    env["HOLON_SECRET_BUNDLE_PATH"] = str(tmp_path / "absent-bundle.json")
    completed = subprocess.run(["bash", str(DISPATCHER), "env"], env=env, capture_output=True, text=True, check=True)
    assert "PYTHONUNBUFFERED=1" in completed.stdout.splitlines()


@pytest.mark.usefixtures("no_log_handler")
def test_completed_reviewer_prints_utc_stamped_start_and_end_lines(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _run_completed_reviewer(tmp_path, monkeypatch)
    stamped = _stamped_lines(capsys.readouterr().out)
    start = [position for position, line in enumerate(stamped) if line.endswith(START_LINE)]
    end = [position for position, line in enumerate(stamped) if line.endswith(COMPLETED_LINE)]
    assert len(start) == 1
    assert len(end) == 1
    assert start[0] < end[0]


@pytest.mark.usefixtures("no_log_handler")
def test_failed_reviewer_end_line_is_printed(capsys: pytest.CaptureFixture[str]) -> None:
    review_ensemble._logged(ReviewerResult.failed(2, "claude-agent", "model-x", "r2.md", "isolation failed"))
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    stamp = UTC_STAMP.match(lines[0])
    assert stamp is not None
    assert datetime.strptime(stamp.group(1), "%Y-%m-%dT%H:%M:%SZ")
    assert lines[0].endswith("Reviewer 2 (claude-agent) FAILED: critical 0, important 0, nit 0")


def test_configured_handler_receives_the_lines_and_nothing_is_printed(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO, logger="sandbox_executor.review_ensemble"):
        _run_completed_reviewer(tmp_path, monkeypatch)
    messages = [record.getMessage() for record in caplog.records]
    assert START_LINE in messages
    assert COMPLETED_LINE in messages
    assert _stamped_lines(capsys.readouterr().out) == []
