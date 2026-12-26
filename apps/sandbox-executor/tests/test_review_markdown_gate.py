from __future__ import annotations

import logging
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from sandbox_executor.calibration_format import CI_MATCHING_PRETTIER, prettier_npx_command, resolve_prettier_command
from sandbox_executor.entrypoint import resolver_doc_only, review_loop, review_markdown_gate
from sandbox_executor.entrypoint.review_markdown_gate import (
    MISSING_FORMATTER_HINT,
    MarkdownGateOutcome,
    changed_markdown_files,
    run_markdown_gate,
)
from sandbox_executor.entrypoint.review_verification import MISSING_TOOL_MARKER
from sandbox_executor.plan_paths import HISTORICAL_PLANS_VIOLATION
from sandbox_executor.prettier_config_guard import NO_CONFIG_FLAG, NO_EDITORCONFIG_FLAG

from tests.process_helpers import checked_git

PATHSPEC = review_loop._RESOLVER_PATHSPEC

# why: a Markdown file counts as formatted when it has no trailing whitespace, so no real Prettier is needed
FAKE_PRETTIER = """#!/usr/bin/env python3
import sys, os
args = sys.argv[1:]
open(os.environ["FAKE_PRETTIER_LOG"], "a").write(" ".join([os.path.basename(sys.argv[0]), *args]) + "\\n")
mode = "--write" if "--write" in args else "--check"
files = args[args.index("--") + 1:]
if os.environ.get("FAKE_PRETTIER_STUCK") and mode == "--write":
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


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    checked_git(root, "init", "-q", "-b", "feature-x")
    checked_git(root, "config", "user.email", "t@example.com")
    checked_git(root, "config", "user.name", "T")
    (root / "unrelated.md").write_text("dirty   \n")
    (root / "notes.md").write_text("clean\n")
    (root / "code.py").write_text("x = 1\n")
    with (root / ".git" / "info" / "exclude").open("a") as exclude:
        exclude.write("node_modules/\n")
    checked_git(root, "add", "-A")
    checked_git(root, "commit", "-qm", "base")
    _install_fake(tmp_path / "bin" / "npx")
    _install_fake(root / "node_modules" / ".bin" / "prettier")
    log = tmp_path / "prettier.log"
    log.write_text("")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_PRETTIER_LOG", str(log))
    return root


def _install_fake(executable: Path) -> Path:
    executable.parent.mkdir(parents=True, exist_ok=True)
    executable.write_text(FAKE_PRETTIER)
    executable.chmod(executable.stat().st_mode | stat.S_IEXEC)
    return executable


def _empty_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))


def _run(repo: Path) -> tuple[MarkdownGateOutcome, list[str]]:
    outcome = run_markdown_gate(str(repo), lambda a: review_loop.run_cmd(a, cwd=str(repo), check=False), PATHSPEC)
    return outcome, (repo.parent / "prettier.log").read_text().splitlines()


def test_unformatted_changed_markdown_is_formatted_and_committed(repo: Path) -> None:
    (repo / "notes.md").write_text("changed   \n")
    outcome, _ = _run(repo)
    assert outcome.error is None and outcome.formatted == ("notes.md",)
    assert (repo / "notes.md").read_text() == "changed\n"
    checked_git(repo, "add", "-A", *PATHSPEC)
    checked_git(repo, "commit", "-qm", "fix")
    assert checked_git(repo, "show", "HEAD:notes.md", strip=False) == "changed\n"


def test_change_without_markdown_starts_no_prettier(repo: Path) -> None:
    (repo / "code.py").write_text("x = 2\n")
    outcome, prettier_calls = _run(repo)
    assert outcome.skipped
    assert prettier_calls == []


def test_unrelated_unformatted_markdown_is_untouched(repo: Path) -> None:
    (repo / "notes.md").write_text("changed   \n")
    _, prettier_calls = _run(repo)
    assert (repo / "unrelated.md").read_text() == "dirty   \n"
    assert prettier_calls and all(call.startswith("prettier ") for call in prettier_calls)
    assert all("unrelated.md" not in call for call in prettier_calls)


def test_path_with_a_space_and_a_deleted_file(repo: Path) -> None:
    (repo / "my notes.md").write_text("spaced   \n")
    (repo / "unrelated.md").unlink()
    assert changed_markdown_files(
        str(repo), lambda a: review_loop.run_cmd(a, cwd=str(repo), check=False), PATHSPEC
    ) == ["my notes.md"]
    outcome, prettier_calls = _run(repo)
    assert outcome.formatted == ("my notes.md",)
    assert all(call.startswith("prettier ") for call in prettier_calls)


def test_missing_prettier_names_the_tool(repo: Path, monkeypatch, tmp_path: Path) -> None:
    _empty_home(monkeypatch, tmp_path)
    shutil.rmtree(repo / "node_modules")
    (repo / "notes.md").write_text("changed   \n")
    git = Path(subprocess.run(["which", "git"], capture_output=True, text=True, check=True).stdout.strip())
    only_git = tmp_path / "only-git"
    only_git.mkdir()
    (only_git / "git").symlink_to(git)
    monkeypatch.setenv("PATH", str(only_git))
    outcome, _ = _run(repo)
    assert outcome.error is not None and "'prettier'" in outcome.error and MISSING_FORMATTER_HINT in outcome.error
    assert "npx" not in outcome.error and "network" not in outcome.error


def test_format_that_cannot_converge_names_the_file(repo: Path, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_PRETTIER_STUCK", "1")
    (repo / "notes.md").write_text("changed   \n")
    outcome, prettier_calls = _run(repo)
    assert outcome.error is not None and "notes.md" in outcome.error
    assert all(call.startswith("prettier ") for call in prettier_calls)


def _verify(repo: Path, monkeypatch, lint_code: int, test_code: int):
    calls: list[list[str]] = []
    real = review_loop.run_cmd

    def fake(args, cwd=None, env=None, check=True):
        if args[:2] == ["uv", "run"]:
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
    assert (repo.parent / "prettier.log").read_text() == ""


def test_test_failure_after_clean_markdown_keeps_its_message(repo: Path, monkeypatch) -> None:
    (repo / "notes.md").write_text("changed   \n")
    (repo / "code.py").write_text("x = 2\n")
    (lint_ok, tests_ok, error), _ = _verify(repo, monkeypatch, 0, 1)
    assert lint_ok and not tests_ok and error is not None
    assert error.startswith("Resolver pre-push test failed (exit code 1)")
    assert (repo / "notes.md").read_text() == "changed\n"
    prettier_calls = (repo.parent / "prettier.log").read_text().splitlines()
    assert all(call.startswith("prettier ") for call in prettier_calls)


def test_verification_passes_after_formatting(repo: Path, monkeypatch) -> None:
    (repo / "notes.md").write_text("changed   \n")
    assert _verify(repo, monkeypatch, 0, 0)[0] == (True, True, None)
    prettier_calls = (repo.parent / "prettier.log").read_text().splitlines()
    assert prettier_calls and all(call.startswith("prettier ") for call in prettier_calls)


def _suite_ran(calls: list[list[str]]) -> bool:
    return ["uv", "run", "task", "test"] in calls


def _write(repo: Path, relative: str, text: str) -> None:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_documentation_only_change_skips_the_suite_and_logs(repo: Path, monkeypatch, caplog) -> None:
    caplog.set_level(logging.INFO, logger=review_loop.logger.name)
    _write(repo, "notes.md", "changed   \n")
    _write(repo, "guides/guide.md", "guide\n")
    # why: the suite double fails, so a passing result proves the suite was never consulted
    result, calls = _verify(repo, monkeypatch, 0, 1)
    assert result == (True, True, None)
    assert calls == [["uv", "run", "task", "lint"]]
    assert (repo.parent / "prettier.log").read_text()
    assert "Resolver pre-push: only documentation changed (2); the full test suite is left to CI." in caplog.text


def test_documentation_only_change_still_runs_the_repo_wide_scans(repo: Path, monkeypatch) -> None:
    for scan in resolver_doc_only._REPO_WIDE_SCAN_TESTS:
        _write(repo, scan, "def test_scan():\n    pass\n")
    checked_git(repo, "add", "--", *resolver_doc_only._REPO_WIDE_SCAN_TESTS)
    checked_git(repo, "commit", "-qm", "scans")
    _write(repo, "notes.md", "changed\n")
    (_, tests_ok, error), calls = _verify(repo, monkeypatch, 0, 1)
    assert not tests_ok and error is not None and error.startswith("Resolver pre-push test failed (exit code 1)")
    assert calls[-1] == ["uv", "run", "pytest", "-q", *resolver_doc_only._REPO_WIDE_SCAN_TESTS]
    assert not _suite_ran(calls)


def test_new_untracked_markdown_is_visible_to_the_repo_wide_scans(repo: Path, monkeypatch) -> None:
    for scan in resolver_doc_only._REPO_WIDE_SCAN_TESTS:
        _write(repo, scan, "def test_scan():\n    pass\n")
    checked_git(repo, "add", "--", *resolver_doc_only._REPO_WIDE_SCAN_TESTS)
    checked_git(repo, "commit", "-qm", "scans")
    _write(repo, "guides/new.md", "FORBIDDEN\n")
    real = review_loop.run_cmd

    # why: mirrors the hygiene scan, which reads only the files git ls-files lists
    def fake(args, cwd=None, env=None, check=True):
        if args[:2] == ["uv", "run"]:
            tracked = checked_git(repo, "ls-files", strip=False).split()
            bad = any("FORBIDDEN" in (repo / name).read_text() for name in tracked if name.endswith(".md"))
            return subprocess.CompletedProcess(args, 1 if bad and args[-1] != "lint" else 0, stdout="", stderr="")
        return real(args, cwd=cwd, env=env, check=check)

    monkeypatch.setattr(review_loop, "run_cmd", fake)
    _, tests_ok, error = review_loop._verify_before_push(str(repo))
    assert not tests_ok and error is not None and error.startswith("Resolver pre-push test failed (exit code 1)")
    assert "guides/new.md" in checked_git(repo, "ls-files", strip=False)


def test_repo_wide_scans_include_the_hygiene_test() -> None:
    scans = resolver_doc_only._repo_wide_scan_tests(str(Path(__file__).resolve().parents[3]))
    assert scans == ["apps/sandbox-executor/tests/test_repository_hygiene.py"]


@pytest.mark.parametrize(
    "changes",
    [
        {"code.py": "x = 2\n"},
        {"notes.md": "changed\n", "code.py": "x = 2\n"},
        {"tests/fixtures/golden.md": "golden\n"},
        {"holon-config/prompts/resolver.md": "prompt\n"},
        {".github/workflow-notes.md": "workflow\n"},
        {"src/pkg/readme.md": "readme\n"},
        {"scripts/notes.md": "notes\n"},
        {"README.md": "readme\n"},
        {"apps/pkg/README.md": "readme\n"},
        {"docs/environment_variables.md": "env\n"},
        {"docs/executor/agent_credentials_requirements.md": "creds\n"},
        {"docs/planner/agent_credentials_requirements.md": "creds\n"},
        {"docs/guide.md": "guide\n"},
    ],
    ids=[
        "source",
        "mixed",
        "test-fixture",
        "prompt",
        "workflow-doc",
        "src-doc",
        "scripts-doc",
        "root-readme",
        "package-readme",
        "env-reference",
        "executor-credentials",
        "planner-credentials",
        "any-docs",
    ],
)
def test_code_or_fixture_change_still_runs_the_suite(repo: Path, monkeypatch, changes: dict[str, str]) -> None:
    for relative, text in changes.items():
        _write(repo, relative, text)
    result, calls = _verify(repo, monkeypatch, 0, 0)
    assert result == (True, True, None)
    assert _suite_ran(calls)


def test_plan_artefacts_are_not_documentation() -> None:
    assert not resolver_doc_only._is_documentation("plans/I-1-demo/P-1.md")
    assert resolver_doc_only._is_documentation("plans/I-1-demo/notes.md")


def test_no_change_still_runs_the_suite(repo: Path, monkeypatch) -> None:
    result, calls = _verify(repo, monkeypatch, 0, 0)
    assert result == (True, True, None)
    assert _suite_ran(calls)


def test_lint_failure_blocks_a_documentation_only_change(repo: Path, monkeypatch) -> None:
    _write(repo, "guides/guide.md", "guide\n")
    (lint_ok, _, error), calls = _verify(repo, monkeypatch, 1, 0)
    assert not lint_ok and error == "Resolver pre-push lint failed (exit code 1): boom"
    assert not _suite_ran(calls)
    assert (repo.parent / "prettier.log").read_text() == ""


def test_git_status_failure_means_no_documentation_only_change() -> None:
    refused = subprocess.CompletedProcess(["git", "status"], 128, "?? notes.md\0", "fatal: not a git repository")

    assert resolver_doc_only._documentation_only_change("/tmp", lambda args, cwd=None, check=True: refused, []) == []


def test_git_status_failure_is_an_error_not_a_skip() -> None:
    refused = subprocess.CompletedProcess(["git", "status"], 128, "", "fatal: not a git repository")

    outcome = run_markdown_gate("/tmp", lambda args: refused, [])
    assert outcome.error and "git status failed" in outcome.error


def test_pinned_workflow_invokes_pinned_prettier_for_flow_markdown(
    repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    checked_git(repo, "checkout", "-qb", "I-1-demo/P-1/E-1/_")
    _empty_home(monkeypatch, tmp_path)
    workflow = repo / ".github" / "workflows" / "ci.yml"
    workflow.parent.mkdir(parents=True, exist_ok=True)
    workflow.write_text('run: npx --yes prettier@3.8.4 --check "**/*.md"\n', encoding="utf-8")
    plan_file = repo / "plans" / "I-1-demo" / "P-1.md"
    plan_file.parent.mkdir(parents=True, exist_ok=True)
    plan_file.write_text("# Plan   \n", encoding="utf-8")
    exec_file = repo / "executions" / "E-1.md"
    exec_file.parent.mkdir(parents=True, exist_ok=True)
    exec_file.write_text("# Exec   \n", encoding="utf-8")

    outcome, prettier_calls = _run(repo)

    assert outcome.error is None
    assert set(outcome.formatted) == {"plans/I-1-demo/P-1.md", "executions/E-1.md"}
    assert plan_file.read_text(encoding="utf-8") == "# Plan\n"
    assert exec_file.read_text(encoding="utf-8") == "# Exec\n"
    assert len(prettier_calls) == 3
    assert all(call.startswith("npx --yes prettier@3.8.4 ") for call in prettier_calls)


def test_unpinned_repo_runs_the_installed_prettier_and_never_npx(
    repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _empty_home(monkeypatch, tmp_path)
    (repo / "notes.md").write_text("changed   \n", encoding="utf-8")

    outcome, prettier_calls = _run(repo)

    assert outcome.error is None
    assert len(prettier_calls) == 3
    assert all(call.startswith("prettier ") for call in prettier_calls)
    assert not any(call.startswith("npx") for call in prettier_calls)


def test_unpinned_repo_without_installed_prettier_fails_closed(
    repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _empty_home(monkeypatch, tmp_path)
    shutil.rmtree(repo / "node_modules")
    (repo / "notes.md").write_text("changed   \n", encoding="utf-8")

    outcome, prettier_calls = _run(repo)

    assert outcome.checked == ("notes.md",)
    assert outcome.error is not None
    assert outcome.error.startswith(f"required tool 'prettier' {MISSING_TOOL_MARKER}; ")
    assert outcome.error.endswith(f"; {MISSING_FORMATTER_HINT}")
    assert prettier_calls == []
    assert (repo / "notes.md").read_text(encoding="utf-8") == "changed   \n"


def test_gate_never_builds_a_bare_npx_prettier_command(
    repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = Path(review_markdown_gate.__file__).read_text(encoding="utf-8")
    assert '["npx", "prettier"]' not in source and "PRETTIER_COMMAND" not in source
    _empty_home(monkeypatch, tmp_path)
    floating = (["npx", "prettier"], list(CI_MATCHING_PRETTIER), list(prettier_npx_command(None)))

    installed = review_markdown_gate._prettier_command(str(repo))
    assert installed == [str(repo / "node_modules" / ".bin" / "prettier")]

    workflow = repo / ".github" / "workflows" / "ci.yml"
    workflow.parent.mkdir(parents=True, exist_ok=True)
    workflow.write_text('run: npx --yes prettier@3.8.4 --check "**/*.md"\n', encoding="utf-8")
    pinned = review_markdown_gate._prettier_command(str(repo))
    assert pinned == list(resolve_prettier_command(str(repo)) or prettier_npx_command("3.8.4"))

    workflow.unlink()
    shutil.rmtree(repo / "node_modules")
    assert review_markdown_gate._prettier_command(str(repo)) is None
    assert installed not in floating and pinned not in floating


@pytest.mark.parametrize("historical_rel", ["plans/I-other/P-old.md", "plans/legacy/P-old.md"])
def test_historical_plan_edit_refuses_fail_closed_without_running_prettier(repo: Path, historical_rel: str) -> None:
    checked_git(repo, "checkout", "-qb", "I-1-demo/P-1/E-1/_")
    historical = repo / historical_rel
    historical.parent.mkdir(parents=True, exist_ok=True)
    historical.write_text("# Old Plan   \n", encoding="utf-8")

    outcome, prettier_calls = _run(repo)

    assert outcome.error is not None
    assert outcome.error.startswith(f"{HISTORICAL_PLANS_VIOLATION}: ")
    assert historical_rel in outcome.error
    assert prettier_calls == []
    assert historical.read_text(encoding="utf-8") == "# Old Plan   \n"


def test_plan_edit_on_non_intent_branch_or_detached_head_fails_closed(repo: Path) -> None:
    plan_file = repo / "plans" / "I-1-demo" / "P-1.md"
    plan_file.parent.mkdir(parents=True, exist_ok=True)
    plan_file.write_text("# Plan   \n", encoding="utf-8")

    non_intent, prettier_calls = _run(repo)
    assert non_intent.error is not None and HISTORICAL_PLANS_VIOLATION in non_intent.error
    assert prettier_calls == []

    checked_git(repo, "checkout", "--detach", "-q", "HEAD")
    detached, prettier_calls = _run(repo)
    assert detached.error is not None and HISTORICAL_PLANS_VIOLATION in detached.error
    assert prettier_calls == []
    assert plan_file.read_text(encoding="utf-8") == "# Plan   \n"


def test_untouched_historical_plans_are_never_passed_to_prettier(repo: Path) -> None:
    checked_git(repo, "checkout", "-qb", "I-1-demo/P-1/E-1/_")
    historical = repo / "plans" / "I-other" / "P-old.md"
    historical.parent.mkdir(parents=True, exist_ok=True)
    historical.write_text("# Historical   \n", encoding="utf-8")
    checked_git(repo, "add", "-A")
    checked_git(repo, "commit", "-qm", "add historical plan")

    (repo / "notes.md").write_text("changed   \n", encoding="utf-8")
    outcome, prettier_calls = _run(repo)

    assert outcome.error is None
    assert outcome.formatted == ("notes.md",)
    assert historical.read_text(encoding="utf-8") == "# Historical   \n"
    assert all("plans/I-other/P-old.md" not in call for call in prettier_calls)


ISOLATED_PRETTIER = ["prettier-stub", NO_CONFIG_FLAG, NO_EDITORCONFIG_FLAG]
DOCS_PRETTIER = ["prettier-stub", NO_EDITORCONFIG_FLAG]
INSTALLED_PRETTIER = shutil.which("prettier")


class GroupedGateRun:
    def __init__(self, changed: list[str], failing: set[str], failing_writes: set[str] = frozenset()) -> None:
        self.changed = changed
        self.failing = set(failing)
        self.failing_writes = failing_writes
        self.prettier_calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        if argv[0] == "git":
            status = "".join(f"?? {path}\0" for path in self.changed)
            return subprocess.CompletedProcess(argv, 0, stdout=status, stderr="")
        self.prettier_calls.append(argv)
        files = argv[argv.index("--") + 1 :]
        if "--write" in argv:
            refused = sorted(self.failing_writes.intersection(files))
            self.failing.difference_update(files)
            return subprocess.CompletedProcess(argv, 2 if refused else 0, stdout="", stderr="")
        warnings = "".join(f"[warn] {path}\n" for path in files if path in self.failing)
        return subprocess.CompletedProcess(argv, 1 if warnings else 0, stdout="", stderr=warnings)


@pytest.fixture
def mixed_config_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    parent = tmp_path / "parent"
    root = parent / "target"
    (root / "docs").mkdir(parents=True)
    (parent / ".prettierrc.json").write_text('{"proseWrap": "always", "printWidth": 20}\n', encoding="utf-8")
    (root / "docs" / ".prettierrc").write_text("proseWrap: preserve\n", encoding="utf-8")
    for relative in ("README.md", "docs/a.md", "CHANGES.md"):
        (root / relative).write_text("# Title\n", encoding="utf-8")
    monkeypatch.setattr(review_markdown_gate, "_prettier_command", lambda _repo_dir: ["prettier-stub"])
    return root


def test_gate_checks_each_config_group_with_its_own_isolation_flags(mixed_config_repo: Path) -> None:
    run = GroupedGateRun(["README.md", "docs/a.md", "CHANGES.md"], failing=set())

    outcome = run_markdown_gate(str(mixed_config_repo), run, PATHSPEC, branch="feature-x")

    assert outcome == MarkdownGateOutcome(checked=("README.md", "docs/a.md", "CHANGES.md"))
    assert run.prettier_calls == [
        [*ISOLATED_PRETTIER, "--check", "--", "README.md", "CHANGES.md"],
        [*DOCS_PRETTIER, "--check", "--", "docs/a.md"],
    ]


def test_gate_writes_only_the_failing_group(mixed_config_repo: Path) -> None:
    run = GroupedGateRun(["README.md", "docs/a.md", "CHANGES.md"], failing={"docs/a.md"})

    outcome = run_markdown_gate(str(mixed_config_repo), run, PATHSPEC, branch="feature-x")

    assert outcome == MarkdownGateOutcome(checked=("README.md", "docs/a.md", "CHANGES.md"), formatted=("docs/a.md",))
    assert run.prettier_calls == [
        [*ISOLATED_PRETTIER, "--check", "--", "README.md", "CHANGES.md"],
        [*DOCS_PRETTIER, "--check", "--", "docs/a.md"],
        [*DOCS_PRETTIER, "--write", "--", "docs/a.md"],
        [*DOCS_PRETTIER, "--check", "--", "docs/a.md"],
    ]


def test_gate_surfaces_a_write_failure_in_the_second_group(mixed_config_repo: Path) -> None:
    run = GroupedGateRun(
        ["README.md", "docs/a.md"], failing={"README.md", "docs/a.md"}, failing_writes=frozenset({"docs/a.md"})
    )

    outcome = run_markdown_gate(str(mixed_config_repo), run, PATHSPEC, branch="feature-x")

    assert outcome.checked == ("README.md", "docs/a.md")
    assert outcome.formatted == ("README.md",)
    assert outcome.error == "Prettier write failed (exit code 2) for: docs/a.md"


def test_gate_with_the_fake_prettier_passes_the_isolation_flags(repo: Path) -> None:
    (repo / "notes.md").write_text("changed   \n", encoding="utf-8")

    outcome, prettier_calls = _run(repo)

    assert outcome.formatted == ("notes.md",)
    assert prettier_calls == [
        "prettier --no-config --no-editorconfig --check -- notes.md",
        "prettier --no-config --no-editorconfig --write -- notes.md",
        "prettier --no-config --no-editorconfig --check -- notes.md",
    ]


@pytest.mark.skipif(INSTALLED_PRETTIER is None, reason="no prettier binary is installed")
def test_gate_with_real_prettier_repairs_an_unformatted_file_below_a_strict_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = tmp_path / "parent"
    root = parent / "target"
    root.mkdir(parents=True)
    (parent / ".prettierrc.json").write_text('{"proseWrap": "always", "printWidth": 20}\n', encoding="utf-8")
    checked_git(root, "init", "-q", "-b", "feature-x")
    long_line = "This line is far longer than the twenty columns of the strict parent configuration.\n"
    (root / "notes.md").write_text(f"*   item\n\n{long_line}", encoding="utf-8")
    monkeypatch.setattr(review_markdown_gate, "resolve_installed_prettier", lambda _repo_dir: Path(INSTALLED_PRETTIER))

    outcome = run_markdown_gate(str(root), lambda a: review_loop.run_cmd(a, cwd=str(root), check=False), PATHSPEC)

    assert outcome == MarkdownGateOutcome(checked=("notes.md",), formatted=("notes.md",))
    assert (root / "notes.md").read_text(encoding="utf-8") == f"- item\n\n{long_line}"
