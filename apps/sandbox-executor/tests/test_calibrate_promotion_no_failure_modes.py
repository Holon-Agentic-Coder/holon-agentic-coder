from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import stage5
from sandbox_executor.flow.calibrate_promotion import _commit_stage5_promoted_artifacts
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.knowledge.index import ActionIndexDatabase
from sandbox_executor.knowledge.wisdom import promote_pending_candidates

from scripts.check_no_flow_failure_modes import check_no_added_failure_modes, main
from tests.process_helpers import checked_git

CALIBRATED_BRANCH = "I-1-x/P-2-y/E-3-z/calibrated"
FAILURE_MODE_REL = "holon-knowledge/kb/failure_modes/KB-failure-34da5cc5f2b1c0b9.json"
PREEXISTING_FAILURE_MODE_REL = "holon-knowledge/kb/failure_modes/KB-failure-existing.json"
WISDOM_REL = "holon-knowledge/wisdom/wisdom-entry.json"
PROMOTED_COMMIT_SUBJECT = "chore(calibration): record stage 5 promoted knowledge and wisdom"


def _init_repo(repo: Path, *, with_preexisting_failure_mode: bool = False) -> str:
    checked_git(repo, "init", "-q", "-b", "main")
    checked_git(repo, "config", "user.name", "Test User")
    checked_git(repo, "config", "user.email", "test@example.com")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    if with_preexisting_failure_mode:
        existing = repo / PREEXISTING_FAILURE_MODE_REL
        existing.parent.mkdir(parents=True, exist_ok=True)
        existing.write_text('{"kb_id": "KB-failure-existing"}\n', encoding="utf-8")
    checked_git(repo, "add", "-A")
    checked_git(repo, "commit", "-q", "-m", "initial")
    base_sha = checked_git(repo, "rev-parse", "HEAD")
    checked_git(repo, "checkout", "-q", "-b", CALIBRATED_BRANCH)
    return base_sha


def _write_rel(repo: Path, rel_path: str, content: str) -> None:
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _stage5_context(repo: Path) -> FlowContext:
    return FlowContext(
        repo_dir=str(repo),
        calibrated_branch=CALIBRATED_BRANCH,
        dry_run=False,
        skip_push=True,
    )


def test_commit_stage5_excludes_failure_modes_and_commits_wisdom(tmp_path: Path) -> None:
    base_sha = _init_repo(tmp_path)
    _write_rel(tmp_path, FAILURE_MODE_REL, '{"kb_id": "KB-failure-34da5cc5f2b1c0b9"}\n')
    _write_rel(tmp_path, WISDOM_REL, '{"wisdom_id": "W-1"}\n')

    _commit_stage5_promoted_artifacts(_stage5_context(tmp_path), str(tmp_path), promoted_count=2)

    subjects = checked_git(tmp_path, "log", "--format=%s", f"{base_sha}..HEAD").splitlines()
    assert subjects == [PROMOTED_COMMIT_SUBJECT]
    committed_files = checked_git(tmp_path, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert committed_files == [WISDOM_REL]
    tree_files = checked_git(tmp_path, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
    assert FAILURE_MODE_REL not in tree_files
    assert checked_git(tmp_path, "diff", "--cached", "--name-only") == ""


def test_commit_stage5_creates_no_commit_when_only_failure_modes_exist(tmp_path: Path) -> None:
    base_sha = _init_repo(tmp_path)
    _write_rel(tmp_path, FAILURE_MODE_REL, '{"kb_id": "KB-failure-34da5cc5f2b1c0b9"}\n')

    _commit_stage5_promoted_artifacts(_stage5_context(tmp_path), str(tmp_path), promoted_count=1)

    assert checked_git(tmp_path, "rev-parse", "HEAD") == base_sha
    assert checked_git(tmp_path, "diff", "--cached", "--name-only") == ""


def test_check_no_flow_failure_modes_fails_when_pr_adds_failure_mode(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base_sha = _init_repo(tmp_path)
    _write_rel(tmp_path, FAILURE_MODE_REL, '{"kb_id": "KB-failure-34da5cc5f2b1c0b9"}\n')
    checked_git(tmp_path, "add", FAILURE_MODE_REL)
    checked_git(tmp_path, "commit", "-q", "-m", "add failure mode")
    head_sha = checked_git(tmp_path, "rev-parse", "HEAD")

    assert check_no_added_failure_modes(base_sha, head_sha, repo=tmp_path) == [FAILURE_MODE_REL]

    exit_code = main(["--repo", str(tmp_path), "--base", base_sha, "--head", head_sha])
    captured = capsys.readouterr()

    assert exit_code == 1
    assert FAILURE_MODE_REL in captured.err


def test_check_no_flow_failure_modes_passes_when_no_failure_modes_added(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base_sha = _init_repo(tmp_path, with_preexisting_failure_mode=True)
    _write_rel(tmp_path, WISDOM_REL, '{"wisdom_id": "W-1"}\n')
    _write_rel(tmp_path, "src/module.py", "VALUE = 1\n")
    checked_git(tmp_path, "add", WISDOM_REL, "src/module.py")
    checked_git(tmp_path, "commit", "-q", "-m", "add wisdom and code")
    head_sha = checked_git(tmp_path, "rev-parse", "HEAD")

    assert check_no_added_failure_modes(base_sha, head_sha, repo=tmp_path) == []

    exit_code = main(["--repo", str(tmp_path), "--base", base_sha, "--head", head_sha])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert captured.err == ""


def test_check_no_flow_failure_modes_ignores_failure_mode_deleted_on_diverged_base(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _init_repo(tmp_path, with_preexisting_failure_mode=True)
    _write_rel(tmp_path, WISDOM_REL, '{"wisdom_id": "W-1"}\n')
    checked_git(tmp_path, "add", WISDOM_REL)
    checked_git(tmp_path, "commit", "-q", "-m", "pr adds wisdom")
    head_sha = checked_git(tmp_path, "rev-parse", "HEAD")

    checked_git(tmp_path, "checkout", "-q", "main")
    checked_git(tmp_path, "rm", "-q", PREEXISTING_FAILURE_MODE_REL)
    checked_git(tmp_path, "commit", "-q", "-m", "main deletes preexisting failure mode")
    diverged_base_sha = checked_git(tmp_path, "rev-parse", "HEAD")

    assert check_no_added_failure_modes(diverged_base_sha, head_sha, repo=tmp_path) == []

    exit_code = main(["--repo", str(tmp_path), "--base", diverged_base_sha, "--head", head_sha])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert captured.err == ""


def test_check_no_flow_failure_modes_exits_2_on_invalid_git_ref(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base_sha = _init_repo(tmp_path)

    exit_code = main(["--repo", str(tmp_path), "--base", base_sha, "--head", "nonexistent-ref"])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert captured.err != ""


def test_commit_stage5_removes_untracked_leftovers_even_when_promoted_count_is_zero(tmp_path: Path) -> None:
    base_sha = _init_repo(tmp_path)
    _write_rel(tmp_path, FAILURE_MODE_REL, '{"kb_id": "KB-failure-34da5cc5f2b1c0b9"}\n')
    non_leftover = "holon-knowledge/kb/failure_modes/notes.txt"
    _write_rel(tmp_path, non_leftover, "keep me\n")
    symlink_target = tmp_path / "outside.json"
    symlink_target.write_text("{}\n", encoding="utf-8")
    symlink_path = tmp_path / "holon-knowledge/kb/failure_modes/KB-failure-symlink.json"
    symlink_path.symlink_to(symlink_target)

    _commit_stage5_promoted_artifacts(_stage5_context(tmp_path), str(tmp_path), promoted_count=0)

    assert checked_git(tmp_path, "rev-parse", "HEAD") == base_sha
    assert not (tmp_path / FAILURE_MODE_REL).exists()
    assert (tmp_path / non_leftover).exists()
    assert symlink_path.is_symlink() and symlink_target.exists()


def test_promote_pending_candidates_skips_failure_modes_when_disabled(tmp_path: Path) -> None:
    db_path = tmp_path / "holon-knowledge" / ".index" / "action_index.db"
    kb_dir = tmp_path / "holon-knowledge" / "kb"
    wb_dir = tmp_path / "holon-knowledge" / "wisdom"
    ledger_dir = tmp_path / "holon-knowledge" / "ledger"
    ledger_dir.mkdir(parents=True)
    db = ActionIndexDatabase(db_path=str(db_path))
    conn = db.get_connection()
    with conn:
        conn.execute(
            "INSERT INTO action_signatures "
            "(signature_hash, context_fingerprint, action_origin, success_count, failure_count, last_seen_ts) "
            "VALUES ('sig-1', 'fp1234567890', 'execute', 0, 3, '2026-01-01T00:00:00Z');"
        )
        conn.execute(
            "INSERT INTO action_records "
            "(record_id, action, target, category, error_context, context_fingerprint, outcome, created_at) "
            "VALUES ('ACT-1', 'run_cmd', 'src/a.py', 'test', 'boom', "
            "'fp1234567890', 'failure', '2026-01-01T00:00:00Z');"
        )
    conn.close()
    (ledger_dir / "executions.jsonl").write_text(
        "\n".join(
            [
                '{"action":"test_failure","failure_signature":"deadbeef","run_id":"r1","error_context":"fail"}',
                '{"action":"test_failure","failure_signature":"deadbeef","run_id":"r2","error_context":"fail"}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    assert promote_pending_candidates(db, str(kb_dir), str(wb_dir), min_trials=2, promote_failure_modes=False) == []
    assert not (kb_dir / "failure_modes").exists()

    promoted = promote_pending_candidates(db, str(kb_dir), str(wb_dir), min_trials=2, promote_failure_modes=True)
    assert {item["kb_id"] for item in promoted} == {"KB-failure-fp123456", "KB-failure-deadbeef"}


def test_stage5_promote_candidates_passes_promote_failure_modes_false_when_supported(tmp_path: Path) -> None:
    db_path = tmp_path / stage5.ACTION_INDEX_REL
    db_path.parent.mkdir(parents=True)
    db_path.write_text("", encoding="utf-8")
    seen_kwargs: list[dict[str, Any]] = []

    def promote_with_flag(**kwargs: Any) -> list[dict[str, Any]]:
        seen_kwargs.append(kwargs)
        return []

    def legacy_promote(index_db: Any, kb_dir: str, wb_dir: str, min_trials: int = 2, dry_run: bool = False) -> list:
        return [{"kb_id": "KB-legacy"}]

    ctx = FlowContext(repo_dir=str(tmp_path), dry_run=True, skip_push=True)
    steps_new = stage5.Stage5Steps(
        calibrate=lambda **_kw: None,
        reconcile=lambda **_kw: {},
        promote=promote_with_flag,
        commit_reconciliation=lambda *_a: None,
        commit_promoted=lambda *_a: None,
        warn_ledger_failure=lambda *_a: None,
    )
    steps_legacy = stage5.Stage5Steps(
        calibrate=lambda **_kw: None,
        reconcile=lambda **_kw: {},
        promote=legacy_promote,
        commit_reconciliation=lambda *_a: None,
        commit_promoted=lambda *_a: None,
        warn_ledger_failure=lambda *_a: None,
    )

    assert stage5._promote_candidates(ctx, steps_new) == []
    assert seen_kwargs[0]["promote_failure_modes"] is False
    assert stage5._promote_candidates(ctx, steps_legacy) == [{"kb_id": "KB-legacy"}]
