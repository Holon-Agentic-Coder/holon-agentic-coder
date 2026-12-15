import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow import partial_salvage
from sandbox_executor.flow.partial_salvage import salvage_leftovers

from tests.repo_templates import copy_template, shared_template

PLAN = "I-1-x/P-2-claude-agent-claude-opus-5-5/_"
EXEC_ID = "E-100-claude-agent-claude-opus-5-5"
EXEC_BRANCH = f"I-1-x/P-2-claude-agent-claude-opus-5-5/{EXEC_ID}/_"
LEDGER = "holon-knowledge/ledger/executions.jsonl"


def git(repo: Path, *args: str) -> str:
    res = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return res.stdout.strip()


def commit_all(repo: Path, message: str) -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)


def _build_work(root: Path) -> None:
    origin = root / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    repo = root / "work"
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True, capture_output=True)
    for key, value in (("user.email", "t@holon.com"), ("user.name", "T"), ("commit.gpgsign", "false")):
        git(repo, "config", key, value)
    git(repo, "checkout", "-q", "-b", "main")
    (repo / "src").mkdir()
    (repo / "src" / "resolver.py").write_text("def resolve():\n    return 1\n", encoding="utf-8")
    (repo / "holon-knowledge" / "ledger").mkdir(parents=True)
    (repo / LEDGER).write_text(json.dumps({"entry_type": "summary", "execution_id": "E-1-a"}) + "\n", encoding="utf-8")
    (repo / ".gitignore").write_text("ignored.log\n", encoding="utf-8")
    commit_all(repo, "base")
    git(repo, "push", "-q", "origin", "main")
    git(repo, "checkout", "-q", "-b", PLAN)
    git(repo, "push", "-q", "origin", PLAN)
    git(repo, "checkout", "-q", "-b", EXEC_BRANCH)


@pytest.fixture
def work(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    copy_template(shared_template(tmp_path_factory, "flow-partial-salvage", _build_work)[0], tmp_path)
    return tmp_path / "work"


def context(repo: Path) -> FlowContext:
    return FlowContext(
        repo_dir=str(repo),
        plan_branch=PLAN,
        intent_data={"slug": "x"},
        agent="claude-agent",
        model="claude-opus-5-5",
    )


def prefix() -> str:
    return PLAN.removesuffix("/_")


def test_modified_source_file_is_staged_and_committed(work: Path) -> None:
    (work / "src" / "resolver.py").write_text("def resolve():\n    return 2\n", encoding="utf-8")
    result = salvage_leftovers(context(work), prefix())
    assert result.branch == EXEC_BRANCH
    assert result.files == ["src/resolver.py"]
    assert git(work, "show", "--name-only", "--format=", result.sha) == "src/resolver.py"
    assert git(work, "status", "--porcelain") == ""


def test_ledger_file_change_is_never_staged(work: Path) -> None:
    (work / "src" / "resolver.py").write_text("def resolve():\n    return 3\n", encoding="utf-8")
    (work / LEDGER).write_text('{"engine": true}\n', encoding="utf-8")
    result = salvage_leftovers(context(work), prefix())
    assert git(work, "show", "--name-only", "--format=", result.sha) == "src/resolver.py"
    assert git(work, "status", "--porcelain") == f"M {LEDGER}"


def test_untracked_source_file_is_committed_and_ignored_file_is_not(work: Path) -> None:
    (work / "src" / "extra.py").write_text("EXTRA = 1\n", encoding="utf-8")
    (work / "ignored.log").write_text("noise\n", encoding="utf-8")
    result = salvage_leftovers(context(work), prefix())
    assert git(work, "show", "--name-only", "--format=", result.sha) == "src/extra.py"
    assert (work / "ignored.log").exists()
    assert "ignored.log" not in git(work, "status", "--porcelain")


def test_clean_tree_produces_no_staging_no_commit_and_no_push(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    head = git(work, "rev-parse", "HEAD")
    recorded: list[list[str]] = []
    real_run_git = partial_salvage.run_git

    def spy(argv: list[str], **kwargs: Any) -> Any:
        if argv and argv[0] == "add":
            recorded.append(argv)
        return real_run_git(argv, **kwargs)

    monkeypatch.setattr(partial_salvage, "run_git", spy)
    result = salvage_leftovers(context(work), prefix())
    assert (result.branch, result.sha, result.files) == (None, None, [])
    assert recorded == []
    assert git(work, "rev-parse", "HEAD") == head
    assert git(work, "ls-remote", "origin", EXEC_BRANCH) == ""


def test_staging_argv_never_uses_bulk_staging(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (work / "src" / "resolver.py").write_text("def resolve():\n    return 4\n", encoding="utf-8")
    recorded: list[list[str]] = []
    real_run_git = partial_salvage.run_git

    def spy(argv: list[str], **kwargs: Any) -> Any:
        if argv and argv[0] == "add":
            recorded.append(argv)
        return real_run_git(argv, **kwargs)

    monkeypatch.setattr(partial_salvage, "run_git", spy)
    salvage_leftovers(context(work), prefix())
    assert recorded, "expected an explicit-path staging call"
    for argv in recorded:
        assert "--all" not in argv
        assert "-A" not in argv
        assert "." not in argv
    assert any(":(literal)src/resolver.py" in argv for argv in recorded)