from __future__ import annotations

import dataclasses
import shutil
import subprocess
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint import execution_workspace
from sandbox_executor.entrypoint.execution_workspace import (
    start_branch_from_host_fetch,
    unstage_sidecar_scratch,
    validate_mounted_workspace,
)
from sandbox_executor.entrypoint.review_loop_commit import (
    CommitCallbacks,
    CommitOptions,
    _commit_resolution,
    _stage_and_commit_resolution,
    _worktree_changed_paths,
)
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.partial_salvage import SalvageResult, _commit_leftovers, _status_paths, salvage_leftovers
from sandbox_executor.git import GitRepository
from sandbox_executor.review_report_dispositions import FindingDisposition

from tests.process_helpers import checked_git
from tests.test_review_loop_partial_commit import _commit_shared_pair_and_separate_fix, _init_repo

_PLAN_PREFIX = "I-1-x/P-2-claude-agent-claude-opus-5-5"
_PLAN = f"{_PLAN_PREFIX}/_"
_EXEC_ID = "E-100-claude-agent-claude-opus-5-5"
_EXEC_BRANCH = f"{_PLAN_PREFIX}/{_EXEC_ID}/_"
_PLAN_REF = f"refs/heads/{_PLAN}"
_FAILURE_MODES = "holon-knowledge/kb/failure_modes"
_SEED = f"{_FAILURE_MODES}/KB-failure-seed.json"
_LEFTOVER = f"{_FAILURE_MODES}/KB-failure-0a1b2c3d.json"
_SECOND_LEFTOVER = f"{_FAILURE_MODES}/KB-failure-env-registry-runtime-drift.json"
_LEFTOVER_BYTES = '{"id": "KB-failure-0a1b2c3d"}\n'
_LEDGERS = (
    "holon-knowledge/ledger/intents.jsonl",
    "holon-knowledge/ledger/plans.jsonl",
    "holon-knowledge/ledger/executions.jsonl",
)


def _isolate_git_identity(monkeypatch: pytest.MonkeyPatch, config_dir: Path) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config_dir / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Holon Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@holon.com")


def _write(repo: Path, rel_path: str, text: str = _LEFTOVER_BYTES) -> None:
    path = repo / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _build_template(root: Path, tracked: tuple[str, ...]) -> Path:
    with pytest.MonkeyPatch.context() as mp:
        _isolate_git_identity(mp, root)
        root.mkdir()
        repo = root / "repo"
        for rel_path in ("README.md", "src/app.py", *tracked):
            _write(repo, rel_path, "seed\n")
        checked_git(root, "init", "-q", "-b", "main", str(repo))
        checked_git(repo, "add", "-A")
        checked_git(repo, "commit", "-q", "-m", "seed")
        checked_git(repo, "branch", _PLAN)
        checked_git(repo, "checkout", "-q", "-b", _EXEC_BRANCH)
    return repo


@pytest.fixture(scope="module")
def templates(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("failure-mode-templates")
    return {
        "knowledge": _build_template(root / "knowledge", (_SEED, *_LEDGERS)),
        "bare": _build_template(root / "bare", ()),
    }


@pytest.fixture
def repo(
    templates: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Path:
    _isolate_git_identity(monkeypatch, tmp_path)
    copy = tmp_path / "repo"
    shutil.copytree(templates[getattr(request, "param", "knowledge")], copy, symlinks=True)
    return copy.resolve()


_without_tracked_knowledge = pytest.mark.parametrize("repo", ["bare"], indirect=True)


def _assert_kept_untracked(repo: Path, *rel_paths: str) -> None:
    committed = checked_git(repo, "log", "--all", "--name-only", "--format=").splitlines()
    status = checked_git(repo, "status", "--porcelain", "--untracked-files=all").splitlines()
    for rel_path in rel_paths:
        assert (repo / rel_path).read_text(encoding="utf-8") == _LEFTOVER_BYTES
        assert rel_path not in committed
        assert f"?? {rel_path}" in status


def test_two_untracked_failure_mode_files_are_accepted_and_kept(repo: Path) -> None:
    _write(repo, _LEFTOVER)
    _write(repo, _SECOND_LEFTOVER)

    assert validate_mounted_workspace(GitRepository(repo), str(repo), _PLAN) == checked_git(
        repo, "rev-parse", _PLAN_REF
    )
    _assert_kept_untracked(repo, _LEFTOVER, _SECOND_LEFTOVER)


def test_leftovers_beside_a_plan_directory_and_dirty_engine_ledgers_are_accepted(repo: Path) -> None:
    _write(repo, _LEFTOVER)
    _write(repo, "plans/I-1-x/P-1.md", "aborted plan\n")
    _write(repo, _LEDGERS[0], "seed\nrow\n")
    _write(repo, "holon-knowledge/ledger/pending/intents/I-1-x.jsonl", "row\n")

    assert validate_mounted_workspace(GitRepository(repo), str(repo), _PLAN) == checked_git(
        repo, "rev-parse", _PLAN_REF
    )
    _assert_kept_untracked(repo, _LEFTOVER)


@_without_tracked_knowledge
def test_a_collapsed_untracked_knowledge_directory_of_leftovers_is_accepted(repo: Path) -> None:
    _write(repo, _LEFTOVER)
    _write(repo, _SECOND_LEFTOVER)

    assert checked_git(repo, "status", "--porcelain") == "?? holon-knowledge/"
    assert validate_mounted_workspace(GitRepository(repo), str(repo), _PLAN) == checked_git(
        repo, "rev-parse", _PLAN_REF
    )
    _assert_kept_untracked(repo, _LEFTOVER, _SECOND_LEFTOVER)


def test_the_next_child_branch_keeps_the_leftovers(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(repo, _LEFTOVER)
    monkeypatch.setattr(execution_workspace, "SANDBOX_WORKSPACE_MOUNT", str(repo))
    monkeypatch.setenv("HOLON_TARGET_WORKTREE", str(repo))

    start_branch_from_host_fetch(GitRepository(repo), str(repo), _PLAN, f"{_PLAN_PREFIX}/P-3-next/_")

    assert checked_git(repo, "symbolic-ref", "--short", "HEAD") == f"{_PLAN_PREFIX}/P-3-next/_"
    _assert_kept_untracked(repo, _LEFTOVER)


def test_the_executor_bulk_add_leaves_leftovers_out_of_the_commit(repo: Path) -> None:
    _write(repo, _LEFTOVER)
    _write(repo, "src/new_module.py", "value = 1\n")
    _write(repo, _SEED, "edited seed\n")
    git_repo = GitRepository(repo)

    git_repo.add(all_files=True)
    assert unstage_sidecar_scratch(git_repo) == []
    checked_git(repo, "commit", "-q", "-m", "execute: work")

    committed = checked_git(repo, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert sorted(committed) == sorted(["src/new_module.py", _SEED])
    _assert_kept_untracked(repo, _LEFTOVER)


def test_a_leftover_beside_a_deleted_identical_failure_mode_file_is_not_staged_as_a_rename(repo: Path) -> None:
    _write(repo, _SEED)
    checked_git(repo, "commit", "-q", "-am", "seed leftover bytes")
    renamed = f"{_FAILURE_MODES}/KB-failure-renamed.json"
    (repo / _SEED).unlink()
    _write(repo, renamed)
    git_repo = GitRepository(repo)

    git_repo.add(all_files=True)
    unstage_sidecar_scratch(git_repo)

    assert checked_git(repo, "diff", "--cached", "--name-status", "--no-renames").splitlines() == [f"D\t{_SEED}"]
    checked_git(repo, "commit", "-q", "-m", "execute: work")
    _assert_kept_untracked(repo, renamed)


def test_a_salvage_of_only_leftovers_commits_nothing_and_does_not_refuse(repo: Path) -> None:
    checked_git(repo, "checkout", "-q", _PLAN)
    _write(repo, _LEFTOVER)
    head = checked_git(repo, "rev-parse", "HEAD")
    context = FlowContext(
        repo_dir=str(repo), plan_branch=_PLAN, intent_data={"slug": "x"}, agent="claude-agent", model="claude-opus-5-5"
    )

    assert _status_paths(str(repo)) == ([], [])
    assert salvage_leftovers(context, _PLAN_PREFIX) == SalvageResult()
    assert checked_git(repo, "rev-parse", "HEAD") == head
    _assert_kept_untracked(repo, _LEFTOVER)


def test_a_mixed_salvage_commits_the_real_work_only(repo: Path) -> None:
    _write(repo, _LEFTOVER)
    _write(repo, "src/new_module.py", "value = 1\n")

    paths = _status_paths(str(repo), _EXEC_ID)
    assert paths == (["src/new_module.py"], [])
    sha = _commit_leftovers(str(repo), _PLAN, _EXEC_ID, paths)

    assert checked_git(repo, "show", "--name-only", "--format=", sha).splitlines() == ["src/new_module.py"]
    _assert_kept_untracked(repo, _LEFTOVER)


def _resolver_callbacks() -> CommitCallbacks:
    return CommitCallbacks(
        run_cmd=partial(subprocess.run, text=True, capture_output=True),
        verify_before_push=lambda _r, _i: (True, True, None),
        checked=lambda cmd, cwd, _stage: subprocess.run(cmd, cwd=cwd, check=True, text=True, capture_output=True),
        restore_budget_config=lambda _r, _i: None,
        log_stderr=lambda _m: None,
    )


def _resolver_commit(repo: Path) -> str:
    applied = FindingDisposition(
        id="F1", severity="important", path="src/app.py", line=1, summary="fix", disposition="applied"
    )
    _, new_head, error = _stage_and_commit_resolution(
        str(repo), _EXEC_BRANCH, 1, (applied,), callbacks=_resolver_callbacks()
    )
    assert error is None
    return checked_git(repo, "show", "--name-only", "--format=", new_head or "HEAD")


def test_the_resolver_commit_leaves_leftovers_out(repo: Path) -> None:
    _write(repo, _LEFTOVER)
    _write(repo, "src/app.py", "fixed\n")

    assert _resolver_commit(repo).splitlines() == ["src/app.py"]
    _assert_kept_untracked(repo, _LEFTOVER)
    assert _worktree_changed_paths(str(repo), callbacks=_resolver_callbacks()) == []


def test_the_resolver_commits_a_tracked_failure_mode_edit(repo: Path) -> None:
    _write(repo, _LEFTOVER)
    _write(repo, _SEED, "edited\n")
    _write(repo, f"{_FAILURE_MODES}/KB-failure-x.json.bak")

    changed = _worktree_changed_paths(str(repo), callbacks=_resolver_callbacks())

    assert sorted(changed or []) == [_SEED, f"{_FAILURE_MODES}/KB-failure-x.json.bak"]
    assert sorted(_resolver_commit(repo).splitlines()) == [_SEED, f"{_FAILURE_MODES}/KB-failure-x.json.bak"]
    _assert_kept_untracked(repo, _LEFTOVER)


def test_the_resolver_commit_stages_nothing_when_its_git_status_fails(repo: Path) -> None:
    _write(repo, _LEFTOVER)
    _write(repo, "src/app.py", "fixed\n")
    head = checked_git(repo, "rev-parse", "HEAD")
    recorded: list[list[str]] = []
    run_real = partial(subprocess.run, text=True, capture_output=True)

    def run_with_failing_status(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded.append(cmd)
        if cmd[:2] == ["git", "status"]:
            return subprocess.CompletedProcess(cmd, 128, "", "fatal: boom")
        return run_real(cmd, **kwargs)

    callbacks = dataclasses.replace(_resolver_callbacks(), run_cmd=run_with_failing_status)
    applied = FindingDisposition(
        id="F1", severity="important", path="src/app.py", line=1, summary="fix", disposition="applied"
    )

    _, new_head, error = _stage_and_commit_resolution(str(repo), _EXEC_BRANCH, 1, (applied,), callbacks=callbacks)

    assert new_head is None
    assert error is not None and "status failed" in error and "fatal: boom" in error
    assert not [cmd for cmd in recorded if cmd[:2] in (["git", "add"], ["git", "commit"])]
    assert checked_git(repo, "rev-parse", "HEAD") == head
    assert checked_git(repo, "diff", "--cached", "--name-only") == ""
    _assert_kept_untracked(repo, _LEFTOVER)


def _stage_tracked(repo: Path) -> None:
    _write(repo, _SEED, "edited\n")
    checked_git(repo, "add", _SEED)


def _untracked(rel_path: str) -> Any:
    return lambda repo: _write(repo, rel_path)


def _leftover_beside(rel_path: str) -> Any:
    def write_both(repo: Path) -> None:
        _write(repo, _LEFTOVER)
        _write(repo, rel_path)

    return write_both


@pytest.mark.parametrize(
    "make_dirty",
    [
        lambda repo: _write(repo, _SEED, "edited\n"),
        _stage_tracked,
        lambda repo: (repo / _SEED).unlink(),
        lambda repo: checked_git(repo, "mv", _SEED, f"{_FAILURE_MODES}/KB-failure-renamed.json"),
        _untracked("KB-failure-x.json"),
        _untracked("holon-knowledge/kb/patterns/KB-failure-x.json"),
        _untracked(f"{_FAILURE_MODES}/notes.txt"),
        _untracked(f"{_FAILURE_MODES}/sub/KB-failure-x.json"),
        _untracked(f"{_FAILURE_MODES}/KB-failure-x.json.bak"),
        _untracked("src.py"),
        _leftover_beside("src.py"),
    ],
    ids=[
        "tracked-modified",
        "tracked-staged",
        "tracked-deleted",
        "tracked-renamed",
        "same-name-at-root",
        "same-name-in-patterns",
        "other-name-in-failure-modes",
        "subdirectory-in-failure-modes",
        "backup-suffix",
        "untracked-source",
        "foreign-file-beside-leftover",
    ],
)
def test_every_other_uncommitted_change_is_refused(repo: Path, make_dirty: Any) -> None:
    make_dirty(repo)

    with pytest.raises(RuntimeError, match="uncommitted changes"):
        validate_mounted_workspace(GitRepository(repo), str(repo), _PLAN)


@_without_tracked_knowledge
def test_a_foreign_file_inside_a_collapsed_knowledge_directory_is_refused(repo: Path) -> None:
    _write(repo, _LEFTOVER)
    _write(repo, "holon-knowledge/other.txt")

    with pytest.raises(RuntimeError, match="uncommitted changes"):
        validate_mounted_workspace(GitRepository(repo), str(repo), _PLAN)


def test_mixed_applied_and_open_on_one_file_commits_only_the_committed_applied_part(repo: Path) -> None:
    base_head = checked_git(repo, "rev-parse", "HEAD")
    _write(repo, "src/app.py", "committed_applied = True\n")
    checked_git(repo, "add", "src/app.py")
    checked_git(repo, "commit", "-q", "-m", "resolver applied fix")
    _write(repo, "src/app.py", "committed_applied = True\nuncommitted_half_edit = True\n")

    dispositions = (
        FindingDisposition(
            id="FIND-APPLIED", severity="important", path="src/app.py", line=1, summary="first", disposition="applied"
        ),
        FindingDisposition(
            id="FIND-OPEN", severity="important", path="src/app.py", line=2, summary="second", disposition="open"
        ),
    )
    updated, new_head, lint_ok, tests_ok, err = _commit_resolution(
        str(repo),
        _EXEC_BRANCH,
        1,
        dispositions,
        CommitOptions(pre_resolver_head=base_head),
        callbacks=_resolver_callbacks(),
    )

    assert err is None and lint_ok is True and tests_ok is True
    assert new_head != base_head
    assert checked_git(repo, "show", f"{new_head}:src/app.py", strip=False) == "committed_applied = True\n"
    msg = checked_git(repo, "log", "-1", "--format=%B", new_head)
    assert "FIND-APPLIED" in msg and "FIND-OPEN" not in msg
    by_id = {item.id: item for item in updated}
    assert by_id["FIND-APPLIED"].disposition == "applied" and by_id["FIND-APPLIED"].commit_sha == new_head
    assert by_id["FIND-OPEN"].disposition == "open" and by_id["FIND-OPEN"].commit_sha is None


def test_mixed_uncommitted_applied_and_open_on_one_file_commits_nothing_and_reports_both_open(repo: Path) -> None:
    base_head = checked_git(repo, "rev-parse", "HEAD")
    _write(repo, "src/app.py", "uncommitted_mixed_half_edit = True\n")
    dispositions = (
        FindingDisposition(
            id="FIND-APPLIED", severity="important", path="src/app.py", line=1, summary="first", disposition="applied"
        ),
        FindingDisposition(
            id="FIND-OPEN", severity="important", path="src/app.py", line=2, summary="second", disposition="open"
        ),
    )

    updated, head, _lint_ok, _tests_ok, err = _commit_resolution(
        str(repo),
        _EXEC_BRANCH,
        1,
        dispositions,
        CommitOptions(pre_resolver_head=base_head),
        callbacks=_resolver_callbacks(),
    )

    assert err is None
    assert head == base_head
    assert checked_git(repo, "rev-parse", "HEAD") == base_head
    assert checked_git(repo, "status", "--porcelain") == ""
    assert (repo / "src/app.py").read_text(encoding="utf-8") == "seed\n"
    assert all(item.disposition == "open" and item.commit_sha is None for item in updated)
    applied_downgraded = next(item for item in updated if item.id == "FIND-APPLIED")
    assert "src/app.py" in (applied_downgraded.evidence or "")


def _repo_with_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str | None]) -> tuple[Path, str]:
    repo, _seed = _init_repo(tmp_path, monkeypatch)
    _write_files(repo, files)
    checked_git(repo, "add", "-A")
    checked_git(repo, "commit", "-q", "-m", "files")
    return repo, checked_git(repo, "rev-parse", "HEAD")


def _write_files(repo: Path, files: dict[str, str | None]) -> None:
    for path, text in files.items():
        if text is None:
            (repo / path).unlink()
        else:
            (repo / path).write_text(text, encoding="utf-8")


_REEXPORTS = "from pkg.left import Left\nfrom pkg.right import Right\n"
_MINIFIED = '{"name":"widget","version":"1.0","colour":"red","size":"large","owner":"team"}'


@pytest.mark.parametrize(
    ("seed", "edits", "shared"),
    [
        ({"src/m.py": _REEXPORTS}, {"src/m.py": None, "src/new.py": _REEXPORTS}, "src/new.py"),
        ({"src/m.py": "import os\n"}, {"src/m.py": None, "src/new.py": "import os\nhalf = True\n"}, "src/new.py"),
        ({"src/m.py": _REEXPORTS}, {"src/m.py": None, "src/a.py": f"{_REEXPORTS}a = 1\n"}, "src/a.py"),
        (
            {"src/m.py": f"{_REEXPORTS}__all__ = ['Left', 'Right']\n"},
            {
                "src/m.py": "from pkg.left import Left\n__all__ = ['Left']\n",
                "src/a.py": "from pkg.right import Right\na = 1\n",
            },
            "src/a.py",
        ),
        (
            {"src/m.py": "from pkg import (\n    Left,  # noqa: F401\n    Right,\n)\n"},
            {"src/m.py": "from pkg import Left\n", "src/a.py": "from pkg import Right\na = 1\n"},
            "src/a.py",
        ),
        ({"src/m.py": ""}, {"src/m.py": None, "src/new.py": ""}, "src/new.py"),
        (
            {"src/m.json": _MINIFIED},
            {"src/m.json": None, "src/new.json": _MINIFIED.replace("red", "blue")},
            "src/new.json",
        ),
        (
            {
                "src/m.py": "class Box:\n    def size(self):\n        return 1\n"
                "\n    def name(self):\n        return 2\n"
            },
            {
                "src/m.py": "class Box:\n    def size(self):\n        return 1\n",
                "src/a.py": "a = 1\n\n\nclass Half:\n    def name(self):\n        return 2\n",
            },
            "src/a.py",
        ),
        (
            {"src/m.py": "m = 1\nLIMIT = 5\n", "src/n.py": "n = 1\nLIMIT = 5\n"},
            {"src/m.py": "m = 1\n", "src/n.py": "n = 1\n", "src/a.py": "a = 1\nLIMIT = 5\n"},
            "src/a.py",
        ),
    ],
    ids=[
        "import_only_rename",
        "import_only_rename_with_edit",
        "import_only_merge",
        "reexport_into_tracked",
        "regrouped_reexport",
        "empty_rename",
        "one_line_rename_with_edit",
        "small_method",
        "one_constant_out_of_two_files",
    ],
)
def test_multi_file_resolver_stops_when_a_move_leaves_no_ordinary_equal_block(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    seed: dict[str, str | None],
    edits: dict[str, str | None],
    shared: str,
) -> None:
    repo, base = _repo_with_files(tmp_path, monkeypatch, seed)
    _write_files(repo, edits)

    _by_id, head, err = _commit_shared_pair_and_separate_fix(repo, base, shared, next(iter(seed)))

    assert err is not None and all(f"{source} -> {shared}" in err for source in seed)
    assert head == base == checked_git(repo, "rev-parse", "HEAD")
    assert (repo / shared).read_text(encoding="utf-8") == edits[shared]


@pytest.mark.parametrize(
    ("before", "after", "half"),
    [
        (
            "def first(value):\n    result = value\n    return result\n",
            "def first(value):\n    result = value\n    return result + 1\n",
            "a = 1\n\n\ndef half():\n    result = a\n    return result\n",
        ),
        (
            "import os\nimport shared_tools\n\nm = 1\n",
            "m = 1\n",
            "import os\nimport shared_tools\n\na = 1\n",
        ),
        ("LIMIT = 5\n", "LIMIT = 6\n", "a = 1\nLIMIT = 5\n"),
        (
            "def main() -> None:\n    first()\n",
            "def main() -> int:\n    return first()\n",
            "a = 1\n\n\ndef main() -> None:\n    a.half()\n",
        ),
        ("m = 1\nlogger = make_logger(__name__)\n", "m = 1\n", "a = 1\nlogger = make_logger(__name__)\n"),
    ],
    ids=["generic_return", "unused_imports", "changed_constant", "changed_signature", "line_kept_by_other_files"],
)
def test_multi_file_resolver_lands_a_separate_fix_that_shares_one_common_line_with_the_discarded_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before: str, after: str, half: str
) -> None:
    untouched = "import shared_tools\n\nlogger = make_logger(__name__)\n"
    repo, base = _repo_with_files(tmp_path, monkeypatch, {"src/m.py": before, "src/untouched.py": untouched})
    _write_files(repo, {"src/m.py": after, "src/a.py": half})

    by_id, head, err = _commit_shared_pair_and_separate_fix(repo, base, "src/a.py", "src/m.py")

    assert err is None
    assert checked_git(repo, "diff", "--name-only", base, head) == "src/m.py"
    assert checked_git(repo, "show", f"{head}:src/m.py", strip=False) == after
    assert (repo / "src" / "a.py").read_text(encoding="utf-8") == "a = 1\n"
    assert by_id["FIND-3"].commit_sha == head and by_id["FIND-1"].disposition == "open"
