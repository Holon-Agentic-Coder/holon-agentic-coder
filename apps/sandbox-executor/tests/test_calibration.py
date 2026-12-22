from __future__ import annotations

import json
import sys
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.calibration import (
    ActualMetrics,
    CalibrationReport,
    EntropyFactors,
    PredictedMetrics,
    compute_calibration_deltas,
    extract_branch_components,
    fetch_remote_ref_if_needed,
    resolve_commit_sha,
    resolve_git_ref,
    run_calibrate,
)
from sandbox_executor.cli import main as cli_main


def _completed_process(returncode: int = 0, stdout: str = "", stderr: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def test_predicted_metrics_defaults_and_dict() -> None:
    pm = PredictedMetrics(p_success=0.95, entropy=1.5, impact=70.0, cost=3.0, learning_value=2.0, ev=60.0)
    d = asdict(pm)
    assert d["p_success"] == 0.95
    assert d["entropy"] == 1.5
    assert d["impact"] == 70.0
    assert d["cost"] == 3.0
    assert d["learning_value"] == 2.0
    assert d["ev"] == 60.0


def test_actual_metrics_defaults_and_dict() -> None:
    am = ActualMetrics(
        p_success=1.0,
        entropy=0.4,
        impact=70.0,
        cost=2.5,
        learning_value=2.0,
        ev=67.38,
        duration_seconds=45.2,
        tokens=1250,
        exit_code=0,
        test_pass_rate=1.0,
        files_changed=2,
        insertions=50,
        deletions=5,
        tool_call_failures=2,
        tool_call_count=10,
    )
    d = asdict(am)
    assert d["p_success"] == 1.0
    assert d["exit_code"] == 0
    assert d["duration_seconds"] == 45.2
    assert d["tokens"] == 1250
    assert d["tool_call_failures"] == 2
    assert d["tool_call_count"] == 10
    assert d["files_changed"] == 2


def test_actual_metrics_telemetry_defaults_to_unmeasured() -> None:
    d = asdict(ActualMetrics())
    assert (d["duration_seconds"], d["tokens"], d["tool_call_count"], d["tool_call_failures"]) == (
        None,
        None,
        None,
        None,
    )


def test_entropy_factors_dict() -> None:
    ef = EntropyFactors(ssa=(0.6, 0.4), irr=(0.0, 0.0), cl=(0.1, 0.0), ser=(0.0, 0.0), nov=(0.4, 0.4))
    d = ef.to_dict()
    assert d["ssa"]["predicted"] == 0.6
    assert d["ssa"]["observed"] == 0.4
    assert d["cl"]["predicted"] == 0.1


def test_calibration_report_with_merge_telemetry() -> None:
    pm = PredictedMetrics()
    am = ActualMetrics()
    deltas, ratings, biases = compute_calibration_deltas(pm, am)
    ef = EntropyFactors()
    cr = CalibrationReport(
        plan_id="P-1",
        execution_id="E-1",
        intent_branch="I-1/_",
        plan_branch="I-1/P-1/_",
        execution_branch="I-1/P-1/E-1/_",
        calibrated_branch="I-1/P-1/E-1/calibrated",
        agent_id="test-agent",
        agent_version="1.0",
        model_name="test-model",
        timestamp="2026-10-12T00:00:00.000Z",
        predicted=pm,
        actual=am,
        deltas=deltas,
        entropy_factors=ef,
        accuracy_ratings=ratings,
        bias_directions=biases,
        markdown_content="# Test",
        base_sha="base_sha_123",
        merge_base_sha="mb_sha_456",
        merged_commit_count=2,
    )
    d = cr.to_dict()
    assert d["base_sha"] == "base_sha_123"
    assert d["merge_base_sha"] == "mb_sha_456"
    assert d["merged_commit_count"] == 2


def test_extract_full_branch() -> None:
    branch = (
        "I-1790379374-add-holon-calibrate-command/"
        "P-1790379384-antigravity-agent-gemini-3.8-flash-medium/"
        "E-1790379620-antigravity-agent-gemini-3.8-flash-medium/_"
    )
    comp = extract_branch_components(branch)
    assert comp["intent_id"] == "I-1790379374-add-holon-calibrate-command"
    assert comp["plan_id"] == "P-1790379384-antigravity-agent-gemini-3.8-flash-medium"
    assert comp["execution_id"] == "E-1790379620-antigravity-agent-gemini-3.8-flash-medium"
    assert comp["intent_branch"] == "I-1790379374-add-holon-calibrate-command/_"
    assert (
        comp["plan_branch"]
        == "I-1790379374-add-holon-calibrate-command/P-1790379384-antigravity-agent-gemini-3.8-flash-medium/_"
    )


def test_extract_short_execution_id() -> None:
    comp = extract_branch_components("E-1787051559-antigravity-agent-gemini-3.5-flash")
    assert comp["execution_id"] == "E-1787051559-antigravity-agent-gemini-3.5-flash"
    assert comp["plan_id"] == ""


def test_extract_raw_commit_sha() -> None:
    sha = "e5c607b1234567890abcdef1234567890abcdef1"
    comp = extract_branch_components(sha)
    assert comp["execution_id"] == sha
    assert comp["execution_branch"] == sha


def test_resolve_commit_sha_valid(monkeypatch: pytest.MonkeyPatch) -> None:
    sha = "1234567890abcdef1234567890abcdef12345678"
    monkeypatch.setattr("subprocess.run", lambda *_args, **_kwargs: _completed_process(0, f"{sha}\n"))
    assert resolve_commit_sha("HEAD") == sha


def test_resolve_commit_sha_empty_or_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(RuntimeError):
        resolve_commit_sha("")

    monkeypatch.setattr(
        "subprocess.run", lambda *_args, **_kwargs: _completed_process(128, stderr="fatal: bad revision")
    )
    with pytest.raises(RuntimeError, match="Cannot resolve commit SHA"):
        resolve_commit_sha("bad-ref")


def test_resolve_git_ref_sha(monkeypatch: pytest.MonkeyPatch) -> None:
    sha = "1234567890abcdef1234567890abcdef12345678"

    def fake_subprocess_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        if isinstance(cmd, list) and f"{sha}^{{commit}}" in cmd:
            return _completed_process(0, f"{sha}\n")
        return _completed_process(1, stderr="not found")

    monkeypatch.setattr("subprocess.run", fake_subprocess_run)
    assert resolve_git_ref(sha) == sha


def test_resolve_git_ref_local_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_subprocess_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        if isinstance(cmd, list) and "refs/heads/feature-branch" in cmd:
            return _completed_process(0, "commit-hash\n")
        return _completed_process(1)

    monkeypatch.setattr("subprocess.run", fake_subprocess_run)
    assert resolve_git_ref("feature-branch") == "feature-branch"


def test_resolve_git_ref_remote_tracking(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_subprocess_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        if isinstance(cmd, list) and "origin/remote-branch" in cmd:
            return _completed_process(0, "commit-hash\n")
        return _completed_process(1)

    monkeypatch.setattr("subprocess.run", fake_subprocess_run)
    assert resolve_git_ref("remote-branch") == "origin/remote-branch"


def test_resolve_git_ref_remote_fetch_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[object] = []

    def fake_subprocess_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        calls.append(cmd)
        if len(calls) <= 3:
            return _completed_process(1)
        if isinstance(cmd, list) and "fetch" in cmd:
            return _completed_process(0)
        if isinstance(cmd, list) and "refs/heads/fetched-branch" in cmd:
            return _completed_process(0, "commit-hash\n")
        return _completed_process(1)

    monkeypatch.setattr("subprocess.run", fake_subprocess_run)
    assert resolve_git_ref("fetched-branch") == "fetched-branch"


def test_resolve_git_ref_pr_head_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_subprocess_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        if isinstance(cmd, list) and any("pull/99/head:pr-99" in str(arg) for arg in cmd):
            return _completed_process(0)
        return _completed_process(1)

    monkeypatch.setattr("subprocess.run", fake_subprocess_run)
    assert resolve_git_ref("pull/99/head") == "pr-99"


def test_fetch_remote_ref_if_needed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("subprocess.run", lambda *_args, **_kwargs: _completed_process(0))
    assert fetch_remote_ref_if_needed("my-branch") is True
    monkeypatch.setattr("subprocess.run", lambda *_args, **_kwargs: _completed_process(1))
    assert fetch_remote_ref_if_needed("my-branch") is False


def test_resolve_git_ref_failure_loud(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("subprocess.run", lambda *_args, **_kwargs: _completed_process(1, stderr="not found"))
    with pytest.raises(RuntimeError, match="could not be resolved locally or remotely"):
        resolve_git_ref("completely-unknown-ref")


def test_run_calibrate_appends_to_existing_local_branch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    called_cmds: list[object] = []

    def fake_subprocess_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        called_cmds.append(cmd)
        if isinstance(cmd, list) and "refs/heads/I-1/P-2/E-3/calibrated" in cmd:
            return _completed_process(0, "hash\n")
        if isinstance(cmd, list) and "refs/remotes/origin/I-1/P-2/E-3/calibrated" in cmd:
            return _completed_process(1)
        if isinstance(cmd, list) and "diff" in cmd:
            return _completed_process(0, "1 file changed, 5 insertions(+)\n")
        return _completed_process(0)

    monkeypatch.setattr("sandbox_executor.calibration.run.format_calibration_report", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("subprocess.run", fake_subprocess_run)

    report = run_calibrate("I-1/P-2/E-3/_", target_worktree=str(tmp_path), skip_commit=False)
    assert report.calibrated_branch == "I-1/P-2/E-3/calibrated"

    for cmd in called_cmds:
        if isinstance(cmd, list):
            assert "-B" not in cmd

    assert ["git", "checkout", "I-1/P-2/E-3/calibrated"] in called_cmds


def test_run_calibrate_checks_out_remote_branch_when_local_absent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    called_cmds: list[object] = []

    def fake_subprocess_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        called_cmds.append(cmd)
        if isinstance(cmd, list) and "refs/heads/I-1/P-2/E-3/calibrated" in cmd:
            return _completed_process(1)
        if isinstance(cmd, list) and "refs/remotes/origin/I-1/P-2/E-3/calibrated" in cmd:
            return _completed_process(0, "hash\n")
        if isinstance(cmd, list) and "diff" in cmd:
            return _completed_process(0)
        return _completed_process(0)

    monkeypatch.setattr("sandbox_executor.calibration.run.format_calibration_report", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("subprocess.run", fake_subprocess_run)

    run_calibrate("I-1/P-2/E-3/_", target_worktree=str(tmp_path), skip_commit=False)

    expected_co = ["git", "checkout", "-b", "I-1/P-2/E-3/calibrated", "refs/remotes/origin/I-1/P-2/E-3/calibrated"]
    assert expected_co in called_cmds


def test_run_calibrate_creates_new_branch_when_neither_exists(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    called_cmds: list[object] = []

    def fake_subprocess_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        called_cmds.append(cmd)
        if isinstance(cmd, list) and "refs/heads/I-1/P-2/E-3/calibrated" in cmd:
            return _completed_process(1)
        if isinstance(cmd, list) and "refs/remotes/origin/I-1/P-2/E-3/calibrated" in cmd:
            return _completed_process(1)
        if isinstance(cmd, list) and "diff" in cmd:
            return _completed_process(0)
        return _completed_process(0)

    monkeypatch.setattr("sandbox_executor.calibration.run.format_calibration_report", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("subprocess.run", fake_subprocess_run)

    run_calibrate("I-1/P-2/E-3/_", target_worktree=str(tmp_path), skip_commit=False)

    expected_prefix = ["git", "checkout", "-b", "I-1/P-2/E-3/calibrated"]
    matching_cmds = [cmd for cmd in called_cmds if isinstance(cmd, list) and cmd[:4] == expected_prefix]
    assert matching_cmds, "Expected checkout -b command was not executed"


def test_run_calibrate_remote_only_execution_branch_strips_origin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fake_subprocess_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        if isinstance(cmd, list) and "rev-parse" in cmd and any("commit" in str(a) for a in cmd):
            return _completed_process(0, "deadbeef1234567890deadbeef1234567890dead\n")
        if isinstance(cmd, list) and "diff" in cmd:
            return _completed_process(0)
        return _completed_process(0)

    monkeypatch.setattr("sandbox_executor.calibration.run.format_calibration_report", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("subprocess.run", fake_subprocess_run)

    report = run_calibrate("origin/I-1/P-2/E-3/_", target_worktree=str(tmp_path), skip_commit=False)
    assert report.calibrated_branch == "I-1/P-2/E-3/calibrated"


def test_no_commit_console_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sandbox_executor.calibration.run.format_calibration_report", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("subprocess.run", lambda *_args, **_kwargs: _completed_process(0))

    report = run_calibrate("I-1/P-2/E-3/_", target_worktree=str(tmp_path), json_output=False, skip_commit=True)
    assert report.committed is False
    assert report.calibrated_branch is None

    printed = capsys.readouterr().out
    assert "(uncommitted)" in printed
    assert "Calibrated branch:" not in printed


def test_no_commit_json_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sandbox_executor.calibration.run.format_calibration_report", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("subprocess.run", lambda *_args, **_kwargs: _completed_process(0))

    run_calibrate("I-1/P-2/E-3/_", target_worktree=str(tmp_path), json_output=True, skip_commit=True)
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["committed"] is False
    assert parsed["calibrated_branch"] is None
    assert "evaluated_commit_sha" in parsed


def test_committed_json_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sandbox_executor.calibration.run.format_calibration_report", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("subprocess.run", lambda *_args, **_kwargs: _completed_process(0))

    run_calibrate("I-1/P-2/E-3/_", target_worktree=str(tmp_path), json_output=True, skip_commit=False)
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["committed"] is True
    assert parsed["calibrated_branch"] is not None
    assert "evaluated_commit_sha" in parsed


def _fake_run_calibrate(calls: list[dict[str, object]]) -> object:
    def _record(**kwargs: object) -> SimpleNamespace:
        calls.append(kwargs)
        return SimpleNamespace(calibrated_branch="I-123/P-456/E-789/calibrated", to_dict=lambda: {})

    return _record


@pytest.mark.usefixtures("feature_worktree_cwd")
def test_cli_calibrate_invocation(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr("sandbox_executor.cli.run_calibrate", _fake_run_calibrate(calls))
    monkeypatch.setattr(sys, "argv", ["holon", "calibrate", "I-123/P-456/E-789/_"])

    with pytest.raises(SystemExit) as exc_info:
        cli_main()
    assert exc_info.value.code == 0
    assert calls == [
        {
            "execution_branch": "I-123/P-456/E-789/_",
            "target_worktree": ".",
            "json_output": False,
            "skip_commit": False,
        }
    ]


@pytest.mark.usefixtures("feature_worktree_cwd")
def test_cli_calibrate_invocation_json(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr("sandbox_executor.cli.run_calibrate", _fake_run_calibrate(calls))
    monkeypatch.setattr(sys, "argv", ["holon", "calibrate", "I-123/P-456/E-789/_", "--json"])

    with pytest.raises(SystemExit) as exc_info:
        cli_main()
    assert exc_info.value.code == 0
    assert calls == [
        {
            "execution_branch": "I-123/P-456/E-789/_",
            "target_worktree": ".",
            "json_output": False,
            "skip_commit": False,
        }
    ]


@pytest.mark.usefixtures("feature_worktree_cwd")
def test_cli_calibrate_invocation_with_options(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr("sandbox_executor.cli.run_calibrate", _fake_run_calibrate(calls))
    monkeypatch.setattr(
        sys, "argv", ["holon", "calibrate", "I-123/P-456/E-789/_", "--target-worktree", "/tmp/repo", "--no-commit"]
    )

    with pytest.raises(SystemExit) as exc_info:
        cli_main()
    assert exc_info.value.code == 0
    assert calls == [
        {
            "execution_branch": "I-123/P-456/E-789/_",
            "target_worktree": "/tmp/repo",
            "json_output": False,
            "skip_commit": True,
        }
    ]
