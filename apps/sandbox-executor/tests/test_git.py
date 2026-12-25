import ast
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from sandbox_executor.git import (
    INDEX_REFRESH_TIMEOUT_SECONDS,
    GitRepository,
    branch_exists,
    changed_paths,
    empty_diff_summary,
    get_diff_numstat,
    has_effective_diff,
    net_changed_paths,
    resolve_ref,
    run_git,
)


def test_run_git_success() -> None:
    res = run_git(["rev-parse", "--is-inside-work-tree"], check=True)
    assert res.returncode == 0
    assert res.stdout.strip() == "true"


def test_run_git_failure_raises() -> None:
    with pytest.raises(RuntimeError) as exc_info:
        run_git(["rev-parse", "--verify", "refs/heads/nonexistent_test_branch_12345"], check=True)
    assert "Git command failed with exit code" in str(exc_info.value)
    assert "nonexistent_test_branch_12345" in str(exc_info.value)


def test_run_git_failure_no_check() -> None:
    res = run_git(["rev-parse", "--verify", "refs/heads/nonexistent_test_branch_12345"], check=False)
    assert res.returncode != 0


def test_run_git_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def raise_timeout(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=["git", "status"], timeout=0.1)

    monkeypatch.setattr(subprocess, "run", raise_timeout)
    with pytest.raises(TimeoutError) as exc_info:
        run_git(["status"], timeout=1)
    assert "Git command timed out" in str(exc_info.value)


def test_run_git_status_timeout_names_applied_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def raise_timeout(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=["git", "status"], timeout=INDEX_REFRESH_TIMEOUT_SECONDS)

    monkeypatch.setattr(subprocess, "run", raise_timeout)
    with pytest.raises(TimeoutError) as exc_info:
        run_git(["status"], timeout=1)
    assert f"after {INDEX_REFRESH_TIMEOUT_SECONDS}s" in str(exc_info.value)


def test_run_git_status_outlasts_caller_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_git = shutil.which("git")
    assert real_git is not None
    shim_dir = tmp_path / "shim"
    shim_dir.mkdir()
    shim = shim_dir / "git"
    shim.write_text(
        f'#!/bin/sh\nif [ "$1" = "status" ]; then sleep 2; fi\nexec "{real_git}" "$@"\n',
        encoding="utf-8",
    )
    shim.chmod(0o755)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run([real_git, "init", "-q"], cwd=repo, check=True)
    monkeypatch.setenv("PATH", f"{shim_dir}{os.pathsep}{os.environ['PATH']}")

    res = run_git(["status", "--porcelain"], cwd=str(repo), timeout=1)

    assert res.returncode == 0


@pytest.mark.parametrize(
    ("args", "given_timeout", "applied_timeout"),
    [
        (["status", "--porcelain"], 60, INDEX_REFRESH_TIMEOUT_SECONDS),
        (["status", "--porcelain"], 900, 900),
        (["status"], None, None),
        (["rev-parse", "HEAD"], 60, 60),
        (["diff"], 10, 10),
    ],
)
def test_run_git_timeout_floor_applies_only_to_status(
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
    given_timeout: int | None,
    applied_timeout: int | None,
) -> None:
    recorded_timeouts: list[object] = []

    def record_timeout(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        recorded_timeouts.append(kwargs["timeout"])
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", record_timeout)
    run_git(args, timeout=given_timeout)
    assert recorded_timeouts == [applied_timeout]


def test_resolve_ref_head_and_missing_refs() -> None:
    head_sha = resolve_ref(".", "HEAD")
    assert head_sha is not None
    assert len(head_sha) == 40
    assert all(c in "0123456789abcdefABCDEF" for c in head_sha)

    assert resolve_ref(".", "") is None
    assert resolve_ref(".", "invalid_ref_that_does_not_exist_98765") is None


def test_branch_exists() -> None:
    assert not branch_exists(".", "branch_never_created_987654321")

    has_main = branch_exists(".", "main") or branch_exists(".", "HEAD")
    assert has_main is True


def test_get_diff_numstat_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_stdout = "10\t5\tfile1.py\n-\t-\tbinary.png\n2\t0\tdocs/README.md\n"
    monkeypatch.setattr(
        "sandbox_executor.git_repository.run_git",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(["git"], 0, stdout=mock_stdout, stderr=""),
    )
    numstats = get_diff_numstat(".", "base", "head")

    assert len(numstats) == 3
    assert numstats[0] == (10, 5, "file1.py")
    assert numstats[1] == (-1, -1, "binary.png")
    assert numstats[2] == (2, 0, "docs/README.md")


def test_get_diff_numstat_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "sandbox_executor.git_repository.run_git",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(["git"], 1, stdout="", stderr="fatal: bad revision"),
    )
    numstats = get_diff_numstat(".", "bad_base", "bad_head")
    assert numstats == []


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)
    return res.stdout.strip()


def _write(repo: Path, rel: str, content: str) -> None:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


@pytest.fixture
def plan_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "plan")
    _git(repo, "config", "user.email", "test@holon.com")
    _git(repo, "config", "user.name", "Holon Test")
    _write(repo, "holon-knowledge/ledger/executions.jsonl", "")
    _write(repo, "plans/P-1.md", "# Plan\n")
    _write(repo, "src/app.py", "print('hi')\n")
    _git(repo, "add", "holon-knowledge/ledger/executions.jsonl", "plans/P-1.md", "src/app.py")
    _git(repo, "commit", "-qm", "plan")
    _git(repo, "checkout", "-q", "-b", "exec")
    return repo


def _commit_all(repo: Path, msg: str = "exec") -> None:
    listing = _git(repo, "ls-files", "-z", "--modified", "--deleted", "--others", "--exclude-standard")
    changed_paths = sorted({path for path in listing.split("\0") if path})
    if changed_paths:
        _git(repo, "add", "--", *changed_paths)
    _git(repo, "commit", "-qm", msg)


def test_changed_paths_with_head_ends_both_git_calls_with_a_terminator() -> None:
    recorded: list[list[str]] = []

    def recorder(args: list[str]) -> str:
        recorded.append(args)
        return ""

    changed_paths(".", "plan", "exec", git_runner=recorder)

    assert recorded == [
        ["diff", "--name-only", "--no-renames", "-z", "plan...exec", "--"],
        ["log", "--first-parent", "--no-merges", "--name-only", "--no-renames", "-z", "--format=", "plan..exec", "--"],
    ]


def test_changed_paths_working_tree_arguments_are_unchanged() -> None:
    recorded: list[list[str]] = []

    def recorder(args: list[str]) -> str:
        recorded.append(args)
        return ""

    changed_paths(".", "base", git_runner=recorder)

    assert recorded == [
        ["diff", "--name-only", "--no-renames", "-z", "base", "--"],
        ["ls-files", "--others", "--exclude-standard", "-z"],
    ]


def test_net_changed_paths_ends_the_diff_with_a_terminator() -> None:
    recorded: list[list[str]] = []

    def recorder(args: list[str]) -> str:
        recorded.append(args)
        return ""

    net_changed_paths(".", "plan", "exec", git_runner=recorder)

    assert recorded == [["diff", "--name-only", "--no-renames", "-z", "plan", "exec", "--"]]


def test_get_diff_numstat_ends_the_diff_with_a_terminator(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: list[list[str]] = []

    def recorder(*args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        recorded.append(list(args[0]))
        return subprocess.CompletedProcess(args[0], 0, stdout="", stderr="")

    monkeypatch.setattr("sandbox_executor.git_repository.run_git", recorder)
    get_diff_numstat(".", "base", "head")

    assert recorded == [["diff", "--numstat", "base", "head", "--"]]


def test_a_file_named_like_the_head_ref_does_not_make_the_diff_ambiguous(plan_repo: Path) -> None:
    net_without_file = net_changed_paths(str(plan_repo), "plan", "exec")
    changed_without_file = changed_paths(str(plan_repo), "plan", "exec")

    _write(plan_repo, "exec", "")

    assert net_changed_paths(str(plan_repo), "plan", "exec") == net_without_file
    assert changed_paths(str(plan_repo), "plan", "exec") == changed_without_file


@pytest.mark.parametrize("ref", ["--help", "-x", "--git-dir=/tmp"])
def test_resolve_ref_refuses_option_like_refs_without_running_git(monkeypatch: pytest.MonkeyPatch, ref: str) -> None:
    def forbid_git(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("run_git must not run for option-like refs")

    monkeypatch.setattr("sandbox_executor.git_repository.run_git", forbid_git)

    assert resolve_ref(".", ref) is None
    assert branch_exists(".", ref, check_remote=False) is False


def test_resolve_ref_still_resolves_refs_with_inner_dash_segments(plan_repo: Path) -> None:
    _git(plan_repo, "branch", "feature/-odd")

    expected = _git(plan_repo, "rev-parse", "--verify", "feature/-odd")

    assert resolve_ref(str(plan_repo), "feature/-odd") == expected
    assert branch_exists(str(plan_repo), "feature/-odd", check_remote=False) is True


def test_has_effective_diff_ledger_only_is_empty(plan_repo: Path) -> None:
    _write(plan_repo, "holon-knowledge/ledger/executions.jsonl", '{"status": "success"}\n')
    _commit_all(plan_repo)
    assert changed_paths(str(plan_repo), "plan", "exec") == []
    assert has_effective_diff(str(plan_repo), "plan", "exec") is False


def test_has_effective_diff_plans_only_is_empty(plan_repo: Path) -> None:
    _write(plan_repo, "plans/P-1.md", "# Plan\n\nEdited.\n")
    _write(plan_repo, "plans/P-1_calibration.md", "# Calibration\n")
    _commit_all(plan_repo)
    assert has_effective_diff(str(plan_repo), "plan", "exec") is False


def test_has_effective_diff_execution_notes_only_is_empty(plan_repo: Path) -> None:
    _write(plan_repo, "executions/E-1-claude-agent-claude-opus-5-5.md", "# Execution notes\n")
    _write(plan_repo, "holon-knowledge/ledger/executions.jsonl", '{"status": "success"}\n')
    _commit_all(plan_repo)
    assert changed_paths(str(plan_repo), "plan", "exec") == []
    assert has_effective_diff(str(plan_repo), "plan", "exec") is False

    _write(plan_repo, "executions/E-2-claude-agent-claude-opus-5-5.md", "# Untracked notes\n")
    assert has_effective_diff(str(plan_repo), "plan") is False


def test_empty_diff_summary_names_every_exclusion() -> None:
    assert empty_diff_summary("I-1/P-1/_") == (
        "Execution produced no changes outside holon-knowledge/ledger/, plans/ and executions/ relative to I-1/P-1/_"
    )


def test_has_effective_diff_mixed_changes(plan_repo: Path) -> None:
    _write(plan_repo, "holon-knowledge/ledger/executions.jsonl", '{"status": "success"}\n')
    _write(plan_repo, "src/app.py", "print('changed')\n")
    _commit_all(plan_repo)
    assert changed_paths(str(plan_repo), "plan", "exec") == ["src/app.py"]
    assert has_effective_diff(str(plan_repo), "plan", "exec") is True


def test_has_effective_diff_rename_into_excluded_dir_counts(plan_repo: Path) -> None:
    _git(plan_repo, "mv", "src/app.py", "plans/app.py")
    _commit_all(plan_repo)
    assert changed_paths(str(plan_repo), "plan", "exec") == ["src/app.py"]


def test_has_effective_diff_ignores_later_base_commits(plan_repo: Path) -> None:
    _git(plan_repo, "checkout", "-q", "plan")
    _write(plan_repo, "src/later.py", "x = 1\n")
    _commit_all(plan_repo, "later plan commit")
    assert has_effective_diff(str(plan_repo), "plan", "exec") is False


def test_has_effective_diff_working_tree_includes_untracked_and_commits(plan_repo: Path) -> None:
    base = _git(plan_repo, "rev-parse", "HEAD")
    assert has_effective_diff(str(plan_repo), base) is False

    _write(plan_repo, "holon-knowledge/ledger/executions.jsonl", '{"status": "success"}\n')
    assert has_effective_diff(str(plan_repo), base) is False

    _write(plan_repo, "src/new_module.py", "y = 2\n")
    assert changed_paths(str(plan_repo), base) == ["src/new_module.py"]

    _commit_all(plan_repo)
    assert changed_paths(str(plan_repo), base) == ["src/new_module.py"]


def test_has_effective_diff_fails_closed_on_bad_ref(plan_repo: Path) -> None:
    # why: fail closed so callers never mistake a failed diff for real work
    with pytest.raises(RuntimeError, match="Git command failed"):
        has_effective_diff(str(plan_repo), "refs/heads/does-not-exist", "exec")


def test_has_effective_diff_ignores_target_branch_sync_merge(plan_repo: Path) -> None:
    # why: the executor's pre-push sync merges the target branch in; that content is not execution work
    _git(plan_repo, "checkout", "-q", "-b", "main", "plan")
    _write(plan_repo, "src/upstream.py", "z = 3\n")
    _commit_all(plan_repo, "main advances")
    _git(plan_repo, "checkout", "-q", "exec")
    _write(plan_repo, "holon-knowledge/ledger/executions.jsonl", '{"status": "success"}\n')
    _commit_all(plan_repo, "ledger only")
    _git(plan_repo, "merge", "-q", "--no-ff", "main", "-m", "chore(sync): sync target branch main before push")
    assert has_effective_diff(str(plan_repo), "plan", "exec") is False

    _write(plan_repo, "src/app.py", "print('real work')\n")
    _commit_all(plan_repo, "real work after sync")
    assert changed_paths(str(plan_repo), "plan", "exec") == ["src/app.py"]


def test_has_effective_diff_reverted_change_is_empty(plan_repo: Path) -> None:
    _write(plan_repo, "src/app.py", "print('temporary')\n")
    _commit_all(plan_repo, "change")
    _write(plan_repo, "src/app.py", "print('hi')\n")
    _commit_all(plan_repo, "revert")
    assert has_effective_diff(str(plan_repo), "plan", "exec") is False


def test_net_changed_paths_counts_content_merged_in(plan_repo: Path) -> None:
    base = _git(plan_repo, "rev-parse", "plan")
    _git(plan_repo, "checkout", "-q", "-b", "child", "plan")
    _write(plan_repo, "src/feature.py", "f = 1\n")
    _commit_all(plan_repo, "child work")
    _git(plan_repo, "checkout", "-q", "exec")
    _write(plan_repo, "holon-knowledge/ledger/executions.jsonl", '{"status": "decomposed"}\n')
    _commit_all(plan_repo, "ledger only")
    _git(plan_repo, "merge", "-q", "--no-ff", "child", "-m", "integrate child")
    assert changed_paths(str(plan_repo), base, "exec") == []
    assert net_changed_paths(str(plan_repo), base, "exec") == ["src/feature.py"]


def test_net_changed_paths_excludes_bookkeeping_and_reports_renamed_source(plan_repo: Path) -> None:
    _write(plan_repo, "plans/P-2.md", "# Plan\n")
    _write(plan_repo, "executions/E-1.md", "# Notes\n")
    _commit_all(plan_repo, "bookkeeping")
    assert net_changed_paths(str(plan_repo), "plan", "exec") == []
    _git(plan_repo, "mv", "src/app.py", "executions/app.py")
    _commit_all(plan_repo, "move")
    assert net_changed_paths(str(plan_repo), "plan", "exec") == ["src/app.py"]
    assert net_changed_paths(str(plan_repo), "plan", "exec") == changed_paths(str(plan_repo), "plan", "exec")


def test_suite_git_config_is_the_hermetic_test_config(hermetic_git_config: str, tmp_path: Path) -> None:
    # why: queries run outside any repository so a checkout's .git/config cannot answer them
    config_file = Path(hermetic_git_config)
    hooks = subprocess.run(
        ["git", "config", "--global", "--get", "core.hooksPath"],
        capture_output=True,
        text=True,
        check=True,
        cwd=tmp_path,
    )
    assert hooks.stdout.strip() == (config_file.parent / "hooks").as_posix()
    assert list((config_file.parent / "hooks").iterdir()) == []
    origin = subprocess.run(
        ["git", "config", "--show-origin", "--get", "gc.auto"],
        capture_output=True,
        text=True,
        check=True,
        cwd=tmp_path,
    )
    assert origin.stdout.strip() == f"file:{config_file.as_posix()}\t0"
    listing = subprocess.run(
        ["git", "config", "--list", "--show-origin"], capture_output=True, text=True, check=True, cwd=tmp_path
    )
    origins = {line.split("\t", 1)[0] for line in listing.stdout.splitlines()}
    assert origins == {f"file:{config_file.as_posix()}"}


def test_git_repository_init_and_custom_runner(tmp_path: Path) -> None:
    repo_default = GitRepository(tmp_path)
    assert repo_default.repo_dir == str(tmp_path)

    called_commands: list[list[str]] = []

    def custom_runner(
        args: list[str],
        cwd: str | None = None,
        check: bool = True,
        **kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        called_commands.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="custom_runner_output\n", stderr="")

    repo_custom = GitRepository(tmp_path, runner=custom_runner)
    res = repo_custom.run(["status", "--porcelain"])
    assert res.stdout == "custom_runner_output\n"
    assert called_commands == [["git", "status", "--porcelain"]]


def test_git_repository_rev_parse(plan_repo: Path) -> None:
    repo = GitRepository(plan_repo)
    head_res = repo.rev_parse("HEAD")
    assert head_res.returncode == 0
    assert len(head_res.stdout.strip()) == 40

    verify_res = repo.rev_parse("refs/heads/plan", verify=True)
    assert verify_res.returncode == 0
    assert len(verify_res.stdout.strip()) == 40

    missing_res = repo.rev_parse("refs/heads/nonexistent_ref_9999", verify=True, check=False)
    assert missing_res.returncode != 0

    worktree_res = repo.rev_parse("--is-inside-work-tree")
    assert worktree_res.returncode == 0
    assert worktree_res.stdout.strip() == "true"


def test_git_repository_current_branch(plan_repo: Path) -> None:
    repo = GitRepository(plan_repo)
    assert repo.current_branch() == "exec"

    _git(plan_repo, "checkout", "-q", "--detach", "HEAD")
    assert repo.current_branch() is None


def test_git_repository_status_porcelain_and_is_clean(tmp_path: Path) -> None:
    repo_dir = tmp_path / "lifecycle_repo"
    repo_dir.mkdir()
    _git(repo_dir, "init", "-q")
    _git(repo_dir, "config", "user.email", "test@holon.com")
    _git(repo_dir, "config", "user.name", "Holon Test")

    repo = GitRepository(repo_dir)
    assert repo.is_clean() is True
    assert repo.status_porcelain() == ""

    _write(repo_dir, "sample.txt", "content\n")
    assert repo.is_clean() is False
    assert "sample.txt" in repo.status_porcelain()

    repo.add("sample.txt")
    assert repo.is_clean() is False
    assert "sample.txt" in repo.status_porcelain()

    repo.commit("initial commit")
    assert repo.is_clean() is True
    assert repo.status_porcelain() == ""


def test_git_repository_operations(tmp_path: Path) -> None:
    repo_dir = tmp_path / "ops_repo"
    repo_dir.mkdir()
    _git(repo_dir, "init", "-q")

    repo = GitRepository(repo_dir)
    repo.config("user.email", "ops@holon.com")
    repo.config("user.name", "Ops Bot")

    _write(repo_dir, "file1.txt", "first\n")
    repo.add(all_files=True)
    repo.commit("first commit")

    repo.checkout("feature", create=True)
    assert repo.current_branch() == "feature"

    _write(repo_dir, "temp.junk", "discard\n")
    assert (repo_dir / "temp.junk").exists()
    repo.clean(force=True, directories=True)
    assert not (repo_dir / "temp.junk").exists()


def test_git_repository_run_failure_raises(plan_repo: Path) -> None:
    repo = GitRepository(plan_repo)
    with pytest.raises(RuntimeError) as exc_info:
        repo.run(["checkout", "nonexistent_branch_that_fails_404"], check=True)
    assert "Git command failed with exit code" in str(exc_info.value)


def test_executor_contains_no_raw_git_literals() -> None:
    executor_dir = Path(__file__).resolve().parent.parent / "src" / "sandbox_executor" / "entrypoint" / "executor"
    py_files = sorted(executor_dir.glob("*.py"))
    assert py_files, f"No python files found in the executor package at {executor_dir}"

    allowed_functions = {"run_cmd", "_get_local_safe_directories"}
    violations: list[str] = []

    class ScopeVisitor(ast.NodeVisitor):
        def __init__(self, file_name: str) -> None:
            self.file_name = file_name
            self.current_function: str | None = None

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            prev = self.current_function
            self.current_function = node.name
            self.generic_visit(node)
            self.current_function = prev

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            prev = self.current_function
            self.current_function = node.name
            self.generic_visit(node)
            self.current_function = prev

        def visit_List(self, node: ast.List) -> None:
            if (
                node.elts
                and isinstance(node.elts[0], ast.Constant)
                and node.elts[0].value == "git"
                and self.current_function not in allowed_functions
            ):
                func_name = self.current_function or "<module>"
                violations.append(f"{self.file_name}: Line {node.lineno} in {func_name}: raw ['git', ...] list literal")
            self.generic_visit(node)

    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        ScopeVisitor(py_file.name).visit(tree)
    assert not violations, "Raw git command literals found in the executor package:\n" + "\n".join(violations)
