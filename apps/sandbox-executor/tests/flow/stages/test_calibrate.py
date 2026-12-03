"""Tests for the Stage 5 commits of promoted knowledge base and wisdom artefacts."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from sandbox_executor.flow import FlowContext, StageStatus, run_calibrate_stage
from sandbox_executor.ledger import read_merged_text

from tests.flow.helpers import _append_jsonl, _configure_identity
from tests.flow.sleep_patch import scoped_sleep_patch


class _FakeReport:
    def __init__(self, calibrated_branch: str | None = None) -> None:
        self.calibrated_branch = calibrated_branch

    def to_dict(self) -> dict[str, object]:
        return {"calibrated_branch": self.calibrated_branch} if self.calibrated_branch is not None else {}


class _CallRecorder:
    def __init__(self, return_value: object = None) -> None:
        self.return_value = return_value
        self.calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def __call__(self, *args: object, **kwargs: object) -> object:
        self.calls.append((args, kwargs))
        return self.return_value


class TestStage5PromotedArtifactsCommit:
    """Hermetic unit tests for Stage 5 promoted knowledge base and wisdom commits."""

    @staticmethod
    def _setup_repo(tmp_path: Path, execution_branch: str) -> None:
        def git(*args: str) -> str:
            return subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True).stdout

        git("init", "-q", "-b", "main")
        _configure_identity(tmp_path)
        (tmp_path / ".gitignore").write_text("holon-knowledge/.index/\n", encoding="utf-8")
        ledger = tmp_path / "holon-knowledge" / "ledger" / "executions.jsonl"
        ledger.parent.mkdir(parents=True)
        ledger.write_text("", encoding="utf-8")
        git("add", "-A")
        git("commit", "-q", "-m", "initial")
        git("checkout", "-q", "-b", execution_branch)
        (tmp_path / "src.py").write_text("x = 1\n", encoding="utf-8")
        git("add", "-A")
        git("commit", "-q", "-m", "execution change")
        (tmp_path / "holon-knowledge" / ".index").mkdir(parents=True, exist_ok=True)
        (tmp_path / "holon-knowledge" / ".index" / "action_index.db").touch()

    def test_stage5_commits_promoted_knowledge_and_wisdom_on_calibrated(self, tmp_path, monkeypatch):
        """When candidate artifacts are promoted on /calibrated, stage and commit them and ff execution_branch."""

        def git(*args: str) -> str:
            return subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True).stdout

        execution_branch = "I-100-intent/P-200-plan/E-300-exec/_"
        calibrated_branch = "I-100-intent/P-200-plan/E-300-exec/calibrated"
        self._setup_repo(tmp_path, execution_branch)

        def fake_run_calibrate(**_kwargs):
            git("checkout", "-q", "-B", calibrated_branch)
            (tmp_path / "plans").mkdir(exist_ok=True)
            (tmp_path / "plans" / "P-200-plan_calibration.md").write_text("# Calibration\n", encoding="utf-8")
            git("add", "plans")
            git("commit", "-q", "-m", "calibration report")
            return _FakeReport(calibrated_branch)

        def fake_reconcile(**kwargs):
            _append_jsonl(Path(kwargs["ledger_path"]), {"entry_type": "action", "action_id": "ACT-RECON-1"})

        def fake_promote(index_db, kb_dir, wb_dir, min_trials=2, dry_run=False):
            os.makedirs(kb_dir, exist_ok=True)
            os.makedirs(wb_dir, exist_ok=True)
            with open(os.path.join(kb_dir, "KB-test.json"), "w", encoding="utf-8") as f:
                f.write('{"title": "test kb"}\n')
            with open(os.path.join(wb_dir, "WB-test.json"), "w", encoding="utf-8") as f:
                f.write('{"title": "test wisdom"}\n')
            return [{"id": "KB-test", "type": "kb"}, {"id": "WB-test", "type": "wisdom"}]

        ctx = FlowContext(
            repo_dir=str(tmp_path),
            execution_branch=execution_branch,
            plan_branch="I-100-intent/P-200-plan/_",
            dry_run=False,
            skip_push=True,
        )
        monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.run_calibrate", fake_run_calibrate)
        monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.reconcile_records", fake_reconcile)
        monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.promote_pending_candidates", fake_promote)
        res = run_calibrate_stage(ctx)

        assert res.status == StageStatus.SUCCESS
        log_messages = git("log", "-3", "--format=%s", calibrated_branch).strip().splitlines()
        assert log_messages[0] == "chore(calibration): record stage 5 promoted knowledge and wisdom"
        assert log_messages[1] == "chore(calibration): record stage 5 reconciliation"
        assert log_messages[2] == "calibration report"

        assert git("rev-parse", execution_branch).strip() == git("rev-parse", calibrated_branch).strip()
        assert '{"title": "test kb"}' in git("show", f"{calibrated_branch}:holon-knowledge/kb/KB-test.json")
        assert '{"title": "test wisdom"}' in git("show", f"{calibrated_branch}:holon-knowledge/wisdom/WB-test.json")
        assert git("status", "--porcelain").strip() == ""

    def test_stage5_promoted_candidates_noop_when_empty(self, tmp_path, monkeypatch):
        """When promote_pending_candidates returns empty, no promoted artifacts commit is created."""

        def git(*args: str) -> str:
            return subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True).stdout

        execution_branch = "I-100-intent/P-200-plan/E-300-exec/_"
        calibrated_branch = "I-100-intent/P-200-plan/E-300-exec/calibrated"
        self._setup_repo(tmp_path, execution_branch)

        def fake_run_calibrate(**_kwargs):
            git("checkout", "-q", "-B", calibrated_branch)
            (tmp_path / "plans").mkdir(exist_ok=True)
            (tmp_path / "plans" / "P-200-plan_calibration.md").write_text("# Calibration\n", encoding="utf-8")
            git("add", "plans")
            git("commit", "-q", "-m", "calibration report")
            return _FakeReport(calibrated_branch)

        def fake_reconcile(**kwargs):
            _append_jsonl(Path(kwargs["ledger_path"]), {"entry_type": "action", "action_id": "ACT-RECON-1"})

        ctx = FlowContext(
            repo_dir=str(tmp_path),
            execution_branch=execution_branch,
            plan_branch="I-100-intent/P-200-plan/_",
            dry_run=False,
            skip_push=True,
        )
        monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.run_calibrate", fake_run_calibrate)
        monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.reconcile_records", fake_reconcile)
        monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.promote_pending_candidates", lambda *a, **k: [])
        res = run_calibrate_stage(ctx)

        assert res.status == StageStatus.SUCCESS
        latest_msg = git("log", "-1", "--format=%s", calibrated_branch).strip()
        assert latest_msg == "chore(calibration): record stage 5 reconciliation"
        all_logs = git("log", "--format=%s", calibrated_branch)
        assert "record stage 5 promoted knowledge and wisdom" not in all_logs
        assert res.payload["promoted_candidates"] == []

    def test_stage5_calibration_failure_skips_reconciliation_and_promotion(self, tmp_path, monkeypatch):
        """When calibration fails, Stage 5 fails closed: nothing is reconciled, promoted or committed."""

        def git(*args: str) -> str:
            return subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True).stdout

        execution_branch = "I-100-intent/P-200-plan/E-300-exec/_"
        self._setup_repo(tmp_path, execution_branch)
        execution_tip = git("rev-parse", execution_branch).strip()
        ledger = tmp_path / "holon-knowledge" / "ledger" / "executions.jsonl"

        def fake_run_calibrate(**_kwargs):
            raise RuntimeError("calibration failure")

        fake_reconcile = _CallRecorder()
        fake_promote = _CallRecorder(return_value=[{"id": "KB-fail", "type": "kb"}])

        ctx = FlowContext(
            repo_dir=str(tmp_path),
            execution_branch=execution_branch,
            plan_branch="I-100-intent/P-200-plan/_",
            dry_run=False,
            skip_push=True,
        )
        monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.run_calibrate", fake_run_calibrate)
        monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.reconcile_records", fake_reconcile)
        monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.promote_pending_candidates", fake_promote)
        with scoped_sleep_patch("sandbox_executor.flow.calibrate_retry") as sleep:
            res = run_calibrate_stage(ctx)

        assert res.status == StageStatus.FAILED
        assert fake_reconcile.calls == []
        assert fake_promote.calls == []
        sleep.assert_not_called()
        status = git("status", "--porcelain", "--untracked-files=all")
        assert "holon-knowledge/kb/KB-fail.json" not in status
        assert "holon-knowledge/wisdom/WB-fail.json" not in status
        assert git("rev-parse", execution_branch).strip() == execution_tip
        rows = [line for line in (read_merged_text(str(ledger)) or "").splitlines() if line.strip()]
        assert len(rows) == 1
        assert '"outcome": "failure"' in rows[0]
        assert "ACT-CAL-" in rows[0]

    def test_stage5_promoted_candidates_dry_run_noop(self, tmp_path, monkeypatch):
        """When running in dry-run mode, promote_pending_candidates gets dry_run=True and commits are skipped."""

        def git(*args: str) -> str:
            return subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True).stdout

        execution_branch = "I-100-intent/P-200-plan/E-300-exec/_"
        self._setup_repo(tmp_path, execution_branch)

        mock_promote = _CallRecorder(return_value=[{"id": "KB-dry"}])

        ctx = FlowContext(
            repo_dir=str(tmp_path),
            execution_branch=execution_branch,
            plan_branch="I-100-intent/P-200-plan/_",
            dry_run=True,
            skip_push=True,
        )
        monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.promote_pending_candidates", mock_promote)
        res = run_calibrate_stage(ctx)

        assert res.status == StageStatus.SUCCESS
        assert len(mock_promote.calls) == 1
        assert mock_promote.calls[0][1]["dry_run"] is True
        assert git("log", "-1", "--format=%s", execution_branch).strip() == "execution change"

    def test_stage5_promoted_candidates_zero_churn_when_facts_exist(self, tmp_path, monkeypatch):
        """When promoted candidates correspond to pre-existing unchanged facts, 0 commits are created."""

        def git(*args: str) -> str:
            return subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True).stdout

        execution_branch = "I-100-intent/P-200-plan/E-300-exec/_"
        calibrated_branch = "I-100-intent/P-200-plan/E-300-exec/calibrated"
        self._setup_repo(tmp_path, execution_branch)

        # Pre-create and commit KB and WB facts on execution branch
        kb_file = tmp_path / "holon-knowledge" / "kb" / "patterns" / "KB-existing.json"
        wb_file = tmp_path / "holon-knowledge" / "wisdom" / "heuristics" / "WB-existing.json"
        kb_file.parent.mkdir(parents=True, exist_ok=True)
        wb_file.parent.mkdir(parents=True, exist_ok=True)
        kb_file.write_text('{"kb_id": "KB-existing"}\n', encoding="utf-8")
        wb_file.write_text('{"wb_id": "WB-existing"}\n', encoding="utf-8")
        git("add", "holon-knowledge")
        git("commit", "-q", "-m", "pre-existing facts")

        def fake_run_calibrate(**_kwargs):
            git("checkout", "-q", "-B", calibrated_branch)
            (tmp_path / "plans").mkdir(exist_ok=True)
            (tmp_path / "plans" / "P-200-plan_calibration.md").write_text("# Calibration\n", encoding="utf-8")
            git("add", "plans")
            git("commit", "-q", "-m", "calibration report")
            return _FakeReport(calibrated_branch)

        def fake_reconcile(**kwargs):
            _append_jsonl(Path(kwargs["ledger_path"]), {"entry_type": "action", "action_id": "ACT-RECON-1"})

        def fake_promote(index_db, kb_dir, wb_dir, min_trials=2, dry_run=False):
            return [
                {"kb_id": "KB-existing", "persisted_path": str(kb_file)},
                {"wb_id": "WB-existing", "persisted_path": str(wb_file)},
            ]

        ctx = FlowContext(
            repo_dir=str(tmp_path),
            execution_branch=execution_branch,
            plan_branch="I-100-intent/P-200-plan/_",
            dry_run=False,
            skip_push=True,
        )
        monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.run_calibrate", fake_run_calibrate)
        monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.reconcile_records", fake_reconcile)
        monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.promote_pending_candidates", fake_promote)
        res = run_calibrate_stage(ctx)

        assert res.status == StageStatus.SUCCESS
        all_logs = git("log", "--format=%s", calibrated_branch)
        assert "record stage 5 promoted knowledge and wisdom" not in all_logs
        assert git("status", "--porcelain").strip() == ""
        assert any(
            "Stage 5 promoted knowledge/wisdom artifacts unchanged: zero modifications to commit." in msg
            for msg in ctx.logs
        )

    def test_stage5_self_check_failure_fails_stage_commits_and_pushes_nothing(self, tmp_path, monkeypatch):
        """A report the self-check rejects fails Stage 5: no commit, no push, the condition named in the log."""
        from sandbox_executor.flow import FlowStage, StageResult

        def git(*args: str) -> str:
            return subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True).stdout

        execution_branch = "I-100-intent/P-200-plan/E-300-exec/_"
        self._setup_repo(tmp_path, execution_branch)
        approved = git("rev-parse", "main").strip()
        heads_before = git("for-each-ref", "--format=%(refname) %(objectname)", "refs/heads")
        ctx = FlowContext(
            repo_dir=str(tmp_path),
            execution_branch=execution_branch,
            plan_branch="I-100-intent/P-200-plan/_",
            dry_run=False,
            skip_push=False,
        )
        # The review approved the initial commit; the execution head adds code after it, so they disagree.
        review_payload = {"consensus": {"approved": True, "target_commit": approved}}
        ctx.stage_results["review"] = StageResult(
            stage=FlowStage.REVIEW, status=StageStatus.SUCCESS, payload=review_payload
        )
        # The merged-head CI gate passed for the moved head; the self-check must still reject the report.
        gate_passed = (None, {"state": "passed", "head": git("rev-parse", execution_branch).strip()})
        mock_publish = _CallRecorder()
        mock_reconcile = _CallRecorder()
        mock_record = _CallRecorder()
        monkeypatch.setattr(
            "sandbox_executor.flow.stages.calibrate.stage5_merged_head_gate", lambda *a, **k: gate_passed
        )
        monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.publish_calibration", mock_publish)
        monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.reconcile_records", mock_reconcile)
        monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.record_calibration_action", mock_record)
        res = run_calibrate_stage(ctx)

        assert res.status == StageStatus.FAILED
        assert "evaluated_not_approved" in res.error
        assert "nothing was committed or pushed" in res.error
        assert res.payload["self_check_conditions"] == ["evaluated_not_approved"]
        assert ctx.stage_results["calibrate"] is res
        assert any("self-check violated: evaluated_not_approved" in line for line in ctx.logs)
        assert mock_publish.calls == []
        assert mock_reconcile.calls == []
        assert mock_record.calls == []
        assert git("for-each-ref", "--format=%(refname) %(objectname)", "refs/heads") == heads_before
        assert not (tmp_path / "plans").exists()


def test_stage5_forwards_the_context_review_accounting_to_the_calibrate_step(tmp_path):
    """The calibrate step receives the counters of the flow's context; a context without them passes None."""
    from sandbox_executor.flow.stage5 import Stage5Steps, run_stage5
    from sandbox_executor.review_accounting import count_accounting

    seen: list[dict] = []

    def calibrate(**kwargs):
        seen.append(kwargs)
        return _FakeReport()

    steps = Stage5Steps(calibrate, _CallRecorder(), _CallRecorder(), _CallRecorder(), _CallRecorder(), _CallRecorder())
    counted = FlowContext(repo_dir=str(tmp_path), execution_branch="I-1-x/P-2-a/E-3-a/_")
    count_accounting(counted, "scoped_reviews")
    run_stage5(counted, steps, None, report_only=True)
    run_stage5(FlowContext(repo_dir=str(tmp_path), execution_branch="I-1-x/P-2-a/E-3-a/_"), steps, None, True)

    assert seen[0]["review_accounting"]["scoped_reviews"] == 1
    assert "seen_events" not in seen[0]["review_accounting"]
    assert seen[1]["review_accounting"] is None


def _setup_repo_with_broken_submodule(
    tmp_path: Path,
    execution_branch: str,
    *,
    already_on_exec: bool,
) -> tuple[Path, Path]:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    TestStage5PromotedArtifactsCommit._setup_repo(repo_dir, execution_branch)

    def git(cwd: Path, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    sub_src = tmp_path / "holon_coherence_src"
    subprocess.run(["git", "init", "-q", "-b", "main", str(sub_src)], check=True)
    _configure_identity(sub_src)
    (sub_src / "README.md").write_text("coherence\n", encoding="utf-8")
    git(sub_src, "add", "README.md")
    git(sub_src, "commit", "-qm", "init submodule")

    git(repo_dir, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_src), "holon-coherence")
    git(repo_dir, "commit", "-qm", "add submodule")
    if not already_on_exec:
        git(repo_dir, "checkout", "-q", "-b", "operator")

    raw_mod = git(repo_dir, "rev-parse", "--git-path", "modules/holon-coherence")
    module_git_dir = Path(raw_mod) if os.path.isabs(raw_mod) else repo_dir / raw_mod
    (repo_dir / "holon-coherence" / ".git").write_text(
        "gitdir: /nonexistent-container/workspace/.git/modules/holon-coherence\n",
        encoding="utf-8",
    )
    git(
        repo_dir,
        "config",
        "--file",
        str(module_git_dir / "config"),
        "core.worktree",
        "/nonexistent-container/workspace/holon-coherence",
    )
    return repo_dir, module_git_dir


@pytest.mark.parametrize("already_on_exec", [False, True])
def test_stage5_repairs_broken_submodule_gitfile_before_checkout(
    tmp_path: Path, already_on_exec: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    execution_branch = "I-100-intent/P-200-plan/E-300-exec/_"
    calibrated_branch = "I-100-intent/P-200-plan/E-300-exec/calibrated"
    repo_dir, module_git_dir = _setup_repo_with_broken_submodule(
        tmp_path,
        execution_branch,
        already_on_exec=already_on_exec,
    )

    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=repo_dir, check=True, capture_output=True, text=True).stdout.strip()

    def fake_run_calibrate(**_kwargs):
        git("checkout", "-q", "-B", calibrated_branch)
        (repo_dir / "plans").mkdir(exist_ok=True)
        (repo_dir / "plans" / "P-200-plan_calibration.md").write_text("# Calibration\n", encoding="utf-8")
        git("add", "plans")
        git("commit", "-q", "-m", "calibration report")
        return _FakeReport(calibrated_branch)

    ctx = FlowContext(
        repo_dir=str(repo_dir),
        execution_branch=execution_branch,
        plan_branch="I-100-intent/P-200-plan/_",
        dry_run=False,
        skip_push=True,
    )
    monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.run_calibrate", fake_run_calibrate)
    monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.reconcile_records", lambda *a, **k: None)
    monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.promote_pending_candidates", lambda *a, **k: [])
    res = run_calibrate_stage(ctx)

    assert res.status == StageStatus.SUCCESS
    gitdir_line = (repo_dir / "holon-coherence" / ".git").read_text(encoding="utf-8").strip()
    assert gitdir_line.startswith("gitdir: ")
    assert not os.path.isabs(gitdir_line.removeprefix("gitdir: "))
    worktree = git("config", "--file", str(module_git_dir / "config"), "--get", "core.worktree")
    assert not os.path.isabs(worktree)
    assert (
        subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=repo_dir / "holon-coherence",
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        == "true"
    )


def test_stage5_fails_closed_when_submodule_gitfile_cannot_be_repaired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    execution_branch = "I-100-intent/P-200-plan/E-300-exec/_"
    repo_dir, module_git_dir = _setup_repo_with_broken_submodule(
        tmp_path,
        execution_branch,
        already_on_exec=False,
    )
    shutil.rmtree(module_git_dir)

    mock_calibrate = _CallRecorder()
    ctx = FlowContext(
        repo_dir=str(repo_dir),
        execution_branch=execution_branch,
        plan_branch="I-100-intent/P-200-plan/_",
        dry_run=False,
        skip_push=True,
    )
    monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.run_calibrate", mock_calibrate)
    res = run_calibrate_stage(ctx)

    assert res.status == StageStatus.FAILED
    assert "holon-coherence/.git" in (res.error or "")
    assert mock_calibrate.calls == []
