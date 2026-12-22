from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.calibration import generate as calibration_generate_module
from sandbox_executor.calibration import run as calibration_run_module
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.stage5 import Stage5Steps, run_stage5
from sandbox_executor.flow.stages import calibrate as calibrate_stage_module
from sandbox_executor.flow.stages.calibrate import run_calibrate_stage
from sandbox_executor.flow.stages.calibrate_fastpath import _stage5_fastpath_eligibility
from sandbox_executor.knowledge.index import ActionIndexDatabase
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.ref_names import calibration_branch

from tests.calibrate_scenarios import own_copy, run_guarded_template
from tests.shallow_wrapper_helpers import checked_git

EXEC = "I-1-x/P-2-y/E-3-z/_"
CALIBRATED = calibration_branch(EXEC)
LEDGER_REL = "holon-knowledge/ledger/executions.jsonl"
DB_REL = "holon-knowledge/.index/action_index.db"
REPORT_REL = "plans/I-1-x/P-2-y_calibration.md"
VOLATILE_KEYS = ("action_id", "created_at")
FIXED_NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)


class _FixedDatetime(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> datetime:
        return FIXED_NOW if tz is not None else FIXED_NOW.replace(tzinfo=None)


def _seed_rows() -> list[dict[str, Any]]:
    now = datetime.now(UTC).replace(microsecond=0)
    rows: list[dict[str, Any]] = [
        {
            "action_id": EXEC,
            "event_type": "execution",
            "verdict": "unknown",
            "created_at": (now - timedelta(hours=1)).isoformat(),
        },
        {
            "entry_type": "summary",
            "execution_id": "E-3-z",
            "plan_branch": "I-1-x/P-2-y/_",
            "status": "success",
            "exit_code": 0,
            "created_at": (now - timedelta(minutes=55)).isoformat(),
        },
    ]
    rows += [
        {
            "action_id": f"act-fail-{i}",
            "context_fingerprint": "stage5fp_fp",
            "action": "Run the flaky step",
            "target": "src/flaky.py",
            "verdict": "failure",
            "error_context": "RuntimeError: boom",
        }
        for i in range(3)
    ]
    return rows


def _make_repo(root: Path) -> SimpleNamespace:
    origin, host = root / "origin.git", root / "host"
    root.mkdir(parents=True, exist_ok=True)
    checked_git(root, "init", "-q", "--bare", "-b", "main", str(origin))
    checked_git(root, "clone", "-q", str(origin), str(host))
    checked_git(host, "checkout", "-qb", "main")
    (host / ".gitignore").write_text("holon-knowledge/.index/\n")
    checked_git(host, "add", ".gitignore")
    checked_git(host, "commit", "-qm", "base")
    checked_git(host, "push", "-q", "origin", "main")
    checked_git(host, "checkout", "-qb", EXEC)
    plan = host / "plans/I-1-x/P-2-y.md"
    plan.parent.mkdir(parents=True)
    plan.write_text("# Plan P-2-y\n\n| metric | value |\n| --- | --- |\n| p_success_pred | 0.8 |\n")
    ledger = host / LEDGER_REL
    ledger.parent.mkdir(parents=True)
    ledger.write_text("".join(json.dumps(row) + "\n" for row in _seed_rows()))
    checked_git(host, "add", "plans", LEDGER_REL)
    checked_git(host, "commit", "-qm", "execution")
    checked_git(host, "push", "-q", "origin", EXEC)
    checked_git(host, "checkout", "-qb", "operator-work", "main")
    checked_git(host, "checkout", "-q", EXEC, "--", LEDGER_REL)
    ActionIndexDatabase(db_path=str(host / DB_REL)).sync_ledger(str(ledger))
    checked_git(host, "rm", "-q", "--cached", LEDGER_REL)
    ledger.unlink()
    return SimpleNamespace(origin=origin, host=host, exec_sha=checked_git(host, "rev-parse", EXEC))


def _own_repo(template: SimpleNamespace, target: Path) -> SimpleNamespace:
    own = own_copy(template, target)
    own.exec_sha = template.exec_sha
    return own


def _clean_single_iteration_context(repo_dir: str, *, dispatcher: Any = None) -> FlowContext:
    ctx = FlowContext(
        target_worktree=repo_dir,
        execution_branch=EXEC,
        agent="a",
        model="m",
        skip_push=True,
        token_reduce=False,
        review_iterations_done=1,
        dispatcher=dispatcher,
    )
    ctx.stage_results["execute"] = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, start_time="t")
    ctx.stage_results["review"] = StageResult(
        stage=FlowStage.REVIEW,
        status=StageStatus.APPROVED,
        start_time="t",
        payload={"consensus": {"approved": True, "iterations": 1}, "total_iterations": 1},
    )
    return ctx


def _mechanical_context(repo_dir: str, *, intent_data: dict[str, Any], dispatcher: Any = None) -> FlowContext:
    ctx = FlowContext(
        target_worktree=repo_dir,
        execution_branch=EXEC,
        intent_data=intent_data,
        agent="a",
        model="m",
        skip_push=True,
        token_reduce=False,
        dispatcher=dispatcher,
    )
    ctx.stage_results["execute"] = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, start_time="t")
    return ctx


def _run_calibrate_hermetic(ctx: FlowContext, monkeypatch: pytest.MonkeyPatch) -> StageResult:
    monkeypatch.setattr(calibrate_stage_module, "sync_before_calibration", lambda *args, **kwargs: None)
    monkeypatch.setattr(calibrate_stage_module, "check_final_head_ci", lambda *args, **kwargs: {"state": "success"})
    return run_calibrate_stage(ctx)


def _strip_volatile(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: v for k, v in row.items() if k not in VOLATILE_KEYS} for row in rows]


def _calibrated_subjects(repo: SimpleNamespace) -> list[str]:
    return checked_git(
        repo.host, "log", "--reverse", "--format=%s", f"{repo.exec_sha}..refs/heads/{CALIBRATED}"
    ).splitlines()


def _knowledge_files(repo: SimpleNamespace) -> list[str]:
    tree = checked_git(
        repo.host, "ls-tree", "-r", "--name-only", CALIBRATED, "holon-knowledge/kb", "holon-knowledge/wisdom"
    )
    return tree.splitlines()


@pytest.fixture(autouse=True)
def _no_prettier(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(calibration_run_module, "format_calibration_report", lambda *args, **kwargs: None)


@pytest.fixture
def fastpath_repo_template(
    tmp_path_factory: pytest.TempPathFactory,
    gh_write_guard: list[str],
    network_guard_fixture: list[str],
) -> SimpleNamespace:
    def build(root: Path) -> SimpleNamespace:
        built = _make_repo(root)
        return SimpleNamespace(repos=SimpleNamespace(origin=built.origin, host=built.host), exec_sha=built.exec_sha)

    root, built = run_guarded_template(
        tmp_path_factory, "stage5-fastpath-repo", build, (gh_write_guard, network_guard_fixture)
    )
    return SimpleNamespace(root=root, repos=built.repos, exec_sha=built.exec_sha)


def test_eligibility_clean_single_iteration() -> None:
    ctx = _clean_single_iteration_context(".")

    result = _stage5_fastpath_eligibility(ctx, "success")

    assert result.eligible is True
    assert result.reason == "clean_single_iteration"


@pytest.mark.parametrize(
    "intent_data",
    [
        {"mechanical": True},
        {"codemods": [{"op": "replace"}]},
    ],
)
def test_eligibility_mechanical_and_codemod_flows(intent_data: dict[str, Any]) -> None:
    ctx = _mechanical_context(".", intent_data=intent_data)

    result = _stage5_fastpath_eligibility(ctx, "success")

    assert result.eligible is True
    assert result.reason == "mechanical_flow"


@pytest.mark.parametrize(
    "mutator",
    [
        lambda c: setattr(c, "replan_attempts", 1),
        lambda c: c.carried_review_findings.append({"id": "F-1"}),
        lambda c: c.intent_data.update({"replan_feedback": "retry"}),
        lambda c: setattr(c.stage_results["execute"], "status", StageStatus.FAILED),
    ],
)
def test_eligibility_rejects_recovery_signals_in_mechanical_flow(mutator: Any) -> None:
    ctx = _mechanical_context(".", intent_data={"mechanical": True})
    mutator(ctx)

    result = _stage5_fastpath_eligibility(ctx, "success")

    assert result.eligible is False
    assert result.reason == "recovery_signals_present"


def test_eligibility_rejects_ledger_recovery_row_in_mechanical_flow(tmp_path: Path) -> None:
    ledger = tmp_path / "executions.jsonl"
    ledger.write_text(json.dumps({"execution_id": "E-3-z", "action_origin": "ci_fix"}) + "\n")
    ctx = _mechanical_context(str(tmp_path), intent_data={"mechanical": True})

    result = _stage5_fastpath_eligibility(ctx, "success", ledger_path=str(ledger))

    assert result.eligible is False
    assert result.reason == "ledger_failure_or_recovery_rows"


@pytest.mark.parametrize(
    ("review_iterations_done", "consensus_iterations", "total_iterations"),
    [
        (2, 1, 1),
        (1, 2, 1),
        (1, 1, 2),
    ],
)
def test_eligibility_rejects_multi_iteration_review(
    review_iterations_done: int, consensus_iterations: int, total_iterations: int
) -> None:
    ctx = _clean_single_iteration_context(".")
    ctx.review_iterations_done = review_iterations_done
    ctx.stage_results["review"].payload = {
        "consensus": {"approved": True, "iterations": consensus_iterations},
        "total_iterations": total_iterations,
    }

    result = _stage5_fastpath_eligibility(ctx, "success")

    assert result.eligible is False
    assert result.reason == "multi_iteration_or_unverified_review"


@pytest.mark.parametrize("verdict", ["failure", None])
def test_eligibility_rejects_non_success_verdict(verdict: str | None) -> None:
    ctx = _clean_single_iteration_context(".")

    result = _stage5_fastpath_eligibility(ctx, verdict)

    assert result.eligible is False
    assert result.reason == "non_success_verdict"


@pytest.mark.parametrize(
    "mutator",
    [
        lambda c: setattr(c, "replan_attempts", 1),
        lambda c: c.carried_review_findings.append({"id": "F-1"}),
        lambda c: c.intent_data.update({"replan_feedback": "retry"}),
        lambda c: setattr(c.stage_results["execute"], "status", StageStatus.FAILED),
        lambda c: c.stage_results["review"].payload["consensus"].update({"withdrawn": True}),
        lambda c: c.stage_results["review"].payload["consensus"].update({"pipeline_defect": True}),
        lambda c: c.stage_results["review"].payload["consensus"].update({"restarted": True}),
    ],
)
def test_eligibility_rejects_recovery_signals(mutator: Any) -> None:
    ctx = _clean_single_iteration_context(".")
    mutator(ctx)

    result = _stage5_fastpath_eligibility(ctx, "success")

    assert result.eligible is False
    assert result.reason == "recovery_signals_present"


@pytest.mark.parametrize(
    "bad_row",
    [
        {"parent_action_id": EXEC, "outcome": "failure"},
        {"action_id": EXEC, "verdict": "failure"},
        {"execution_branch": EXEC, "error_context": "RuntimeError: failed"},
        {"execution_id": "E-3-z", "action_origin": "pr_review"},
        {"execution_id": "E-3-z", "action_origin": "ci_fix"},
        {"execution_id": "E-3-z", "action_origin": "recovery"},
    ],
)
def test_eligibility_rejects_ledger_failure_or_recovery_rows(tmp_path: Path, bad_row: dict[str, Any]) -> None:
    ledger = tmp_path / "executions.jsonl"
    ledger.write_text(json.dumps(bad_row) + "\n")
    ctx = _clean_single_iteration_context(str(tmp_path))

    result = _stage5_fastpath_eligibility(ctx, "success", ledger_path=str(ledger))

    assert result.eligible is False
    assert result.reason == "ledger_failure_or_recovery_rows"


@pytest.mark.parametrize("mechanical", [False, True])
def test_eligibility_respects_explicit_kb_extract_opt_out(mechanical: bool) -> None:
    ctx = (
        _mechanical_context(".", intent_data={"mechanical": True, "kb_extract": True})
        if mechanical
        else _clean_single_iteration_context(".")
    )
    ctx.intent_data["kb_extract"] = True

    result = _stage5_fastpath_eligibility(ctx, "success")

    assert result.eligible is False
    assert result.reason == "explicit_kb_extract"


def test_eligibility_rejects_standalone_context_without_review() -> None:
    ctx = FlowContext(target_worktree=".", execution_branch=EXEC, token_reduce=False)
    ctx.stage_results["execute"] = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, start_time="t")

    result = _stage5_fastpath_eligibility(ctx, "success")

    assert result.eligible is False
    assert result.reason == "multi_iteration_or_unverified_review"


@pytest.mark.parametrize("mode", ["clean_single_iteration", "mechanical_flow"])
def test_fastpath_runs_without_llm_dispatcher_calls(
    fastpath_repo_template: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    repo = _own_repo(fastpath_repo_template, tmp_path / mode)
    dispatcher_calls: list[tuple[Any, ...]] = []

    def _forbid_dispatch(*args: Any, **kwargs: Any) -> int:
        dispatcher_calls.append((args, kwargs))
        raise AssertionError("LLM dispatcher must not be called on Stage 5 fast-path")

    ctx = (
        _clean_single_iteration_context(str(repo.host), dispatcher=_forbid_dispatch)
        if mode == "clean_single_iteration"
        else _mechanical_context(str(repo.host), intent_data={"mechanical": True}, dispatcher=_forbid_dispatch)
    )

    result = _run_calibrate_hermetic(ctx, monkeypatch)

    assert dispatcher_calls == []
    assert result.status == StageStatus.SUCCESS
    assert result.payload["calibration_fast_path"] is True
    assert result.payload["calibration_fast_path_reason"] == mode
    assert result.payload["promoted_candidates"] == []
    assert _knowledge_files(repo) == []


def test_fastpath_produces_byte_identical_report_and_ledger_rows(
    fastpath_repo_template: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fast_repo = _own_repo(fastpath_repo_template, tmp_path / "fast")
    full_repo = _own_repo(fastpath_repo_template, tmp_path / "full")
    monkeypatch.setattr(calibration_generate_module, "datetime", _FixedDatetime)

    fast_ctx = _clean_single_iteration_context(str(fast_repo.host))
    full_ctx = _clean_single_iteration_context(str(full_repo.host))
    full_ctx.review_iterations_done = 2
    full_ctx.stage_results["review"].payload = {
        "consensus": {"approved": True, "iterations": 2},
        "total_iterations": 2,
    }

    fast_res = _run_calibrate_hermetic(fast_ctx, monkeypatch)
    full_res = _run_calibrate_hermetic(full_ctx, monkeypatch)

    assert fast_res.status == StageStatus.SUCCESS
    assert full_res.status == StageStatus.SUCCESS
    assert fast_res.payload["calibration_fast_path"] is True
    assert full_res.payload["calibration_fast_path"] is False

    fast_report = checked_git(fast_repo.host, "show", f"refs/heads/{CALIBRATED}:{REPORT_REL}")
    full_report = checked_git(full_repo.host, "show", f"refs/heads/{CALIBRATED}:{REPORT_REL}")
    assert fast_report == full_report

    fast_rows = read_merged_rows_at_ref(str(fast_repo.host), f"refs/heads/{CALIBRATED}", "executions.jsonl")
    full_rows = read_merged_rows_at_ref(str(full_repo.host), f"refs/heads/{CALIBRATED}", "executions.jsonl")
    fast_cal = [r for r in fast_rows if r.get("action_type") == "ACT-CAL"]
    full_cal = [r for r in full_rows if r.get("action_type") == "ACT-CAL"]
    fast_rec = [r for r in fast_rows if r.get("event_type") == "reconciliation"]
    full_rec = [r for r in full_rows if r.get("event_type") == "reconciliation"]
    assert _strip_volatile(fast_cal) == _strip_volatile(full_cal)
    assert _strip_volatile(fast_rec) == _strip_volatile(full_rec)
    assert len(fast_rec) == 1

    assert _calibrated_subjects(fast_repo) == [
        "chore(calibration): add calibration report for P-2-y",
        "chore(calibration): record stage 5 reconciliation",
    ]
    assert _calibrated_subjects(full_repo) == [
        "chore(calibration): add calibration report for P-2-y",
        "chore(calibration): record stage 5 reconciliation",
    ]
    assert _knowledge_files(fast_repo) == []
    assert _knowledge_files(full_repo) == []
    assert fast_res.payload["promoted_candidates"] == []
    assert len(full_res.payload["promoted_candidates"]) == 1


@pytest.mark.parametrize("case", ["multi_iteration", "recovered"])
def test_selective_kb_extraction_runs_for_multi_iteration_and_recovered_flows(
    fastpath_repo_template: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    repo = _own_repo(fastpath_repo_template, tmp_path / case)
    ctx = _clean_single_iteration_context(str(repo.host))
    if case == "multi_iteration":
        ctx.review_iterations_done = 2
        ctx.stage_results["review"].payload = {
            "consensus": {"approved": True, "iterations": 2},
            "total_iterations": 2,
        }
    else:
        ctx.replan_attempts = 1

    promote_calls: list[dict[str, Any]] = []
    real_promote = calibrate_stage_module.promote_pending_candidates

    def _spy_promote(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        promote_calls.append(kwargs)
        return real_promote(*args, **kwargs)

    monkeypatch.setattr(calibrate_stage_module, "promote_pending_candidates", _spy_promote)

    result = _run_calibrate_hermetic(ctx, monkeypatch)

    assert result.status == StageStatus.SUCCESS
    assert result.payload["calibration_fast_path"] is False
    assert len(promote_calls) == 1
    assert len(result.payload["promoted_candidates"]) == 1


def test_run_stage5_skips_promote_on_fastpath_and_keeps_reconcile(tmp_path: Path) -> None:
    ledger = tmp_path / LEDGER_REL
    ledger.parent.mkdir(parents=True)
    ledger.write_text(json.dumps({"action_id": EXEC, "event_type": "execution", "verdict": "unknown"}) + "\n")
    db_path = tmp_path / DB_REL
    db_path.parent.mkdir(parents=True)
    db_path.write_text("")

    calls: list[str] = []
    report = SimpleNamespace(calibrated_branch=CALIBRATED, to_dict=lambda: {"plan_id": "P-2-y"})
    steps = Stage5Steps(
        calibrate=lambda **kwargs: (calls.append("calibrate"), report)[1],
        reconcile=lambda **kwargs: (calls.append("reconcile"), {"reconciled": 1, "expired": 0})[1],
        promote=lambda **kwargs: (calls.append("promote"), [{"id": "KB-1"}])[1],
        commit_reconciliation=lambda ctx, repo_dir: calls.append("commit_reconciliation"),
        commit_promoted=lambda ctx, repo_dir, count: calls.append("commit_promoted"),
        warn_ledger_failure=lambda ctx, stage, path, exc: calls.append("warn"),
    )
    ctx = _clean_single_iteration_context(str(tmp_path))

    outcome = run_stage5(ctx, steps, verdict="success")

    assert outcome.fast_path is True
    assert outcome.fast_path_reason == "clean_single_iteration"
    assert outcome.promoted_candidates == []
    assert calls == ["calibrate", "reconcile", "commit_reconciliation"]
    assert any("Stage 5 calibration fast-path active (clean_single_iteration)" in line for line in ctx.logs)
