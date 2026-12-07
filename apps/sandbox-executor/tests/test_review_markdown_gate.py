from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest
from sandbox_executor.entrypoint import review_loop
from sandbox_executor.entrypoint.review_markdown_gate import (
    HISTORICAL_PLANS_VIOLATION,
    active_intent_plan_prefix,
    changed_markdown_files,
    disallowed_historical_plan_paths,
    historical_plan_refusal,
    run_markdown_gate,
)

PATHSPEC = review_loop._RESOLVER_PATHSPEC

# why: a Markdown file counts as formatted when it has no trailing whitespace, so no real Prettier is needed
FAKE_NPX = """#!/usr/bin/env python3
import sys, os
args = sys.argv[1:]
open(os.environ["FAKE_NPX_LOG"], "a").write(" ".join(args) + "\\n")
mode = "--write" if "--write" in args else "--check"
files = args[args.index("--") + 1:]
if os.environ.get("FAKE_NPX_STUCK") and mode == "--write":
    sys.exit(0)
bad = []
for f in files:
    text = open(f).read()
    clean = "\\n".join(line.rstrip() for line in text.split("\\n"))
    if mode == "--write":
        open(f, "w").write(clean)
    elif clean != text:
        bad.append(f)
for f in bad:
    print("[warn] " + f, file=sys.stderr)
sys.exit(1 if bad else 0)
"""


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "feature-x")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "T")
    (root / "unrelated.md").write_text("dirty   \n")
    (root / "notes.md").write_text("clean\n")
    (root / "code.py").write_text("x = 1\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    npx = bin_dir / "npx"
    npx.write_text(FAKE_NPX)
    npx.chmod(npx.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "npx.log"
    log.write_text("")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_NPX_LOG", str(log))
    return root


def _npx_calls(repo: Path) -> list[str]:
    return Path(os.environ["FAKE_NPX_LOG"]).read_text().splitlines()


def _run(repo: Path):
    return run_markdown_gate(str(repo), lambda a: review_loop.run_cmd(a, cwd=str(repo), check=False), PATHSPEC)


def test_unformatted_changed_markdown_is_formatted_and_committed(repo: Path) -> None:
    (repo / "notes.md").write_text("changed   \n")
    outcome = _run(repo)
    assert outcome.error is None and outcome.formatted == ("notes.md",)
    assert (repo / "notes.md").read_text() == "changed\n"
    _git(repo, "add", "-A", *PATHSPEC)
    _git(repo, "commit", "-qm", "fix")
    assert _git(repo, "show", "HEAD:notes.md") == "changed\n"


def test_change_without_markdown_starts_no_prettier(repo: Path) -> None:
    (repo / "code.py").write_text("x = 2\n")
    assert _run(repo).skipped
    assert _npx_calls(repo) == []


def test_unrelated_unformatted_markdown_is_untouched(repo: Path) -> None:
    (repo / "notes.md").write_text("changed   \n")
    _run(repo)
    assert (repo / "unrelated.md").read_text() == "dirty   \n"
    assert all("unrelated.md" not in call for call in _npx_calls(repo))


def test_path_with_a_space_and_a_deleted_file(repo: Path) -> None:
    (repo / "my notes.md").write_text("spaced   \n")
    (repo / "unrelated.md").unlink()
    assert changed_markdown_files(
        str(repo), lambda a: review_loop.run_cmd(a, cwd=str(repo), check=False), PATHSPEC
    ) == ["my notes.md"]
    assert _run(repo).formatted == ("my notes.md",)


def test_missing_npx_names_the_tool(repo: Path, monkeypatch, tmp_path: Path) -> None:
    (repo / "notes.md").write_text("changed   \n")
    git = Path(subprocess.run(["which", "git"], capture_output=True, text=True, check=True).stdout.strip())
    only_git = tmp_path / "only-git"
    only_git.mkdir()
    (only_git / "git").symlink_to(git)
    monkeypatch.setenv("PATH", str(only_git))
    outcome = _run(repo)
    assert outcome.error is not None and "'npx'" in outcome.error and "Prettier" in outcome.error


def test_format_that_cannot_converge_names_the_file(repo: Path, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_NPX_STUCK", "1")
    (repo / "notes.md").write_text("changed   \n")
    outcome = _run(repo)
    assert outcome.error is not None and "notes.md" in outcome.error


def _verify(repo: Path, monkeypatch, lint_code: int, test_code: int):
    calls: list[list[str]] = []
    real = review_loop.run_cmd

    def fake(args, cwd=None, env=None, check=True):
        if args[:3] == ["uv", "run", "task"]:
            calls.append(args)
            code = lint_code if args[-1] == "lint" else test_code
            return subprocess.CompletedProcess(args, code, stdout="", stderr="boom")
        return real(args, cwd=cwd, env=env, check=check)

    monkeypatch.setattr(review_loop, "run_cmd", fake)
    return review_loop._verify_before_push(str(repo)), calls


def test_lint_failure_never_reaches_the_gate(repo: Path, monkeypatch) -> None:
    (repo / "notes.md").write_text("changed   \n")
    (lint_ok, _, error), _ = _verify(repo, monkeypatch, 1, 0)
    assert not lint_ok and error == "Resolver pre-push lint failed (exit code 1): boom"
    assert _npx_calls(repo) == []


def test_test_failure_after_clean_markdown_keeps_its_message(repo: Path, monkeypatch) -> None:
    (repo / "notes.md").write_text("changed   \n")
    (lint_ok, tests_ok, error), _ = _verify(repo, monkeypatch, 0, 1)
    assert lint_ok and not tests_ok and error is not None
    assert error.startswith("Resolver pre-push test failed (exit code 1)")
    assert (repo / "notes.md").read_text() == "changed\n"


def test_verification_passes_after_formatting(repo: Path, monkeypatch) -> None:
    (repo / "notes.md").write_text("changed   \n")
    assert _verify(repo, monkeypatch, 0, 0)[0] == (True, True, None)


def test_git_status_failure_is_an_error_not_a_skip() -> None:
    def run(args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 128, "", "fatal: not a git repository")

    outcome = run_markdown_gate("/tmp", run, [])
    assert outcome.error and "git status failed" in outcome.error


def test_pinned_workflow_invokes_pinned_prettier_for_flow_markdown(
    repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _git(repo, "checkout", "-qb", "I-1-demo/P-1/E-1/_")
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    workflow = repo / ".github" / "workflows" / "ci.yml"
    workflow.parent.mkdir(parents=True, exist_ok=True)
    workflow.write_text('run: npx --yes prettier@3.8.4 --check "**/*.md"\n', encoding="utf-8")
    plan_file = repo / "plans" / "I-1-demo" / "P-1.md"
    plan_file.parent.mkdir(parents=True, exist_ok=True)
    plan_file.write_text("# Plan   \n", encoding="utf-8")
    exec_file = repo / "executions" / "E-1.md"
    exec_file.parent.mkdir(parents=True, exist_ok=True)
    exec_file.write_text("# Exec   \n", encoding="utf-8")

    outcome = _run(repo)

    assert outcome.error is None
    assert set(outcome.formatted) == {"plans/I-1-demo/P-1.md", "executions/E-1.md"}
    assert plan_file.read_text(encoding="utf-8") == "# Plan\n"
    assert exec_file.read_text(encoding="utf-8") == "# Exec\n"
    calls = _npx_calls(repo)
    assert len(calls) == 3
    assert all(call.startswith("--yes prettier@3.8.4 ") for call in calls)


def test_unpinned_repo_continues_invoking_bare_npx_prettier(
    repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    (repo / "notes.md").write_text("changed   \n", encoding="utf-8")

    outcome = _run(repo)

    assert outcome.error is None
    calls = _npx_calls(repo)
    assert len(calls) == 3
    assert all(call.startswith("prettier ") for call in calls)


def test_historical_plan_edit_on_intent_branch_fails_closed_without_prettier(repo: Path) -> None:
    _git(repo, "checkout", "-qb", "I-1-demo/P-1/E-1/_")
    historical = repo / "plans" / "I-0-historical" / "P-0.md"
    historical.parent.mkdir(parents=True, exist_ok=True)
    historical.write_text("# Historical   \n", encoding="utf-8")

    outcome = _run(repo)

    assert outcome.error is not None
    assert HISTORICAL_PLANS_VIOLATION in outcome.error
    assert "plans/I-0-historical/P-0.md" in outcome.error
    assert _npx_calls(repo) == []


@pytest.mark.parametrize(
    "bad_path",
    [
        "plans/legacy/P-0.md",
        "plans/P-0.md",
        "plans/I-1-demo-extra/P-1.md",
    ],
)
def test_out_of_scope_and_prefix_collision_plan_paths_fail_closed_without_prettier(repo: Path, bad_path: str) -> None:
    _git(repo, "checkout", "-qb", "I-1-demo/P-1/E-1/_")
    target = repo / bad_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("# Out of scope   \n", encoding="utf-8")

    outcome = _run(repo)

    assert outcome.error is not None
    assert HISTORICAL_PLANS_VIOLATION in outcome.error
    assert bad_path in outcome.error
    assert _npx_calls(repo) == []


def test_traversal_plan_path_fails_closed() -> None:
    traversal = "plans/I-1-demo/../I-0-historical/P-0.md"
    assert disallowed_historical_plan_paths([traversal], "I-1-demo/P-1/E-1/_") == [traversal]
    refusal = historical_plan_refusal([traversal], "I-1-demo/P-1/E-1/_")
    assert refusal is not None and HISTORICAL_PLANS_VIOLATION in refusal and traversal in refusal


def test_plan_edit_on_non_intent_branch_or_detached_head_fails_closed_without_prettier(repo: Path) -> None:
    plan_file = repo / "plans" / "I-1-demo" / "P-1.md"
    plan_file.parent.mkdir(parents=True, exist_ok=True)
    plan_file.write_text("# Plan   \n", encoding="utf-8")

    feature_outcome = _run(repo)
    assert feature_outcome.error is not None and HISTORICAL_PLANS_VIOLATION in feature_outcome.error
    assert _npx_calls(repo) == []

    _git(repo, "checkout", "--detach", "-q")
    detached_outcome = _run(repo)
    assert detached_outcome.error is not None and HISTORICAL_PLANS_VIOLATION in detached_outcome.error
    assert _npx_calls(repo) == []


def test_sub_intent_branch_allows_own_prefix_and_refuses_parent_or_sibling(repo: Path) -> None:
    sub_branch = "I-1-demo/P-1/P-1--1-child/P-2/E-2/_"
    assert active_intent_plan_prefix(sub_branch) == "plans/I-1-demo/P-1/P-1--1-child/"
    _git(repo, "checkout", "-qb", sub_branch)
    own_plan = repo / "plans" / "I-1-demo" / "P-1" / "P-1--1-child" / "P-2.md"
    own_plan.parent.mkdir(parents=True, exist_ok=True)
    own_plan.write_text("# Child Plan   \n", encoding="utf-8")

    ok_outcome = _run(repo)
    assert ok_outcome.error is None
    assert ok_outcome.formatted == ("plans/I-1-demo/P-1/P-1--1-child/P-2.md",)
    assert own_plan.read_text(encoding="utf-8") == "# Child Plan\n"

    for forbidden in ("plans/I-1-demo/P-1.md", "plans/I-0-historical/P-0.md"):
        refusal = historical_plan_refusal([forbidden], sub_branch)
        assert refusal is not None and HISTORICAL_PLANS_VIOLATION in refusal and forbidden in refusal


def test_untouched_dirty_historical_plan_remains_untouched_when_formatting_active_intent(repo: Path) -> None:
    historical = repo / "plans" / "I-0-historical" / "P-0.md"
    historical.parent.mkdir(parents=True, exist_ok=True)
    historical.write_text("# Historical dirty   \n", encoding="utf-8")
    _git(repo, "add", "plans/I-0-historical/P-0.md")
    _git(repo, "commit", "-qm", "add untouched historical plan")
    _git(repo, "checkout", "-qb", "I-1-demo/P-1/E-1/_")

    own_plan = repo / "plans" / "I-1-demo" / "P-1.md"
    own_plan.parent.mkdir(parents=True, exist_ok=True)
    own_plan.write_text("# Active Plan   \n", encoding="utf-8")
    (repo / "notes.md").write_text("changed   \n", encoding="utf-8")

    outcome = _run(repo)

    assert outcome.error is None
    assert set(outcome.formatted) == {"plans/I-1-demo/P-1.md", "notes.md"}
    assert historical.read_text(encoding="utf-8") == "# Historical dirty   \n"
    assert all("I-0-historical" not in call for call in _npx_calls(repo))


def test_branch_lookup_failure_for_changed_plan_fails_closed_without_prettier(repo: Path) -> None:
    _git(repo, "checkout", "-qb", "I-1-demo/P-1/E-1/_")
    own_plan = repo / "plans" / "I-1-demo" / "P-1.md"
    own_plan.parent.mkdir(parents=True, exist_ok=True)
    own_plan.write_text("# Plan   \n", encoding="utf-8")

    def fake_run(args: list[str]) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["git", "rev-parse"]:
            return subprocess.CompletedProcess(args, 128, "", "fatal: rev-parse failed")
        return review_loop.run_cmd(args, cwd=str(repo), check=False)

    outcome = run_markdown_gate(str(repo), fake_run, PATHSPEC)

    assert outcome.error is not None
    assert HISTORICAL_PLANS_VIOLATION in outcome.error
    assert "git rev-parse --abbrev-ref HEAD failed" in outcome.error
    assert _npx_calls(repo) == []


@pytest.mark.parametrize(
    "branch",
    [
        "I-1-demo/P-1/P-1--1-child",
        "I-1-demo/P-1/P-1--1-child/_",
    ],
)
def test_sub_intent_branch_without_trailing_plan_does_not_fall_back_to_parent(branch: str) -> None:
    assert active_intent_plan_prefix(branch) == "plans/I-1-demo/P-1/P-1--1-child/"
    assert disallowed_historical_plan_paths(["plans/I-1-demo/P-1/P-1--1-child/P-2.md"], branch) == []
    assert disallowed_historical_plan_paths(["plans/I-1-demo/P-1.md"], branch) == ["plans/I-1-demo/P-1.md"]
    refusal = historical_plan_refusal(["plans/I-1-demo/P-1.md"], branch)
    assert refusal is not None and HISTORICAL_PLANS_VIOLATION in refusal and "plans/I-1-demo/P-1.md" in refusal


def test_interior_dot_segments_are_normalised_consistently() -> None:
    branch = "I-1-demo/P-1/E-1/_"
    assert disallowed_historical_plan_paths(["./plans/./I-1-demo/./P-1.md"], branch) == []
    assert disallowed_historical_plan_paths(["plans/./I-0-historical/./P-0.md"], branch) == [
        "plans/I-0-historical/P-0.md"
    ]
