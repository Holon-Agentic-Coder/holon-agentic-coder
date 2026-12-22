import json
from pathlib import Path

import pytest
from sandbox_executor.flow import FlowContext, StageStatus, run_calibrate_stage
from sandbox_executor.flow.stages import calibrate
from sandbox_executor.knowledge import ActionIndexDatabase

from tests.flow.helpers import _append_jsonl, _configure_identity
from tests.shallow_wrapper_helpers import checked_git

EXECUTION_BRANCH = "I-100-intent/P-200-plan/E-300-exec/_"
CALIBRATED_BRANCH = "I-100-intent/P-200-plan/E-300-exec/calibrated"
PROMOTED_COMMIT = "chore(calibration): record stage 5 promoted knowledge and wisdom"
OLD_FINGERPRINTS = [f"oldfail{i}_fp" for i in range(3)]
NEW_FINGERPRINTS = [f"newfail{i}_fp" for i in range(2)]


def _setup_repo(repo: Path) -> None:
    checked_git(repo, "init", "-q", "-b", "main")
    _configure_identity(repo)
    (repo / ".gitignore").write_text("holon-knowledge/.index/\n", encoding="utf-8")
    ledger = repo / "holon-knowledge" / "ledger" / "executions.jsonl"
    ledger.parent.mkdir(parents=True)
    ledger.write_text("", encoding="utf-8")
    checked_git(repo, "add", "-A")
    checked_git(repo, "commit", "-q", "-m", "initial")
    checked_git(repo, "checkout", "-q", "-b", EXECUTION_BRANCH)
    (repo / "src.py").write_text("x = 1\n", encoding="utf-8")
    checked_git(repo, "add", "-A")
    checked_git(repo, "commit", "-q", "-m", "execution change")


def _seed_index(repo: Path, fingerprints: list[str]) -> None:
    index_dir = repo / "holon-knowledge" / ".index"
    index_dir.mkdir(parents=True, exist_ok=True)
    seed_ledger = index_dir / "seed.jsonl"
    with open(seed_ledger, "w", encoding="utf-8") as f:
        for fp in fingerprints:
            for i in range(3):
                row = {"action_id": f"act-{fp}-{i}", "context_fingerprint": fp, "verdict": "failure"}
                f.write(json.dumps(row) + "\n")
    ActionIndexDatabase(db_path=str(index_dir / "action_index.db")).sync_ledger(str(seed_ledger))


def _commit_failure_modes(repo: Path, fingerprints: list[str]) -> None:
    target = repo / "holon-knowledge" / "kb" / "failure_modes"
    target.mkdir(parents=True, exist_ok=True)
    for fp in fingerprints:
        (target / f"KB-failure-{fp[:8]}.json").write_text(json.dumps({"kb_id": f"KB-failure-{fp[:8]}"}) + "\n")
    checked_git(repo, "add", "holon-knowledge/kb")
    checked_git(repo, "commit", "-q", "-m", "earlier promotions")


class _FakeCalibrationReport:
    def __init__(self, calibrated_branch: str) -> None:
        self.calibrated_branch = calibrated_branch

    def to_dict(self) -> dict[str, str]:
        return {"calibrated_branch": self.calibrated_branch}


def _run_stage(monkeypatch: pytest.MonkeyPatch, repo: Path, run_number: int = 1) -> tuple[FlowContext, object]:

    def fake_run_calibrate(**_kwargs):
        checked_git(repo, "checkout", "-q", "-B", CALIBRATED_BRANCH)
        (repo / "plans").mkdir(exist_ok=True)
        (repo / "plans" / "P-200-plan_calibration.md").write_text(f"# Calibration {run_number}\n", encoding="utf-8")
        checked_git(repo, "add", "plans")
        checked_git(repo, "commit", "-q", "-m", "calibration report")
        return _FakeCalibrationReport(CALIBRATED_BRANCH)

    def fake_reconcile(**kwargs):
        _append_jsonl(Path(kwargs["ledger_path"]), {"entry_type": "action", "action_id": f"ACT-RECON-{run_number}"})

    ctx = FlowContext(
        repo_dir=str(repo),
        execution_branch=EXECUTION_BRANCH,
        plan_branch="I-100-intent/P-200-plan/_",
        dry_run=False,
        skip_push=True,
    )
    monkeypatch.setattr(calibrate, "run_calibrate", fake_run_calibrate)
    monkeypatch.setattr(calibrate, "reconcile_records", fake_reconcile)
    res = run_calibrate_stage(ctx)
    return ctx, res


def _logged(ctx: FlowContext, message: str) -> bool:
    return any(msg.endswith(f"] {message}") for msg in ctx.logs)


def _promoted_commit_files(repo: Path) -> list[str]:
    assert checked_git(repo, "log", "-1", "--format=%s", CALIBRATED_BRANCH) == PROMOTED_COMMIT
    return checked_git(repo, "show", "--name-only", "--format=", CALIBRATED_BRANCH, strip=False).split()


def test_stage5_logs_only_the_candidates_this_run_promoted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_repo(tmp_path)
    _seed_index(tmp_path, OLD_FINGERPRINTS + NEW_FINGERPRINTS)
    _commit_failure_modes(tmp_path, OLD_FINGERPRINTS)

    ctx, res = _run_stage(monkeypatch, tmp_path)

    assert res.status == StageStatus.SUCCESS
    m, total = len(NEW_FINGERPRINTS), len(OLD_FINGERPRINTS) + len(NEW_FINGERPRINTS)
    assert _logged(ctx, f"Stage 5 promoted {m} new knowledge/wisdom candidate(s) this run.")
    assert not any(f"promoted {total}" in msg for msg in ctx.logs)
    assert len(res.payload["promoted_candidates"]) == m
    assert checked_git(tmp_path, "log", "--format=%s", CALIBRATED_BRANCH, strip=False).count(PROMOTED_COMMIT) == 0
    committed_failure_modes = checked_git(
        tmp_path, "ls-tree", "-r", "--name-only", CALIBRATED_BRANCH, "holon-knowledge/kb/failure_modes", strip=False
    ).splitlines()
    assert sorted(committed_failure_modes) == sorted(
        f"holon-knowledge/kb/failure_modes/KB-failure-{fp[:8]}.json" for fp in OLD_FINGERPRINTS
    )


def test_stage5_second_run_promotes_and_commits_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_repo(tmp_path)
    _seed_index(tmp_path, NEW_FINGERPRINTS)
    _run_stage(monkeypatch, tmp_path, run_number=1)
    assert checked_git(tmp_path, "log", "--format=%s", CALIBRATED_BRANCH, strip=False).count(PROMOTED_COMMIT) == 0

    ctx, res = _run_stage(monkeypatch, tmp_path, run_number=2)

    assert res.status == StageStatus.SUCCESS
    assert _logged(ctx, "Stage 5 promoted no new knowledge/wisdom candidates this run.")
    assert res.payload["promoted_candidates"] == []
    assert checked_git(tmp_path, "log", "--format=%s", CALIBRATED_BRANCH, strip=False).count(PROMOTED_COMMIT) == 0
    assert not any("zero modifications to commit" in msg for msg in ctx.logs)


def test_stage5_commits_straggler_artifacts_when_nothing_is_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_repo(tmp_path)
    straggler = tmp_path / "holon-knowledge" / "wisdom" / "straggler.json"
    straggler.parent.mkdir(parents=True)
    straggler.write_text('{"wisdom_id": "W-straggle"}\n', encoding="utf-8")
    (tmp_path / "holon-knowledge" / ".index").mkdir(parents=True)
    (tmp_path / "holon-knowledge" / ".index" / "action_index.db").touch()

    monkeypatch.setattr(calibrate, "promote_pending_candidates", lambda *_args, **_kwargs: [])
    ctx, res = _run_stage(monkeypatch, tmp_path)

    assert res.status == StageStatus.SUCCESS
    assert _logged(ctx, "Stage 5 promoted no new knowledge/wisdom candidates this run.")
    assert _promoted_commit_files(tmp_path) == ["holon-knowledge/wisdom/straggler.json"]
