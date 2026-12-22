from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

import pytest
from sandbox_executor.calibration import calibration_commit_env
from sandbox_executor.calibration_follow_up_ledger import (
    CarryOverError,
    FollowUpPushError,
    GitRepo,
    appended_content,
    calibration_report_between,
    commit_carry_over,
    follow_up_reusable,
    ledger_family_of,
    missing_rows,
    plan_carry_over,
    push_follow_up,
)

from tests.shallow_wrapper_helpers import checked_git

EXECUTION_BRANCH = "I-1/P-2/E-3/_"
CALIBRATED_BRANCH = "I-1/P-2/E-3/calibrated"
FOLLOW_UP_BRANCH = "I-1/P-2/E-3/follow-up"
REPORT_PATH = "plans/I-1/P-2_calibration.md"
CANONICAL = "holon-knowledge/ledger/executions.jsonl"
PENDING = "holon-knowledge/ledger/pending/executions/I-1.jsonl"
PENDING_PLANS = "holon-knowledge/ledger/pending/plans/I-1.jsonl"


def ledger_row(execution_id: str, status: str = "success") -> str:
    plan_branch = "I-1/P-2/_"
    return json.dumps(
        {"entry_type": "summary", "execution_id": execution_id, "plan_branch": plan_branch, "status": status}
    )


ROW_A, ROW_B, ROW_C = ledger_row("E-a"), ledger_row("E-b"), ledger_row("E-c")
ROW_PENDING, ROW_PENDING_NEW, ROW_PROMOTED = ledger_row("E-p"), ledger_row("E-q"), ledger_row("E-r")
ROW_PLAN = json.dumps({"plan_id": "P-2", "plan_branch": "I-1/P-2/_", "status": "proposed"})


def commit_files(repo: Path, files: dict[str, bytes], message: str) -> str:
    for path, content in files.items():
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    checked_git(repo, "add", "--", *files)
    checked_git(repo, "commit", "-qm", message)
    return checked_git(repo, "rev-parse", "HEAD")


def make_origin_and_clone(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    checked_git(tmp_path, "init", "-q", "--bare", str(origin))
    repo = tmp_path / "work"
    checked_git(tmp_path, "clone", "-q", str(origin), str(repo))
    return repo


def build_calibrated_topology(tmp_path: Path) -> Path:
    repo = make_origin_and_clone(tmp_path)
    commit_files(
        repo,
        {"README.md": b"base\n", CANONICAL: f"{ROW_A}\n{ROW_B}\n".encode(), PENDING: f"{ROW_PENDING}\n".encode()},
        "base",
    )
    checked_git(repo, "push", "-q", "origin", "main")
    checked_git(repo, "checkout", "-q", "-b", EXECUTION_BRANCH)
    commit_files(repo, {"src/feature.py": b"VALUE = 1\n"}, "feature")
    checked_git(repo, "checkout", "-q", "-b", CALIBRATED_BRANCH)
    calibrated = {
        REPORT_PATH: b"# Calibration\n",
        CANONICAL: f"{ROW_A}\n{ROW_B}\n{ROW_C}\n".encode(),
        PENDING: f"{ROW_PENDING}\n{ROW_PROMOTED}\n{ROW_PENDING_NEW}\n".encode(),
        PENDING_PLANS: f"{ROW_PLAN}\n".encode(),
    }
    commit_files(repo, calibrated, "calibration")
    checked_git(repo, "checkout", "-q", "main")
    commit_files(repo, {"src/feature.py": b"VALUE = 1\n"}, "squash merge of the execution")
    commit_files(
        repo, {CANONICAL: f"{ROW_A}\n{ROW_B}\n{ROW_PROMOTED}\n".encode(), "NEWS.md": b"later\n"}, "promote and move on"
    )
    checked_git(repo, "push", "-q", "origin", "main", EXECUTION_BRANCH)
    checked_git(repo, "fetch", "-q", "origin")
    return repo


def blobs(repo: Path, ref: str, *paths: str) -> dict[str, bytes]:
    return {
        path: subprocess.run(["git", "show", f"{ref}:{path}"], cwd=repo, check=True, capture_output=True).stdout
        for path in paths
    }


def test_missing_rows_keeps_calibrated_order_and_skips_known_blank_and_repeated_rows() -> None:
    calibrated_text = f"{ROW_C}\n\n{ROW_A}\n{ROW_B}\n{ROW_C}\n   \n"

    assert missing_rows({ROW_A}, calibrated_text) == [ROW_C, ROW_B]


def test_appended_content_adds_a_newline_before_rows_when_the_base_lacks_one() -> None:
    parent = ROW_A.encode()

    content = appended_content(parent, [ROW_B])

    assert content == f"{ROW_A}\n{ROW_B}\n".encode()
    assert content.startswith(parent)


def test_appended_content_of_an_empty_file_is_the_rows() -> None:
    assert appended_content(b"", [ROW_A, ROW_B]) == f"{ROW_A}\n{ROW_B}\n".encode()


@pytest.mark.parametrize(
    ("path", "family"),
    [
        (CANONICAL, "executions"),
        ("holon-knowledge/ledger/intents.jsonl", "intents"),
        (PENDING, "executions"),
        (PENDING_PLANS, "plans"),
        ("holon-knowledge/ledger/pending/plans/nested/I-1.jsonl", None),
        ("holon-knowledge/ledger/other.jsonl", None),
        ("holon-knowledge/ledger/pending/executions/I-1.md", None),
        (REPORT_PATH, None),
    ],
)
def test_ledger_family_of_maps_canonical_files_and_pending_fragments(path: str, family: str | None) -> None:
    assert ledger_family_of(path) == family


def test_carry_over_appends_only_rows_missing_from_the_ledger_family_on_the_base(tmp_path: Path) -> None:
    repo = build_calibrated_topology(tmp_path)
    repo_git = GitRepo(str(repo))

    carry_over = plan_carry_over(repo_git, "refs/remotes/origin/main", f"refs/heads/{CALIBRATED_BRANCH}", REPORT_PATH)

    assert carry_over.rows_appended == {CANONICAL: 1, PENDING: 1, PENDING_PLANS: 1}
    assert carry_over.ledger_contents[CANONICAL] == f"{ROW_A}\n{ROW_B}\n{ROW_PROMOTED}\n{ROW_C}\n".encode()
    assert carry_over.ledger_contents[PENDING] == f"{ROW_PENDING}\n{ROW_PENDING_NEW}\n".encode()
    assert carry_over.ledger_contents[PENDING_PLANS] == f"{ROW_PLAN}\n".encode()
    assert carry_over.report_missing
    assert not carry_over.is_empty


def test_follow_up_commit_runs_git_under_calibration_identity_and_temp_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = build_calibrated_topology(tmp_path)
    temp_root = tmp_path / "tmp"
    temp_root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp_root))
    repo_git = GitRepo(str(repo))
    head_before, index_before = checked_git(repo, "rev-parse", "HEAD"), (repo / ".git" / "index").read_bytes()
    base_sha = checked_git(repo, "rev-parse", "origin/main")
    carry_over = plan_carry_over(repo_git, "refs/remotes/origin/main", f"refs/heads/{CALIBRATED_BRANCH}", REPORT_PATH)

    commit = commit_carry_over(repo_git, carry_over, base_sha, "chore(calibration): land", FOLLOW_UP_BRANCH)

    identity = calibration_commit_env()
    assert checked_git(repo, "log", "-1", "--format=%an <%ae>|%cn <%ce>", commit) == (
        f"{identity['GIT_AUTHOR_NAME']} <{identity['GIT_AUTHOR_EMAIL']}>|"
        f"{identity['GIT_COMMITTER_NAME']} <{identity['GIT_COMMITTER_EMAIL']}>"
    )
    assert checked_git(repo, "rev-parse", f"{commit}^") == base_sha
    assert checked_git(repo, "rev-parse", f"refs/heads/{FOLLOW_UP_BRANCH}") == commit
    assert checked_git(repo, "log", "-1", "--format=%s", commit) == "chore(calibration): land"
    landed = blobs(repo, commit, CANONICAL, PENDING, "NEWS.md")
    for path, base_content in blobs(repo, "origin/main", CANONICAL, PENDING).items():
        assert landed[path].startswith(base_content)
    assert checked_git(repo, "rev-parse", f"{commit}:{REPORT_PATH}") == checked_git(
        repo, "rev-parse", f"{CALIBRATED_BRANCH}:{REPORT_PATH}"
    )
    assert landed["NEWS.md"] == b"later\n"
    assert checked_git(repo, "rev-parse", "HEAD") == head_before
    assert (repo / ".git" / "index").read_bytes() == index_before
    assert checked_git(repo, "status", "--porcelain") == ""
    assert list(temp_root.iterdir()) == []


def test_rerun_on_the_follow_up_tip_appends_nothing_and_creates_no_commit(tmp_path: Path) -> None:
    repo = build_calibrated_topology(tmp_path)
    repo_git = GitRepo(str(repo))
    calibrated_ref = f"refs/heads/{CALIBRATED_BRANCH}"
    first = plan_carry_over(repo_git, "refs/remotes/origin/main", calibrated_ref, REPORT_PATH)
    tip = commit_carry_over(repo_git, first, checked_git(repo, "rev-parse", "origin/main"), "land", FOLLOW_UP_BRANCH)

    rerun = plan_carry_over(repo_git, f"refs/heads/{FOLLOW_UP_BRANCH}", calibrated_ref, REPORT_PATH)

    assert rerun.is_empty
    assert rerun.rows_appended == {}
    assert commit_carry_over(repo_git, rerun, tip, "land", FOLLOW_UP_BRANCH) == tip
    assert checked_git(repo, "rev-list", "--count", f"origin/main..{FOLLOW_UP_BRANCH}") == "1"


def test_rerun_with_a_regenerated_report_keeps_the_landed_report_and_creates_no_commit(tmp_path: Path) -> None:
    repo = build_calibrated_topology(tmp_path)
    repo_git = GitRepo(str(repo))
    calibrated_ref = f"refs/heads/{CALIBRATED_BRANCH}"
    first = plan_carry_over(repo_git, "refs/remotes/origin/main", calibrated_ref, REPORT_PATH)
    tip = commit_carry_over(repo_git, first, checked_git(repo, "rev-parse", "origin/main"), "land", FOLLOW_UP_BRANCH)
    checked_git(repo, "checkout", "-q", CALIBRATED_BRANCH)
    commit_files(repo, {REPORT_PATH: b"# Calibration\nGenerated: later\n"}, "regenerated report")
    checked_git(repo, "checkout", "-q", "main")

    rerun = plan_carry_over(repo_git, f"refs/heads/{FOLLOW_UP_BRANCH}", calibrated_ref, REPORT_PATH)

    assert rerun.is_empty
    assert commit_carry_over(repo_git, rerun, tip, "land", FOLLOW_UP_BRANCH) == tip
    assert blobs(repo, FOLLOW_UP_BRANCH, REPORT_PATH) == {REPORT_PATH: b"# Calibration\n"}


def test_carry_over_refuses_when_the_report_is_missing_on_the_calibrated_branch(tmp_path: Path) -> None:
    repo = build_calibrated_topology(tmp_path)

    with pytest.raises(CarryOverError, match="missing"):
        plan_carry_over(GitRepo(str(repo)), "refs/remotes/origin/main", f"refs/heads/{CALIBRATED_BRANCH}", "plans/x.md")


def test_report_path_is_the_calibration_report_added_on_the_calibrated_branch(tmp_path: Path) -> None:
    repo = build_calibrated_topology(tmp_path)

    report = calibration_report_between(
        GitRepo(str(repo)), f"refs/heads/{EXECUTION_BRANCH}", f"refs/heads/{CALIBRATED_BRANCH}", "fallback.md"
    )

    assert report == REPORT_PATH


def test_follow_up_is_reusable_only_while_it_carries_the_commands_own_commits(tmp_path: Path) -> None:
    repo = build_calibrated_topology(tmp_path)
    repo_git = GitRepo(str(repo))
    carry_over = plan_carry_over(repo_git, "refs/remotes/origin/main", f"refs/heads/{CALIBRATED_BRANCH}", REPORT_PATH)
    commit_carry_over(repo_git, carry_over, checked_git(repo, "rev-parse", "origin/main"), "land", FOLLOW_UP_BRANCH)
    push_follow_up(repo_git, FOLLOW_UP_BRANCH, ("main", EXECUTION_BRANCH, CALIBRATED_BRANCH))
    checked_git(repo, "fetch", "-q", "origin")
    remote_follow_up = f"refs/remotes/origin/{FOLLOW_UP_BRANCH}"

    assert follow_up_reusable(repo_git, "refs/remotes/origin/main", remote_follow_up)

    checked_git(repo, "checkout", "-q", FOLLOW_UP_BRANCH)
    commit_files(repo, {"src/foreign.py": b"X = 1\n"}, "foreign change")
    checked_git(repo, "push", "-q", "origin", FOLLOW_UP_BRANCH)
    checked_git(repo, "fetch", "-q", "origin")

    assert not follow_up_reusable(repo_git, "refs/remotes/origin/main", remote_follow_up)


@pytest.mark.parametrize("target", ["main", EXECUTION_BRANCH, CALIBRATED_BRANCH, "I-1/P-2/E-3/other"])
def test_push_refuses_any_branch_but_a_follow_up(tmp_path: Path, target: str) -> None:
    calls: list[list[str]] = []

    def record(argv: list[str], **_: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    with pytest.raises(FollowUpPushError):
        push_follow_up(GitRepo(str(tmp_path), run=record), target, (target,))
    assert calls == []
