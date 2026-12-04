import json
from pathlib import Path

import pytest
from sandbox_executor.entrypoint.execution_workspace import resolve_partial_head
from sandbox_executor.git import GitRepository
from sandbox_executor.plan_paths import REFRESH_MERGE_PREFIX, SYNC_MERGE_PREFIX

from tests.repo_templates import copy_template, shared_template
from tests.test_resume_tip import (
    FAILED,
    LEDGER,
    NEW_EXEC,
    PLAN,
    PREFIX,
    _build_resume_repos,
    commit_file,
    git,
    move_main,
    recorded_head,
    resume,
)

SYNC_ROW = json.dumps({"entry_type": "summary", "action": "target_sync", "plan_branch": PLAN}) + "\n"


@pytest.fixture
def host(tmp_path_factory: pytest.TempPathFactory, tmp_path: Path, hermetic_git_config: str) -> Path:
    template = shared_template(tmp_path_factory, "resume-repos-template", _build_resume_repos)[0]
    return copy_template(template, tmp_path) / "host"


def merge_main_into_plan(repo: Path, subject_prefix: str, *, extra: str | None = None) -> str:
    git(repo, "checkout", "-q", PLAN)
    git(repo, "merge", "-q", "--no-ff", "--no-commit", "main")
    with open(repo / LEDGER, "a", encoding="utf-8") as ledger:
        ledger.write(SYNC_ROW)
    if extra:
        (repo / "src/extra.py").write_text(extra, encoding="utf-8")
    git(repo, "add", "-A")
    main_short = git(repo, "rev-parse", "--short=12", "main")
    git(repo, "commit", "-q", "-m", f"{subject_prefix}origin/main at {main_short} (clean)")
    git(repo, "push", "-q", "origin", PLAN)
    git(repo, "checkout", "-q", "main")
    return git(repo, "rev-parse", f"refs/remotes/origin/{PLAN}")


def plan_tip_subject(repo: Path) -> str:
    return git(repo, "log", "-1", "--format=%s", f"refs/remotes/origin/{PLAN}")


def assert_resumed_onto_plan_tip(repo: Path, plan_tip: str) -> None:
    assert resume(repo) == recorded_head(repo)
    git(repo, "merge-base", "--is-ancestor", plan_tip, NEW_EXEC)
    assert "PARTIAL = 2" in (repo / "src/app.py").read_text(encoding="utf-8")
    assert (repo / "docs/main.md").exists()


def test_partial_work_forked_before_a_clean_sync_merge_resumes(host: Path) -> None:
    move_main(host)
    plan_tip = merge_main_into_plan(host, SYNC_MERGE_PREFIX)
    assert plan_tip_subject(host).startswith(SYNC_MERGE_PREFIX)

    assert_resumed_onto_plan_tip(host, plan_tip)


def test_a_sync_merge_that_also_edits_code_is_refused(host: Path) -> None:
    move_main(host)
    plan_tip = merge_main_into_plan(host, SYNC_MERGE_PREFIX, extra="EXTRA = 1\n")

    start = resolve_partial_head(GitRepository(host), FAILED, plan_tip, PREFIX)
    assert start.head is None and "the plan branch changed more than its ledgers" in start.reason


def test_a_refresh_merge_lineage_still_resumes(host: Path) -> None:
    move_main(host)
    plan_tip = merge_main_into_plan(host, REFRESH_MERGE_PREFIX)
    assert plan_tip_subject(host).startswith(REFRESH_MERGE_PREFIX)

    assert_resumed_onto_plan_tip(host, plan_tip)


def test_a_sync_merge_followed_by_a_refresh_merge_resumes(host: Path) -> None:
    move_main(host)
    merge_main_into_plan(host, SYNC_MERGE_PREFIX)
    commit_file(host, "docs/later.md", "merged after the sync\n", "later change")
    git(host, "push", "-q", "origin", "main")
    plan_tip = merge_main_into_plan(host, REFRESH_MERGE_PREFIX)

    assert_resumed_onto_plan_tip(host, plan_tip)
    assert (host / "docs/later.md").exists()
