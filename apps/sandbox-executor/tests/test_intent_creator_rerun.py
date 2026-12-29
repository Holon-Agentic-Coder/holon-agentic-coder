from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest
from sandbox_executor.entrypoint import execution_workspace, intent_creator
from sandbox_executor.intent_assumption_rules import default_assumptions_fields

from tests.flow.helpers import _git
from tests.git_global_isolation import isolate_git_global_config

PENDING_INTENTS_REL = "holon-knowledge/ledger/pending/intents"


def _commit_all(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message)


@pytest.fixture
def mounted_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "repo"
    _git(tmp_path, "init", "-q", "-b", "main", str(repo))
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    _commit_all(repo, "seed")
    _git(repo, "update-ref", "refs/remotes/origin/main", "main")
    isolate_git_global_config(monkeypatch, tmp_path / "git-global")
    monkeypatch.setattr(execution_workspace, "SANDBOX_WORKSPACE_MOUNT", str(repo))
    monkeypatch.setenv("HOLON_TARGET_WORKTREE", str(repo))
    monkeypatch.setattr(intent_creator, "_INTENT_JSON_PATH", str(tmp_path / "intent.json"))
    return repo


def _request_intent(tmp_path: Path, branch: str, id_key: str = "branch") -> None:
    payload = {
        **default_assumptions_fields(),
        "slug": branch.rsplit("-", 1)[-1],
        "goal": "g",
        "description": "d",
        id_key: branch,
        "target_branch": "main",
    }
    (tmp_path / "intent.json").write_text(json.dumps(payload), encoding="utf-8")


def _committed_rows(repo: Path, fragment_rel: str) -> list[dict[str, object]]:
    return [json.loads(line) for line in _git(repo, "show", f"HEAD:{fragment_rel}").splitlines()]


def _row_line(branch: str, created_at: str) -> str:
    return json.dumps({"branch": branch, "status": "proposed", "created_at": created_at}) + "\n"


@pytest.mark.parametrize("id_key", ["branch", "intent_id"])
def test_a_rerun_after_an_interrupted_commit_records_the_intent_once(
    mounted_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, id_key: str
) -> None:
    branch = "I-200-rerun"
    fragment_rel = f"{PENDING_INTENTS_REL}/{branch}.jsonl"
    _request_intent(tmp_path, branch, id_key)
    real_start = intent_creator.start_branch_from_host_fetch

    # why: a stale index.lock right after the checkout is how the observed run failed between its append and commit
    def start_then_lock_index(*args: object) -> None:
        real_start(*args)  # type: ignore[arg-type]
        (mounted_repo / ".git" / "index.lock").touch()

    monkeypatch.setattr(intent_creator, "start_branch_from_host_fetch", start_then_lock_index)
    with pytest.raises(SystemExit) as interrupted:
        intent_creator.main()
    assert interrupted.value.code == 128
    assert len((mounted_repo / fragment_rel).read_text(encoding="utf-8").splitlines()) == 1

    (mounted_repo / ".git" / "index.lock").unlink()
    monkeypatch.setattr(intent_creator, "start_branch_from_host_fetch", real_start)
    intent_creator.main()

    rows = _committed_rows(mounted_repo, fragment_rel)
    assert [row["branch"] for row in rows] == [branch]
    assert _git(mounted_repo, "status", "--porcelain") == ""


def test_a_rerun_keeps_the_committed_parent_and_an_uncommitted_sibling_row(mounted_repo: Path, tmp_path: Path) -> None:
    fragment_rel = f"{PENDING_INTENTS_REL}/I-100-root.jsonl"
    fragment = mounted_repo / fragment_rel
    fragment.parent.mkdir(parents=True)
    parent_line = _row_line("I-100-root", "2026-01-01T00:00:00.000Z")
    fragment.write_text(parent_line, encoding="utf-8")
    _commit_all(mounted_repo, "intent: parent")
    _git(mounted_repo, "update-ref", "refs/remotes/origin/main", "main")
    child = "I-100-root--1-child"
    leftover_child_line = _row_line(child, "2026-01-01T00:01:00.000Z")
    sibling_line = _row_line("I-100-root--2-sibling", "2026-01-01T00:02:00.000Z")
    with fragment.open("a", encoding="utf-8") as f:
        f.write(leftover_child_line + sibling_line)
    _request_intent(tmp_path, child)

    intent_creator.main()

    committed = _git(mounted_repo, "show", f"HEAD:{fragment_rel}") + "\n"
    assert committed.startswith(parent_line + sibling_line)
    child_rows = [row for row in _committed_rows(mounted_repo, fragment_rel) if row["branch"] == child]
    assert len(child_rows) == 1
    assert child_rows[0]["created_at"] != "2026-01-01T00:01:00.000Z"
    assert len(committed.splitlines()) == 3
    assert _git(mounted_repo, "status", "--porcelain") == ""


def test_a_rerun_keeps_rows_of_a_fragment_whose_committed_rows_were_edited(mounted_repo: Path, tmp_path: Path) -> None:
    fragment_rel = f"{PENDING_INTENTS_REL}/I-300-root.jsonl"
    fragment = mounted_repo / fragment_rel
    fragment.parent.mkdir(parents=True)
    fragment.write_text(_row_line("I-300-root", "2026-01-01T00:00:00.000Z"), encoding="utf-8")
    _commit_all(mounted_repo, "intent: parent")
    _git(mounted_repo, "update-ref", "refs/remotes/origin/main", "main")
    child = "I-300-root--1-child"
    edited_parent_line = _row_line("I-300-root", "2026-01-01T00:00:00.000Z").replace("proposed", "accepted")
    before_append = edited_parent_line + _row_line(child, "2026-01-01T00:01:00.000Z")
    fragment.write_text(before_append, encoding="utf-8")
    _request_intent(tmp_path, child)

    intent_creator.main()

    committed = _git(mounted_repo, "show", f"HEAD:{fragment_rel}") + "\n"
    assert committed.startswith(before_append)
    child_rows = [row for row in _committed_rows(mounted_repo, fragment_rel) if row["branch"] == child]
    assert len(child_rows) == 2


def _new_shape_row_line(branch: str, created_at: str) -> str:
    row = {"branch": branch, "intent_id": branch, "intent_branch": f"{branch}/_"}
    return json.dumps({**row, "status": "proposed", "created_at": created_at}) + "\n"


@pytest.mark.parametrize("leftover_line_of", [_row_line, _new_shape_row_line])
@pytest.mark.parametrize("id_key", ["branch", "intent_id"])
def test_a_rerun_drops_a_leftover_row_of_either_shape_and_never_rewrites_committed_rows(
    mounted_repo: Path, tmp_path: Path, leftover_line_of: Callable[[str, str], str], id_key: str
) -> None:
    fragment_rel = f"{PENDING_INTENTS_REL}/I-400-root.jsonl"
    fragment = mounted_repo / fragment_rel
    fragment.parent.mkdir(parents=True)
    committed_rows = _row_line("I-400-root", "2026-01-01T00:00:00.000Z") + _new_shape_row_line(
        "I-400-root--2-sibling", "2026-01-01T00:00:30.000Z"
    )
    fragment.write_bytes(committed_rows.encode("utf-8"))
    _commit_all(mounted_repo, "intent: parent and sibling")
    _git(mounted_repo, "update-ref", "refs/remotes/origin/main", "main")
    child = "I-400-root--1-child"
    with fragment.open("a", encoding="utf-8", newline="") as f:
        f.write(leftover_line_of(child, "2026-01-01T00:01:00.000Z"))
    _request_intent(tmp_path, child, id_key)

    intent_creator.main()

    after_run = fragment.read_bytes()
    assert after_run.startswith(committed_rows.encode("utf-8"))
    child_rows = [row for row in _committed_rows(mounted_repo, fragment_rel) if row["branch"] == child]
    assert len(child_rows) == 1 and len(after_run.splitlines()) == 3
    assert child_rows[0]["created_at"] != "2026-01-01T00:01:00.000Z"
    assert (child_rows[0]["intent_id"], child_rows[0]["intent_branch"]) == (child, f"{child}/_")
    assert _git(mounted_repo, "status", "--porcelain") == ""
