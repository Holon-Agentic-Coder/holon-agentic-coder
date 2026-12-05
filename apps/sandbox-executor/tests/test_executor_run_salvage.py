"""Tests for ``entrypoint/executor/run.py`` partial-work salvage, no-push and resume on a failed execution."""

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
from sandbox_executor.budgets import BudgetBreach
from sandbox_executor.entrypoint import executor
from sandbox_executor.entrypoint.executor import seams
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.turns import TurnResult

from tests.executor_fixtures import (
    VALID_NOTES,
    _agent_turns_use_run_cmd,  # noqa: F401  (autouse fixture)
    _workspace_is_mounted,  # noqa: F401  (autouse fixture)
)
from tests.repo_templates import copy_template, finish_template

_PLAN = "I-456/P-123/_"


def _git(cwd: str, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


class _FakeRunner:
    def validate(self) -> None:
        return None

    def get_version(self) -> str:
        return "1.0.0"

    def build_cmd(self, _model: str, _pf: object, _inf: object, prompt: str) -> list[str]:
        return ["agy", prompt]


@pytest.fixture(scope="module")
def _salvage_template(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    template = tmp_path_factory.mktemp("sandbox_salvage_template")
    bare = os.path.join(str(template), "origin.git")
    seed = os.path.join(str(template), "seed")
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", bare], check=True)
    _git(bare, "config", "core.hooksPath", os.path.join(bare, "hooks"))
    subprocess.run(["git", "init", "-q", "-b", "main", seed], check=True)
    files = {
        ".gitignore": "*.ignored\n",
        "src/codebase.py": "def app(): pass\n",
        "src/obsolete.py": "OLD = 1\n",
        "holon-knowledge/ledger/plans.jsonl": json.dumps(
            {"plan_id": "P-123", "intent_branch": "I-456/_", "entropy": 2.0, "entropy_budget": 5.0}
        )
        + "\n",
        "holon-knowledge/ledger/intents.jsonl": json.dumps({"branch": "I-456/_", "slug": "intent-456"}) + "\n",
    }
    for rel, content in files.items():
        os.makedirs(os.path.dirname(os.path.join(seed, rel)) or seed, exist_ok=True)
        with open(os.path.join(seed, rel), "w") as f:
            f.write(content)
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "plan")
    _git(seed, "push", "-q", bare, f"HEAD:refs/heads/{_PLAN}")
    plan_tip = _git(seed, "rev-parse", "HEAD").strip()
    finish_template(template)
    return template, plan_tip


class TestExecutorPartialWorkSalvage:
    PLAN = _PLAN

    @pytest.fixture(autouse=True)
    def _setup_salvage(
        self,
        _salvage_template: tuple[Path, str],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        template_path, self.plan_tip = _salvage_template
        self.root = str(tmp_path)
        copy_template(template_path, tmp_path)
        self.bare = os.path.join(self.root, "origin.git")
        self.seed = os.path.join(self.root, "seed")
        self.workspace = ""
        self.runs = 0
        self._monkeypatch = monkeypatch

    @staticmethod
    def git(cwd: str, *args: str) -> str:
        return _git(cwd, *args)

    @staticmethod
    def dirty_turn(workspace: str, path: str) -> None:
        with open(os.path.join(workspace, "src/codebase.py"), "a") as f:
            f.write("def added(): pass\n")
        os.remove(os.path.join(workspace, "src/obsolete.py"))
        with open(os.path.join(workspace, "src/new_module.py"), "w") as f:
            f.write("NEW = 1\n")
        with open(os.path.join(workspace, "scratch.ignored"), "w") as f:
            f.write("ignored\n")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(VALID_NOTES)

    def run_main(self, first_turn, *, extra_args=(), breach=None, returncode=0):
        self.runs += 1
        workspace = os.path.join(self.root, f"workspace-{self.runs}")
        self.git(self.root, "clone", "-q", "--branch", self.PLAN, self.bare, workspace)
        self.workspace = workspace
        prompts = []

        def fake_run_turn(cmd, **kwargs):
            prompts.append(cmd[-1])
            if len(prompts) == 1:
                first_turn(workspace, kwargs["watch_path"])
                return TurnResult(returncode=returncode, breach=breach)
            return TurnResult(returncode=0)

        runner = _FakeRunner()
        real_time = time.time
        stderr = io.StringIO()
        code = 0
        with self._monkeypatch.context() as mp, contextlib.redirect_stdout(io.StringIO()):
            mp.setenv("HOLON_TARGET_WORKTREE", workspace)
            mp.setattr(seams, "run_turn", fake_run_turn)
            mp.setattr(seams, "get_runner", lambda *_args, **_kwargs: runner)
            mp.setattr(time, "time", lambda: real_time() + 1000 * self.runs)
            mp.setattr(sys, "argv", ["executor.py", self.PLAN, "antigravity-agent", "gemini-3.5-flash", *extra_args])
            mp.setattr(sys, "stderr", stderr)
            try:
                executor.main()
            except SystemExit as exc:
                code = exc.code
        return code, stderr.getvalue(), prompts

    def exec_branches(self):
        out = self.git(self.workspace, "for-each-ref", "--format=%(refname:short)", "refs/heads/I-456/P-123/")
        return sorted(b for b in out.split() if "/E-" in b)

    def origin_exec_branches(self):
        out = self.git(self.bare, "for-each-ref", "--format=%(refname:short)", "refs/heads/I-456/P-123/")
        return sorted(b for b in out.split() if "/E-" in b)

    def host_push(self, branch):
        self.git(self.workspace, "push", "-q", self.bare, f"{branch}:refs/heads/{branch}")

    def summary(self, branch):
        rows = read_merged_rows_at_ref(str(self.workspace), branch, "executions.jsonl")
        return [r for r in rows if r.get("entry_type") == "summary"][-1]

    def files_in(self, commit):
        return set(self.git(self.workspace, "show", "--name-only", "--format=", commit).split())

    def subject(self, commit):
        return self.git(self.workspace, "log", "-1", "--format=%s", commit).strip()

    def assert_salvaged(self, branch):
        assert "failed for plan" in self.subject(branch)
        assert "partial work (failed) for plan" in self.subject(f"{branch}~1")
        assert self.git(self.workspace, "rev-parse", f"{branch}~2").strip() == self.plan_tip
        partial = self.files_in(f"{branch}~1")
        assert partial == {"src/codebase.py", "src/obsolete.py", "src/new_module.py"}
        failure = self.files_in(branch)
        assert "holon-knowledge/ledger/pending/executions/I-456.jsonl" in failure
        assert all(f.startswith(("executions/", "holon-knowledge/ledger/")) for f in failure)
        tree = self.git(self.workspace, "ls-tree", "-r", "--name-only", branch).split()
        assert "scratch.ignored" not in tree
        assert "src/obsolete.py" not in tree
        row = self.summary(branch)
        assert row["status"] == "failure"
        assert row["partial_head"] == self.git(self.workspace, "rev-parse", f"{branch}~1").strip()

    def test_agent_exit_one_salvages_dirty_tree_into_partial_work_commit(self):
        code, _stderr, _ = self.run_main(self.dirty_turn, returncode=1)
        assert code == 0
        [branch] = self.exec_branches()
        self.assert_salvaged(branch)

    def test_agent_commits_with_clean_tree_record_the_agent_head(self):
        def committing_agent(workspace, path):
            self.dirty_turn(workspace, path)
            os.remove(os.path.join(workspace, "scratch.ignored"))
            self.git(workspace, "add", "src")
            self.git(workspace, "commit", "-q", "-m", "step 1")

        self.run_main(committing_agent, breach=BudgetBreach("execute", "stage", 2700, 2700))
        [branch] = self.exec_branches()
        assert self.subject(f"{branch}~1") == "step 1"
        author = self.git(self.workspace, "log", "-1", "--format=%ae", f"{branch}~1").strip()
        assert author == executor.EXECUTOR_GIT_EMAIL
        assert self.summary(branch)["partial_head"] == self.git(self.workspace, "rev-parse", f"{branch}~1").strip()

    def test_success_path_configures_the_identity_before_the_agent_and_has_one_completed_commit(self):
        seen = {}

        def probe(workspace, path):
            seen["email"] = self.git(workspace, "config", "--global", "user.email").strip()
            seen["name"] = self.git(workspace, "config", "--global", "user.name").strip()
            seen["local"] = subprocess.run(
                ["git", "config", "--local", "user.email"], cwd=workspace, capture_output=True, text=True
            ).stdout.strip()
            seen["branch"] = self.git(workspace, "rev-parse", "--abbrev-ref", "HEAD").strip()
            self.dirty_turn(workspace, path)

        code, _stderr, _ = self.run_main(probe)
        assert seen["email"] == executor.EXECUTOR_GIT_EMAIL
        assert seen["name"] == executor.EXECUTOR_GIT_NAME
        assert seen["local"] == ""
        assert re.search(r"^I-456/P-123/E-\d+-ANA-G3\.5F/_$", seen["branch"])
        assert code == 0
        [branch] = self.exec_branches()
        log = self.git(self.workspace, "log", "--format=%s", f"{self.plan_tip}..{branch}").splitlines()
        assert len(log) == 1
        assert "completed for plan" in log[0]
        assert "partial_head" not in self.summary(branch)
        assert "scratch.ignored" not in self.git(self.workspace, "ls-tree", "-r", "--name-only", branch).split()

    def _reject_pushes(self):
        hook = os.path.join(self.bare, "hooks", "pre-receive")
        with open(hook, "w") as f:
            f.write("#!/bin/sh\necho 'push refused by test hook' >&2\nexit 1\n")
        os.chmod(hook, 0o755)

    def test_failed_run_commits_locally_and_never_pushes(self):
        self._reject_pushes()
        code, stderr, _ = self.run_main(self.dirty_turn, breach=BudgetBreach("execute", "stage", 2700, 2700))
        assert code == 1
        [branch] = self.exec_branches()
        self.assert_salvaged(branch)
        assert self.origin_exec_branches() == []
        assert "push refused by test hook" not in stderr
        assert "was refused" not in stderr

    def test_salvaged_commit_is_kept_when_the_failure_commit_has_nothing_staged(self, monkeypatch: pytest.MonkeyPatch):
        def code_only(workspace, _path):
            with open(os.path.join(workspace, "src/codebase.py"), "a") as f:
                f.write("def added(): pass\n")

        def failing_append(_path):
            raise OSError("ledger unavailable")

        monkeypatch.setattr(seams, "atomic_ledger_append", failing_append)
        _code, _stderr, _ = self.run_main(code_only, returncode=1)
        [branch] = self.exec_branches()
        assert "partial work (failed) for plan" in self.subject(branch)
        assert self.git(self.workspace, "rev-parse", f"{branch}~1").strip() == self.plan_tip
        assert self.files_in(branch) == {"src/codebase.py"}

    def _failed_branch_with_partial_head(self):
        self.run_main(self.dirty_turn, breach=BudgetBreach("execute", "stage", 2700, 2700))
        [branch] = self.exec_branches()
        self.host_push(branch)
        return branch, self.summary(branch)["partial_head"]

    def test_resume_cuts_the_new_branch_from_a_descending_partial_head(self):
        failed, partial_head = self._failed_branch_with_partial_head()
        seen = {}

        def continue_turn(workspace, path):
            seen["deleted"] = not os.path.exists(os.path.join(workspace, "src/obsolete.py"))
            with open(os.path.join(workspace, "src/new_module.py"), "a") as f:
                f.write("MORE = 2\n")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(VALID_NOTES)

        code, stderr, prompts = self.run_main(continue_turn, extra_args=(failed,))
        assert seen == {"deleted": True}
        assert code == 0, stderr
        [new] = [b for b in self.exec_branches() if b != failed]
        assert self.git(self.workspace, "rev-parse", f"{new}~1").strip() == partial_head
        assert executor.continuation_note(failed, partial_head) in prompts[0]
        assert self.summary(new)["status"] == "success"

    def test_resume_continues_from_an_unverified_diff_failed_row(self, monkeypatch: pytest.MonkeyPatch):
        def fail_diff(*_args, **_kwargs):
            raise RuntimeError("diff unavailable")

        with monkeypatch.context() as mp:
            mp.setattr("sandbox_executor.git.has_effective_diff", fail_diff)
            self.run_main(self.dirty_turn, returncode=0)
        [failed] = self.exec_branches()
        self.host_push(failed)
        row = self.summary(failed)
        assert (row["status"], row["failure_reason"]) == ("failed", "diff_unverified")
        partial_head = row["partial_head"]

        def continue_turn(workspace, path):
            with open(os.path.join(workspace, "src/new_module.py"), "a") as f:
                f.write("MORE = 2\n")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(VALID_NOTES)

        code, stderr, prompts = self.run_main(continue_turn, extra_args=(failed,))
        assert code == 0, stderr
        [new] = [b for b in self.exec_branches() if b != failed]
        assert self.git(self.workspace, "rev-parse", f"{new}~1").strip() == partial_head
        assert executor.continuation_note(failed, partial_head) in prompts[0]

    def test_nothing_to_salvage_records_no_partial_head_and_its_resume_starts_from_the_plan_tip(self):
        def notes_only(_workspace, path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(VALID_NOTES)

        self.run_main(notes_only, returncode=1)
        [failed] = self.exec_branches()
        assert "partial_head" not in self.summary(failed)
        assert self.git(self.workspace, "rev-parse", f"{failed}~1").strip() == self.plan_tip
        log = self.git(self.workspace, "log", "--format=%s", f"{self.plan_tip}..{failed}")
        assert "partial work" not in log
        self.host_push(failed)
        _code, stderr, prompts = self.run_main(self.dirty_turn, extra_args=(failed,))
        assert f"Starting from the plan tip of {self.PLAN}: no partial_head" in stderr
        [new] = [b for b in self.exec_branches() if b != failed]
        assert self.git(self.workspace, "rev-parse", f"{new}~1").strip() == self.plan_tip
        assert "Continuation:" not in prompts[0]

    def test_resume_from_a_partial_head_off_the_plan_tip_starts_from_the_plan_tip(self):
        failed, _partial_head = self._failed_branch_with_partial_head()
        with open(os.path.join(self.seed, "src/codebase.py"), "a") as f:
            f.write("# plan revision\n")
        self.git(self.seed, "commit", "-q", "-am", "plan revision")
        self.git(self.seed, "push", "-q", self.bare, f"HEAD:refs/heads/{self.PLAN}")
        new_tip = self.git(self.seed, "rev-parse", "HEAD").strip()
        _code, stderr, _ = self.run_main(self.dirty_turn, extra_args=(failed,))
        assert f"Starting from the plan tip of {self.PLAN}: not a descendant of the plan tip" in stderr
        [new] = [b for b in self.exec_branches() if b != failed]
        assert self.git(self.workspace, "rev-parse", f"{new}~1").strip() == new_tip

    def test_resume_refuses_a_branch_outside_the_plan(self):
        _code, stderr, _ = self.run_main(self.dirty_turn, extra_args=("I-9/P-9/E-1-x-y/_",))
        assert "is not an execution branch of this plan" in stderr
