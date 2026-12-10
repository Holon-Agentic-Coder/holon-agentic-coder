from __future__ import annotations

import builtins
import io
import json
import os
import subprocess

import pytest
from sandbox_executor.calibration import (
    METADATA_PATH_PREFIXES,
    ActualMetrics,
    EntropyFactors,
    PredictedMetrics,
    compute_calibration_deltas,
    format_markdown_report,
    is_metadata_path,
    load_metrics_physics,
    parse_actual_metrics,
    parse_predicted_metrics,
    read_git_file,
)
from sandbox_executor.calibration.actual import ACTUAL_METRIC_EXTRACTORS
from sandbox_executor.calibration.actual_evidence import (
    _latest_measurement,
    _row_duration_seconds,
    _row_tool_call_failures,
    parse_shortstat,
)
from sandbox_executor.calibration.deltas import _absolute_errors, _accuracy_ratings, _rate
from sandbox_executor.calibration_diff import parse_patch_numstat
from sandbox_executor.git import EMPTY_DIFF_EXCLUDES


def _completed(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def _fake_open(content: str):
    def _open(*_args, **_kwargs):
        return io.StringIO(content)

    return _open


def _raise_on_open(exc: Exception):
    def _open(*_args, **_kwargs):
        raise exc

    return _open


def _numstat_or_shortstat(stdout: str):
    def fake(cmd, **_kwargs):
        if isinstance(cmd, list) and "diff" in cmd:
            return _completed(returncode=0, stdout=stdout)
        return _completed(returncode=1, stdout="", stderr="")

    return fake


def test_load_metrics_physics_default(monkeypatch):
    monkeypatch.setattr(os.path, "exists", lambda _p: False)
    l_val, m_val = load_metrics_physics()
    assert l_val == 0.3
    assert m_val == 0.5


def test_load_metrics_physics_custom(monkeypatch):
    custom_json = json.dumps({"lambda": 0.25, "mu": 0.6})
    monkeypatch.setattr(os.path, "exists", lambda _p: True)
    monkeypatch.setattr(builtins, "open", _fake_open(custom_json))
    l_val, m_val = load_metrics_physics()
    assert l_val == 0.25
    assert m_val == 0.6


@pytest.mark.parametrize(
    "payload",
    [
        "{not valid json",
        json.dumps({"lambda": "not-a-float", "mu": 0.6}),
        json.dumps({"lambda": None, "mu": 0.6}),
        json.dumps([0.2, 0.4]),
    ],
)
def test_load_metrics_physics_typed_errors_return_defaults(monkeypatch, payload):
    monkeypatch.setattr(os.path, "exists", lambda _p: True)
    monkeypatch.setattr(builtins, "open", _fake_open(payload))
    assert load_metrics_physics() == (0.3, 0.5)


def test_load_metrics_physics_oserror_returns_defaults(monkeypatch):
    monkeypatch.setattr(os.path, "exists", lambda _p: True)
    monkeypatch.setattr(builtins, "open", _raise_on_open(OSError("disk error")))
    assert load_metrics_physics() == (0.3, 0.5)


def test_load_metrics_physics_unexpected_error_propagates(monkeypatch):
    monkeypatch.setattr(os.path, "exists", lambda _p: True)
    monkeypatch.setattr(builtins, "open", _raise_on_open(RuntimeError("unexpected open bug")))
    with pytest.raises(RuntimeError):
        load_metrics_physics()


def test_parse_predicted_metrics_from_ledger(monkeypatch):
    record = {
        "plan_id": "P-test-123",
        "p_success": 0.92,
        "entropy": 1.8,
        "impact": 65.0,
        "cost": 4.0,
        "learning_value": 3.0,
        "ev": 58.26,
    }
    jsonl_content = json.dumps({**record, "intent_branch": "I-1-x/_"}) + "\n"

    monkeypatch.setattr(os.path, "exists", lambda p: "plans.jsonl" in str(p))
    monkeypatch.setattr(builtins, "open", _fake_open(jsonl_content))
    pred, meta = parse_predicted_metrics("I-1-x/P-test-123/_")
    assert pred.p_success == 0.92
    assert pred.entropy == 1.8
    assert pred.impact == 65.0
    assert pred.cost == 4.0
    assert pred.learning_value == 3.0
    assert pred.ev == 58.26
    assert meta["plan_id"] == "P-test-123"


def test_parse_predicted_metrics_from_markdown(monkeypatch):
    md_content = """# Plan

## Overall Plan Metrics

| metric | value |
| p_success_pred | 0.85 |
| entropy_pred | 2.1 |
| impact_pred | 45.0 |
| cost_pred | 3.5 |
| learning_value_pred | 2.0 |
| ev_pred | 34.12 |
"""
    monkeypatch.setattr(os.path, "exists", lambda p: "P-test-456.md" in str(p))
    monkeypatch.setattr(builtins, "open", _fake_open(md_content))
    pred, _meta = parse_predicted_metrics("I-1-x/P-test-456/_")
    assert pred.p_success == 0.85
    assert pred.entropy == 2.1
    assert pred.impact == 45.0


def test_parse_predicted_metrics_multistep(monkeypatch):
    md_content = """# Plan

## Overall Plan Metrics

| metric | value |
| p_success_pred | 0.90 |
| entropy_pred | 1.5 |
| impact_pred | 50.0 |
| cost_pred | 2.0 |
| learning_value_pred | 2.0 |
| ev_pred | 43.55 |

## Step 1: Implementation

| metric | value |
| p_success_pred | 0.95 |
| entropy_pred | 0.8 |
| impact_pred | 20.0 |
| cost_pred | 1.0 |
| learning_value_pred | 1.0 |
| ev_pred | 18.26 |
"""
    monkeypatch.setattr(os.path, "exists", lambda _p: True)
    monkeypatch.setattr(builtins, "open", _fake_open(md_content))
    pred, _meta = parse_predicted_metrics("I-1-x/P-test-multi/_")
    assert pred.p_success == 0.90
    assert pred.entropy == 1.5
    assert pred.impact == 50.0


def test_parse_actual_metrics_from_ledger_and_git(monkeypatch):
    predicted = PredictedMetrics(p_success=0.98, entropy=1.2, impact=35.0, cost=4.0, learning_value=2.5, ev=31.19)
    exec_record = {
        "execution_id": "E-test-123",
        "plan_branch": "I-test/P-test/_",
        "status": "success",
        "duration": 30.5,
        "tokens": 800,
    }
    jsonl_content = json.dumps(exec_record) + "\n"

    monkeypatch.setattr(os.path, "exists", lambda p: "executions.jsonl" in str(p))
    monkeypatch.setattr(builtins, "open", _fake_open(jsonl_content))
    monkeypatch.setattr(
        subprocess,
        "run",
        _numstat_or_shortstat("2 files changed, 40 insertions(+), 5 deletions(-)\n"),
    )
    actual, _meta = parse_actual_metrics("E-test-123", "I-test/P-test/_", predicted)
    assert actual.p_success == 1.0
    assert actual.exit_code == 0
    assert actual.files_changed == 2
    assert actual.insertions == 40
    assert actual.deletions == 5
    assert actual.impact == 35.0
    assert actual.test_pass_rate is None
    assert actual.to_dict()["test_pass_rate"] is None


@pytest.mark.parametrize(
    ("recorded", "expected"),
    [(0.5, 0.5), (1, 1.0), (0.0, 0.0), ("1.0", None), (True, None), (1.5, None)],
)
def test_parse_actual_metrics_reports_only_recorded_test_pass_rate(monkeypatch, recorded, expected):
    predicted = PredictedMetrics(p_success=0.98, entropy=1.2, impact=35.0, cost=4.0, learning_value=2.5, ev=31.19)
    exec_record = {
        "execution_id": "E-test-rate",
        "plan_branch": "I-test/P-test/_",
        "status": "success",
        "test_pass_rate": recorded,
    }
    monkeypatch.setattr(os.path, "exists", lambda p: "executions.jsonl" in str(p))
    monkeypatch.setattr(builtins, "open", _fake_open(json.dumps(exec_record) + "\n"))
    monkeypatch.setattr(subprocess, "run", _numstat_or_shortstat("1 file changed, 1 insertion(+)\n"))
    actual, _meta = parse_actual_metrics("E-test-rate", "I-test/P-test/_", predicted)
    assert actual.test_pass_rate == expected


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        (
            {
                "test_pass_rate": 0.8,
                "tests_passed": 8,
                "tests_failed": 2,
                "tests_errored": 0,
                "test_exit_code": 1,
            },
            0.8,
        ),
        (
            {"test_pass_rate": None, "test_exit_code": 127, "test_run_error": "uv was not found on PATH"},
            None,
        ),
    ],
)
def test_parse_actual_metrics_reads_the_measured_rate_from_the_stage_3_summary_row(monkeypatch, fields, expected):
    predicted = PredictedMetrics(p_success=0.98, entropy=1.2, impact=35.0, cost=4.0, learning_value=2.5, ev=31.19)
    exec_record = {
        "execution_id": "E-test-measured",
        "plan_branch": "I-test/P-test/_",
        "status": "success",
        "test_source": "stage_3",
        **fields,
    }
    monkeypatch.setattr(os.path, "exists", lambda p: "executions.jsonl" in str(p))
    monkeypatch.setattr(builtins, "open", _fake_open(json.dumps(exec_record) + "\n"))
    monkeypatch.setattr(subprocess, "run", _numstat_or_shortstat("1 file changed, 1 insertion(+)\n"))
    actual, _meta = parse_actual_metrics("E-test-measured", "I-test/P-test/_", predicted)
    assert actual.test_pass_rate == expected
    assert actual.to_dict()["test_pass_rate"] == expected


def test_parse_actual_metrics_selects_highest_ledger_revision_when_superseded(monkeypatch):
    predicted = PredictedMetrics(p_success=0.98, entropy=1.2, impact=35.0, cost=4.0, learning_value=2.5, ev=31.19)
    rec_rev1 = {
        "execution_id": "E-test-superseded",
        "plan_branch": "I-test/P-test/_",
        "status": "success",
        "ledger_revision": 1,
    }
    rec_rev2 = {
        "execution_id": "E-test-superseded",
        "plan_branch": "I-test/P-test/_",
        "status": "failure",
        "exit_code": 1,
        "agent_output_truncated": False,
        "agent_output_bytes": 128,
        "ledger_revision": 2,
    }
    jsonl_content = json.dumps(rec_rev1) + "\n" + json.dumps(rec_rev2) + "\n"

    monkeypatch.setattr(os.path, "exists", lambda p: "executions.jsonl" in str(p))
    monkeypatch.setattr(builtins, "open", _fake_open(jsonl_content))
    monkeypatch.setattr(subprocess, "run", _numstat_or_shortstat("1 file changed, 1 deletion(-)\n"))
    actual, meta = parse_actual_metrics("E-test-superseded", "I-test/P-test/_", predicted)
    assert meta["ledger_revision"] == 2
    assert meta["status"] == "failure"
    assert actual.p_success == 0.0
    assert actual.exit_code == 1


def test_compute_calibration_deltas_exact_match():
    pred = PredictedMetrics(p_success=0.98, entropy=1.20, impact=35.0, cost=4.0, learning_value=2.5, ev=31.19)
    act = ActualMetrics(p_success=1.00, entropy=0.40, impact=35.0, cost=3.5, learning_value=2.5, ev=32.63)

    deltas, ratings, biases = compute_calibration_deltas(pred, act)
    assert deltas.p_success_error == pytest.approx(0.02, abs=1e-2)
    assert deltas.entropy_error == pytest.approx(0.80, abs=1e-2)
    assert deltas.impact_error == pytest.approx(0.0, abs=1e-2)
    assert deltas.cost_error == pytest.approx(0.50, abs=1e-2)
    assert deltas.delta_ev == pytest.approx(1.44, abs=1e-2)

    assert ratings["impact"] == "Exact"
    assert ratings["learning_value"] == "Exact"
    assert "High" in ratings["p_success"]
    assert biases["p_success"] == "Slight Underconfidence"
    assert biases["entropy"] == "Overestimated Risk"
    assert biases["ev"] == "Conservative Underestimate"


def test_compute_calibration_deltas_overconfident():
    pred = PredictedMetrics(p_success=0.95, entropy=0.50, impact=50.0, cost=2.0, learning_value=2.0, ev=47.35)
    act = ActualMetrics(p_success=0.00, entropy=2.00, impact=50.0, cost=4.0, learning_value=2.0, ev=-3.60)
    _deltas, ratings, biases = compute_calibration_deltas(pred, act)
    assert biases["p_success"] == "Overconfident"
    assert biases["entropy"] == "Underestimated Risk"
    assert biases["ev"] == "Optimistic Overestimate"
    assert biases["cost"] == "Underestimated Cost"
    assert ratings["p_success"] == "Moderate"


def test_diff_failure_raises_runtime_error(monkeypatch):
    monkeypatch.setattr(os.path, "exists", lambda _p: False)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kwargs: _completed(returncode=128, stderr="fatal: bad revision 'bad-base..bad-target'"),
    )
    with pytest.raises(RuntimeError) as exc_info:
        parse_actual_metrics(
            "E-test",
            "bad-base",
            PredictedMetrics(),
            execution_branch="bad-target",
        )
    assert "Git diff failed between" in str(exc_info.value)
    assert "128" in str(exc_info.value)


def test_read_git_file_success_and_failure(monkeypatch):
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kwargs: _completed(returncode=0, stdout="sample content"),
    )
    assert read_git_file("commit-sha", "path/to/file") == "sample content"

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kwargs: _completed(returncode=1, stderr="missing"),
    )
    assert read_git_file("commit-sha", "missing/file") is None


def test_parse_actual_metrics_reads_git_show_provenance(monkeypatch):
    exec_record = {
        "execution_id": "E-prov-1",
        "plan_branch": "I-test/P-test/_",
        "status": "success",
        "duration": 42.0,
        "tokens": 1500,
    }
    jsonl_str = json.dumps(exec_record) + "\n"

    monkeypatch.setattr(
        "sandbox_executor.calibration.actual_evidence.read_git_file",
        lambda _ref, rel_path, _repo=".": jsonl_str if "executions.jsonl" in rel_path else None,
    )
    diff_stdout = "3 files changed, 100 insertions(+), 10 deletions(-)\n"
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kwargs: _completed(returncode=0, stdout=diff_stdout),
    )
    actual, _meta = parse_actual_metrics("E-prov-1", "I-test/P-test/_", PredictedMetrics(), "exec-sha")
    assert actual.p_success == 1.0
    assert actual.duration_seconds == 42.0
    assert actual.tokens == 1500
    assert actual.files_changed == 3
    assert actual.insertions == 100
    assert actual.deletions == 10


def test_parse_actual_metrics_excludes_merged_history(monkeypatch):
    predicted = PredictedMetrics(p_success=0.95, entropy=1.0, impact=50.0, cost=3.0, learning_value=2.0, ev=45.0)
    exec_record = {
        "execution_id": "E-merge-1",
        "plan_branch": "I-test/P-test/_",
        "status": "success",
        "duration": 25.0,
        "tokens": 1000,
    }
    jsonl_str = json.dumps(exec_record) + "\n"

    def fake_run(cmd, **_kwargs):
        if isinstance(cmd, list):
            if "diff" in cmd:
                assert cmd[3:] == ["refs/heads/I-test/P-test/_...refs/heads/exec-branch", "--"]
                return _completed(returncode=0, stdout="1 file changed, 10 insertions(+), 2 deletions(-)\n")
            if "rev-parse" in cmd:
                return _completed(returncode=0, stdout="base1234567890abcdef1234567890abcdef1234\n")
            if "merge-base" in cmd:
                return _completed(returncode=0, stdout="mergebase1234567890abcdef1234567890abcde\n")
            if "rev-list" in cmd:
                return _completed(returncode=0, stdout="1\n")
        return _completed(returncode=0, stdout="")

    monkeypatch.setattr(
        "sandbox_executor.calibration.actual_evidence.read_git_file",
        lambda _ref, rel_path, _repo=".": jsonl_str if "executions.jsonl" in rel_path else None,
    )
    monkeypatch.setattr(subprocess, "run", fake_run)
    actual, meta = parse_actual_metrics("E-merge-1", "I-test/P-test/_", predicted, "exec-branch")
    assert actual.files_changed == 1
    assert actual.insertions == 10
    assert actual.deletions == 2
    assert meta["base_sha"] == "base1234567890abcdef1234567890abcdef1234"
    assert meta["merge_base_sha"] == "mergebase1234567890abcdef1234567890abcde"
    assert meta["merged_commit_count"] == 1

    deltas, ratings, biases = compute_calibration_deltas(predicted, actual)
    report_dict = {
        "plan_id": "P-test",
        "execution_id": "E-merge-1",
        "intent_branch": "I-test/_",
        "agent_id": "antigravity-agent",
        "model_name": "gemini-3.8-flash-medium",
        "timestamp": "2026-10-12T00:00:00.000Z",
        "predicted": predicted.to_dict(),
        "actual": actual.to_dict(),
        "deltas": deltas.to_dict(),
        "accuracy_ratings": ratings,
        "bias_directions": biases,
        "entropy_factors": EntropyFactors().to_dict(),
        "base_sha": meta["base_sha"],
        "merge_base_sha": meta["merge_base_sha"],
        "merged_commit_count": meta["merged_commit_count"],
    }
    md = format_markdown_report(report_dict)
    assert "- **Base SHA:** `base1234567890abcdef1234567890abcdef1234`" in md
    assert "- **Merge-Base SHA:** `mergebase1234567890abcdef1234567890abcde`" in md
    assert "- **Merged Commits:** `1`" in md


def test_parse_actual_metrics_linear_history(monkeypatch):
    predicted = PredictedMetrics(p_success=0.95, entropy=1.0, impact=50.0, cost=3.0, learning_value=2.0, ev=45.0)
    exec_record = {
        "execution_id": "E-linear-1",
        "plan_branch": "I-test/P-test/_",
        "status": "success",
        "duration": 20.0,
        "tokens": 500,
    }
    jsonl_str = json.dumps(exec_record) + "\n"

    def fake_run(cmd, **_kwargs):
        if isinstance(cmd, list):
            if "diff" in cmd:
                return _completed(returncode=0, stdout="2 files changed, 25 insertions(+), 4 deletions(-)\n")
            if "rev-parse" in cmd:
                return _completed(returncode=0, stdout="linearbase1234567890abcdef1234567890abcd\n")
            if "merge-base" in cmd:
                return _completed(returncode=0, stdout="linearbase1234567890abcdef1234567890abcd\n")
            if "rev-list" in cmd:
                return _completed(returncode=0, stdout="0\n")
        return _completed(returncode=0, stdout="")

    monkeypatch.setattr(
        "sandbox_executor.calibration.actual_evidence.read_git_file",
        lambda _ref, rel_path, _repo=".": jsonl_str if "executions.jsonl" in rel_path else None,
    )
    monkeypatch.setattr(subprocess, "run", fake_run)
    actual, meta = parse_actual_metrics("E-linear-1", "I-test/P-test/_", predicted, "exec-linear")
    assert actual.files_changed == 2
    assert actual.insertions == 25
    assert actual.deletions == 4
    assert meta["base_sha"] == "linearbase1234567890abcdef1234567890abcd"
    assert meta["merge_base_sha"] == "linearbase1234567890abcdef1234567890abcd"
    assert meta["merged_commit_count"] == 0


def test_merge_base_failure_raises_runtime_error(monkeypatch):
    predicted = PredictedMetrics()

    def fake_run(cmd, **_kwargs):
        if isinstance(cmd, list):
            if "diff" in cmd:
                return _completed(returncode=0, stdout="")
            if "rev-parse" in cmd:
                return _completed(returncode=0, stdout="sha1\n")
            if "merge-base" in cmd:
                return _completed(returncode=1, stderr="fatal: Not a valid object name")
        return _completed(returncode=0, stdout="")

    monkeypatch.setattr(os.path, "exists", lambda _p: False)
    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(RuntimeError) as exc_info:
        parse_actual_metrics("E-test", "base-ref", predicted, execution_branch="target-ref")
    assert "Git merge-base failed between" in str(exc_info.value)


def test_parse_actual_metrics_with_interleaved_action_records(monkeypatch):
    action_1 = {
        "entry_type": "action",
        "action_id": "ACT-101",
        "execution_id": "E-interleave",
        "action": "Modify code",
        "category": "code",
        "target": "ledger.py",
        "outcome": "success",
    }
    summary = {
        "entry_type": "summary",
        "execution_id": "E-interleave",
        "plan_branch": "I-test/P-test/_",
        "status": "success",
        "duration": 25.0,
        "tokens": 1200,
    }
    action_2 = {
        "entry_type": "action",
        "action_id": "ACT-102",
        "execution_id": "E-interleave",
        "action": "Run tests",
        "category": "test",
        "target": "pytest",
        "outcome": "failure",
    }
    jsonl_str = json.dumps(action_1) + "\n" + json.dumps(summary) + "\n" + json.dumps(action_2) + "\n"

    monkeypatch.setattr(
        "sandbox_executor.calibration.actual_evidence.read_git_file",
        lambda _ref, rel_path, _repo=".": jsonl_str if "executions.jsonl" in rel_path else None,
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kwargs: _completed(returncode=0, stdout="1 file changed, 10 insertions(+), 0 deletions(-)\n"),
    )
    actual, meta = parse_actual_metrics("E-interleave", "I-test/P-test/_", PredictedMetrics(), "exec-sha")
    assert actual.p_success == 1.0
    assert actual.duration_seconds == 25.0
    assert actual.tokens == 1200
    assert meta.get("entry_type") == "summary"
    assert meta.get("execution_id") == "E-interleave"


def test_is_metadata_path():
    assert is_metadata_path("holon-knowledge/ledger/executions.jsonl")
    assert is_metadata_path("./holon-knowledge/.index/action_index.db")
    assert is_metadata_path("plans/P-1792372417-plan.md")
    assert is_metadata_path("plans/P-1792372417-plan_calibration.md")
    assert is_metadata_path(".holon/checkpoints/flow.json")
    assert is_metadata_path("executions/E-1792372417-claude-agent-claude-opus-5-5.md")
    assert not is_metadata_path("src/executions/runner.py")
    assert not is_metadata_path(".tasks/0001-task.md")
    assert not is_metadata_path("tmp/scratch.py")
    assert not is_metadata_path("src/module.py")
    assert not is_metadata_path("apps/sandbox-executor/src/sandbox_executor/flow.py")
    assert not is_metadata_path("Makefile")
    assert not is_metadata_path("README.md")


def test_metadata_paths_extend_the_empty_diff_bookkeeping_list():
    assert "executions/" in EMPTY_DIFF_EXCLUDES
    assert METADATA_PATH_PREFIXES[: len(EMPTY_DIFF_EXCLUDES)] == EMPTY_DIFF_EXCLUDES
    for prefix in EMPTY_DIFF_EXCLUDES:
        assert is_metadata_path(f"{prefix}example")


def test_parse_actual_metrics_excludes_metadata_files(monkeypatch):
    predicted = PredictedMetrics(p_success=0.90, entropy=2.0, impact=50.0, cost=5.0, learning_value=3.0, ev=35.0)
    exec_record = {
        "execution_id": "E-meta-test",
        "plan_branch": "I-test/P-test/_",
        "status": "success",
        "duration": 10.0,
    }
    jsonl_content = json.dumps(exec_record) + "\n"

    numstat_output = (
        "3\t0\tholon-knowledge/ledger/executions.jsonl\n"
        "60\t0\tplans/P-1234567890-test_calibration.md\n"
        "42\t0\texecutions/E-meta-test.md\n"
        "20\t2\tapps/sandbox-executor/src/sandbox_executor/calibration.py\n"
    )

    monkeypatch.setattr(os.path, "exists", lambda p: "executions.jsonl" in str(p))
    monkeypatch.setattr(builtins, "open", _fake_open(jsonl_content))
    monkeypatch.setattr(subprocess, "run", _numstat_or_shortstat(numstat_output))
    actual, meta = parse_actual_metrics("E-meta-test", "I-test/P-test/_", predicted)
    assert actual.files_changed == 1
    assert actual.insertions == 20
    assert actual.deletions == 2
    assert meta["ssa_obs"] == 0.31


_PLAN_MARKDOWN = """# Plan

## Overall Plan Metrics

| metric | value |
| p_success_pred | 0.85 |
| entropy_pred | 2.1 |
| impact_pred | 45.0 |
| cost_pred | 3.5 |
| learning_value_pred | 2.0 |
| ev_pred | 34.12 |
"""


def test_actual_metric_extractors_run_in_the_reviewed_order():
    assert [name for name, _extract in ACTUAL_METRIC_EXTRACTORS] == [
        "run_outcome",
        "duration",
        "tokens",
        "tool_call_failures",
        "tool_call_count",
        "test_pass_rate",
        "patch_size",
        "value",
        "cost",
        "entropy",
        "dual_ev",
    ]


_TELEMETRY_ROW = {"execution_id": "E-tel-1", "plan_branch": "I-tel/P-tel/_", "status": "success", "exit_code": 0}


def _actual_from_ledger_rows(monkeypatch, rows: list[dict]) -> ActualMetrics:
    jsonl = "".join(json.dumps(row) + "\n" for row in rows)
    monkeypatch.setattr(
        "sandbox_executor.calibration.actual_evidence.read_git_file",
        lambda _ref, rel, _repo=".": jsonl if "executions.jsonl" in rel else None,
    )
    monkeypatch.setattr(subprocess, "run", _numstat_or_shortstat("1 file changed, 2 insertions(+)\n"))
    actual, _meta = parse_actual_metrics("E-tel-1", "I-tel/P-tel/_", PredictedMetrics(), "exec-sha")
    return actual


def test_duration_comes_from_the_stage_3_elapsed_seconds(monkeypatch):
    actual = _actual_from_ledger_rows(monkeypatch, [{**_TELEMETRY_ROW, "elapsed_seconds": 1029.1}])
    assert actual.duration_seconds == 1029.1


def test_duration_comes_from_the_latest_stage_3_row_that_records_it(monkeypatch):
    rows = [
        {**_TELEMETRY_ROW, "exit_code": 1, "elapsed_seconds": 75.0, "created_at": "2026-01-01T00:00:00Z"},
        {**_TELEMETRY_ROW, "created_at": "2026-01-01T22:00:00Z", "ledger_revision": 2},
    ]
    assert _actual_from_ledger_rows(monkeypatch, rows).duration_seconds == 75.0


def test_created_at_gaps_between_rows_are_not_a_duration(monkeypatch):
    rows = [
        {**_TELEMETRY_ROW, "status": "failure", "exit_code": 1, "created_at": "2026-01-01T00:00:00Z"},
        {**_TELEMETRY_ROW, "created_at": "2026-01-01T00:01:30Z", "ledger_revision": 2},
    ]
    assert _actual_from_ledger_rows(monkeypatch, rows).duration_seconds is None


def test_telemetry_stays_unmeasured_without_timing_or_usage(monkeypatch):
    actual = _actual_from_ledger_rows(monkeypatch, [{**_TELEMETRY_ROW, "created_at": "2026-01-01T00:00:00Z"}])
    assert (actual.duration_seconds, actual.tokens, actual.tool_call_count, actual.tool_call_failures) == (
        None,
        None,
        None,
        None,
    )


def test_tokens_and_tool_call_failures_come_from_the_latest_measured_row(monkeypatch):
    rows = [
        {
            **_TELEMETRY_ROW,
            "tokens": 100,
            "tool_call_count": 7,
            "tool_call_failure_count": 1,
            "created_at": "2026-01-01T00:00:00Z",
        },
        {**_TELEMETRY_ROW, "input_tokens": 20, "output_tokens": 5, "created_at": "2026-01-01T00:00:10Z"},
        {
            **_TELEMETRY_ROW,
            "usage": {"input_tokens": 3, "output_tokens": 4, "cache_read_input_tokens": 2},
            "elapsed_seconds": 60.0,
            "created_at": "2026-01-01T00:00:20Z",
        },
    ]
    actual = _actual_from_ledger_rows(monkeypatch, rows)
    assert (actual.tokens, actual.tool_call_count, actual.tool_call_failures, actual.duration_seconds) == (
        9,
        7,
        1,
        60.0,
    )


def test_revision_rows_restating_usage_do_not_double_count(monkeypatch):
    base = {
        **_TELEMETRY_ROW,
        "tokens": 500,
        "tool_call_count": 14,
        "tool_call_failure_count": 2,
        "created_at": "2026-01-01T00:00:00Z",
    }
    rows = [base, {**base, "status": "sync_conflict", "ledger_revision": 2}]
    actual = _actual_from_ledger_rows(monkeypatch, rows)
    assert (actual.tokens, actual.tool_call_count, actual.tool_call_failures) == (500, 14, 2)


def test_tool_telemetry_key_precedence_legacy_fallback_and_zero_semantics(monkeypatch):
    assert _latest_measurement([{"tool_call_failures": 3}], _row_tool_call_failures) == 3
    assert _latest_measurement([{"tool_call_failure_count": 0, "tool_call_failures": 3}], _row_tool_call_failures) == 0
    assert _latest_measurement([{"tool_call_failure_count": 1, "tool_call_failures": 3}], _row_tool_call_failures) == 1
    actual = _actual_from_ledger_rows(monkeypatch, [{**_TELEMETRY_ROW, "tool_call_count": 0}])
    assert (actual.tool_call_count, actual.tool_call_failures) == (0, None)


@pytest.mark.parametrize("invalid", [True, -5, float("nan"), "12", None])
def test_invalid_telemetry_values_are_ignored(monkeypatch, invalid):
    row = {
        "tokens": invalid,
        "usage": {"input_tokens": invalid},
        "tool_call_count": invalid,
        "tool_call_failure_count": invalid,
        "tool_call_failures": invalid,
    }
    actual = _actual_from_ledger_rows(monkeypatch, [{**_TELEMETRY_ROW, **row}])
    assert actual.tokens is None
    assert actual.tool_call_count is None
    assert actual.tool_call_failures is None
    assert _latest_measurement([{"elapsed_seconds": invalid, "duration": invalid}], _row_duration_seconds) is None


def test_recorded_duration_prefers_elapsed_seconds_on_the_latest_row():
    rows = [
        {"duration": 12.0, "created_at": "2026-01-01T00:00:00Z"},
        {"elapsed_seconds": 30.0, "duration": 99.0, "created_at": "2026-01-01T01:00:00"},
    ]
    assert _latest_measurement(rows, _row_duration_seconds) == 30.0
    assert _latest_measurement([{"created_at": "2026-01-01T00:00:00Z"}], _row_duration_seconds) is None


@pytest.mark.parametrize(
    "diff_stdout",
    [
        "2 files changed, 40 insertions(+), 5 deletions(-)\n",
        "3\t1\tsrc/a.py\n-\t-\tassets/logo.png\n7\t0\texecutions/E-test-123.md\n",
    ],
)
def test_from_execution_equals_the_parse_actual_metrics_wrapper(monkeypatch, diff_stdout):
    predicted = PredictedMetrics(p_success=0.98, entropy=1.2, impact=35.0, cost=4.0, learning_value=2.5, ev=31.19)
    row = {"execution_id": "E-test-123", "plan_branch": "I-test/P-test/_", "duration": 30.5, "tokens": 800, "cost": 2.0}
    monkeypatch.setattr(os.path, "exists", lambda p: "executions.jsonl" in str(p))
    monkeypatch.setattr(builtins, "open", _fake_open(json.dumps(row) + "\n"))
    monkeypatch.setattr(subprocess, "run", _numstat_or_shortstat(diff_stdout))
    results = [
        measure("E-test-123", "I-test/P-test/_", predicted)
        for measure in (ActualMetrics.from_execution, parse_actual_metrics)
    ]

    (actual, meta), (wrapped_actual, wrapped_meta) = results
    assert actual == wrapped_actual
    assert meta == wrapped_meta
    assert (actual.duration_seconds, actual.tokens, actual.cost) == (30.5, 800, 2.0)


@pytest.mark.parametrize("plan_file_exists", [True, False])
def test_from_plan_equals_the_parse_predicted_metrics_wrapper(monkeypatch, plan_file_exists):
    monkeypatch.setattr(os.path, "exists", lambda p: plan_file_exists and "P-test-456.md" in str(p))
    monkeypatch.setattr(builtins, "open", _fake_open(_PLAN_MARKDOWN))
    results = [read("I-1-x/P-test-456/_") for read in (PredictedMetrics.from_plan, parse_predicted_metrics)]

    assert results[0] == results[1]
    assert results[0][0].p_success == (0.85 if plan_file_exists else PredictedMetrics().p_success)


def test_numstat_and_shortstat_parsers_need_no_git():
    numstat = "3\t1\tsrc/a.py\n-\t-\tassets/logo.png\n7\t0\texecutions/E-1.md\nmalformed line\n"
    assert parse_patch_numstat(numstat) == (["src/a.py", "assets/logo.png"], 2, 3, 1)
    assert parse_shortstat("2 files changed, 40 insertions(+)") == (2, 40, 0)
    assert parse_shortstat("nothing") == (0, 0, 0)


@pytest.mark.parametrize(
    ("error", "limit", "label", "rating"),
    [
        (0.0, 0.05, "High (≤ 0.05)", "Exact"),
        (0.05, 0.05, "High (≤ 0.05)", "High (≤ 0.05)"),
        (0.0501, 0.05, "High (≤ 0.05)", "Moderate"),
        (99.0, None, "High", "High"),
    ],
)
def test_rate_is_exact_high_or_moderate(error, limit, label, rating):
    assert _rate(error, limit, label) == rating


def test_delta_helpers_are_pure():
    predicted = PredictedMetrics(p_success=0.9, entropy=2.0, impact=50.0, cost=5.0, learning_value=3.0, ev=35.0)
    actual = ActualMetrics(p_success=1.0, entropy=0.5, impact=50.0, cost=3.0, learning_value=3.0, ev=47.35)

    errors = _absolute_errors(predicted, actual)
    ratings = _accuracy_ratings(errors)

    assert errors == {
        "p_success": 0.1,
        "entropy": 1.5,
        "impact": 0.0,
        "cost": 2.0,
        "learning_value": 0.0,
        "ev_clean": 12.35,
        "ev_with_bugs": 12.35,
    }
    assert ratings["p_success"] == ratings["entropy"] == ratings["cost"] == "Moderate"
    assert ratings["impact"] == ratings["learning_value"] == "Exact"
    assert ratings["ev"] == ratings["ev_clean"] == ratings["ev_with_bugs"] == "Moderate"
