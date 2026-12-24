import io
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint import executor
from sandbox_executor.entrypoint.conflict_resolver_verify import Verdict
from sandbox_executor.entrypoint.executor import seams
from sandbox_executor.entrypoint.test_failure_classify import RerunResult
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.turns import TurnResult

from tests.git_global_isolation import isolate_git_global_config
from tests.process_helpers import checked_git

# why: autouse fixtures apply only where their name is imported, so importers opt in by importing them by name
# why: pytest collects a TestCase subclass once per importing module, so shared harnesses are plain mixins


def _turn_via_run_cmd(cmd, **kwargs):
    # why: tests that fake run_cmd keep faking the agent; the real supervisor is covered in test_turn_supervisor.py
    res = seams.run_cmd(cmd, cwd=kwargs.get("cwd"), check=False)
    stdout = res.stdout if isinstance(getattr(res, "stdout", None), str) else ""
    stderr = res.stderr if isinstance(getattr(res, "stderr", None), str) else ""
    returncode = res.returncode if isinstance(getattr(res, "returncode", None), int) else 0
    return TurnResult(returncode=returncode, stdout=stdout, stderr=stderr)


@pytest.fixture(autouse=True)
def _agent_turns_use_run_cmd(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(seams, "run_turn", _turn_via_run_cmd)


@pytest.fixture(autouse=True)
def _workspace_is_mounted(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory):
    monkeypatch.setattr(seams, "workspace_mounted", lambda *args, **kwargs: True)
    isolate_git_global_config(monkeypatch, tmp_path_factory.mktemp("git-global"))


def _validate_stub(repo, repo_dir, plan_branch):
    return "tip-sha"


_REMOTE_GIT_VERBS = {"clone", "fetch", "pull", "push", "ls-remote", "remote"}


def _remote_git_cmds(cmds) -> list:
    return [cmd for cmd in cmds if cmd[:1] == ["git"] and _REMOTE_GIT_VERBS & set(cmd[1:3])]


def _cuts_branch(args) -> bool:
    return list(args[:3]) == ["git", "checkout", "-b"]


# why: GitHub push protection refuses any contiguous vendor-format secret, so fakes splice a filler after the prefix
_FAKE_FILLER = "NOTREAL_not-a-live-key_"


def _fake_token(prefix: str, body: str = "9f3Aq7ZxR2tKp8Wm") -> str:
    return prefix + _FAKE_FILLER + body


def _add_all_kinds(cmds) -> set[str]:
    kinds = set()
    for cmd in cmds:
        if cmd[:3] == ["git", "add", "-A"] and "--" not in cmd:
            kinds.add("unscoped")
        if cmd[:3] == ["git", "add", "-A"] and ":(exclude)holon-knowledge/ledger/executions.jsonl" in cmd:
            kinds.add("salvage")
    return kinds


def _superseded_bound_then_redact(stream: str, budget: int) -> str:
    # why: the pipeline as shipped at 38fe087, kept so F-IT8-1 counter-examples still leak against it
    from sandbox_executor.entrypoint.executor import (
        _TRUNCATION_MARKER_RESERVE,
        redact_agent_secrets,
        redact_env_literals,
    )

    tail = redact_env_literals(stream).encode("utf-8")[-(budget - _TRUNCATION_MARKER_RESERVE) :]
    newline_at = tail.find(b"\n")
    tail = tail[newline_at + 1 :] if 0 <= newline_at < len(tail) - 1 else b""
    text = redact_agent_secrets(tail.decode("utf-8", errors="replace"))
    notice = f"[Agent output truncated: 0 bytes dropped; showing tail {len(text.encode('utf-8'))} bytes]\n"
    return notice + text


def _exact_filler(total_bytes: int, tag: str) -> str:
    lines, rem = divmod(total_bytes, 13)
    block = "".join(f"{tag}{i:08d}\n" for i in range(lines))
    if rem:
        block += "y" * (rem - 1) + "\n"
    assert len(block) == total_bytes, (len(block), total_bytes)
    return block


def _boundary_cut_offsets(cred: str, secret: str) -> list[int]:
    offsets = {0, 1, len(cred) - 1}
    for idx, ch in enumerate(cred):
        if ch in (":", '"'):
            offsets.add(idx)
        if ch == "\n":
            if idx > 0:
                offsets.add(idx - 1)
            offsets.add(idx)
            if idx + 1 < len(cred):
                offsets.add(idx + 1)
            cur = idx + 1
            while cur < len(cred) and cred[cur].isspace():
                offsets.add(cur)
                cur += 1
            if cur < len(cred):
                offsets.add(cur)
    secret_start = cred.find(secret)
    if secret_start != -1:
        offsets.add(secret_start)
        offsets.add(secret_start + len(secret) // 2)
        offsets.add(secret_start + len(secret))
    return sorted(o for o in offsets if 0 <= o < len(cred))


def _assert_supersedes(testcase, rev1, rev2):
    # why: docs/ledger_schema.md reader contract requires a superseding row to repeat every authoritative field
    for key in ("execution_notes", "execution_notes_valid", "elapsed_seconds", "budget_seconds"):
        testcase.assertIn(key, rev1)
    changed = {"status", "summary", "created_at", "ledger_revision"}
    testcase.assertEqual(
        {k: v for k, v in rev1.items() if k not in changed}, {k: v for k, v in rev2.items() if k not in changed}
    )


VALID_NOTES = """# Execution Record: E-test

## Summary

Implemented the plan. {filler}

## Actual Metrics

| metric                | value |
| --------------------- | ----- |
| success_actual        | 1     |
| entropy_actual        | 1.0   |
| impact_actual         | 8.0   |
| cost_actual           | 2.0   |
| learning_value_actual | 2.0   |

## Steps Executed

- Step 1 completed.

## Tests Run

- `uv run pytest` passed.
""".format(filler="Details of the change. " * 10)


class _FakeRunner:
    def __init__(self):
        self.build_cmd_calls = []

    def get_version(self):
        return "1.0.0"

    def validate(self):
        return None

    def build_cmd(self, model, plan_file, intent_file, prompt):
        self.build_cmd_calls.append((model, plan_file, intent_file, prompt))
        return ["agy", prompt]


@dataclass(frozen=True)
class _ExecutorRun:
    commands: list | None = None
    plan_branch: str = "I-456/P-123/_"


def _run_executor_main(tmp_path, plan_row: dict, plan_md: str | None, intent_row: dict, **run: Any) -> list[dict]:
    options = _ExecutorRun(**run)
    commands = options.commands
    runner = _FakeRunner()

    def side_effect(args, cwd=None, **kwargs):
        res = SimpleNamespace(returncode=0, stdout="", stderr="")
        if commands is not None:
            commands.append(list(args))
        if args[:4] == ["git", "diff", "--cached", "--quiet"]:
            res.returncode = 1
        if _cuts_branch(args):
            ledger = os.path.join(cwd, "holon-knowledge/ledger")
            os.makedirs(ledger, exist_ok=True)
            with open(os.path.join(ledger, "plans.jsonl"), "w") as f:
                f.write(json.dumps(plan_row) + "\n")
            with open(os.path.join(ledger, "intents.jsonl"), "w") as f:
                f.write(json.dumps(intent_row) + "\n")
            if plan_md is not None:
                os.makedirs(os.path.join(cwd, "plans"), exist_ok=True)
                with open(os.path.join(cwd, plan_row["plan_file"]), "w") as f:
                    f.write(plan_md)
        return res

    repo = str(tmp_path / "repo")
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("HOLON_TARGET_WORKTREE", repo)
        mp.setattr(seams, "workspace_mounted", lambda *args, **kwargs: True)
        mp.setattr(seams, "run_cmd", side_effect)
        mp.setattr(seams, "get_runner", lambda *args, **kwargs: runner)
        mp.setattr(seams, "validate_mounted_workspace", _validate_stub)
        mp.setattr(sys, "argv", ["executor.py", options.plan_branch, "claude-agent", "claude-opus-5-5"])
        exit_code = 0
        try:
            executor.main()
        except SystemExit as exc:
            exit_code = exc.code
    assert not runner.build_cmd_calls
    ledger = os.path.join(repo, "holon-knowledge/ledger")
    assert read_merged_rows(os.path.join(ledger, "intents.jsonl")) == [intent_row]
    rows = read_merged_rows(os.path.join(ledger, "executions.jsonl"))
    statuses = [r.get("status") for r in rows if r.get("entry_type") == "summary"]
    assert exit_code == (executor.OVER_BUDGET_EXIT_CODE if statuses == ["over_budget"] else 0)
    return rows


class IncrementalNotesHarness:
    def run_executor(self, turns, env=None):
        scripted = list(turns)
        prompts = []
        git_cmds = []

        def fake_run_cmd(args, cwd=None, **kwargs):
            git_cmds.append(list(args))
            if _cuts_branch(args):
                ledger_dir = os.path.join(cwd, "holon-knowledge/ledger")
                os.makedirs(ledger_dir, exist_ok=True)
                with open(os.path.join(ledger_dir, "plans.jsonl"), "w") as f:
                    f.write(json.dumps({"plan_id": "P-123", "intent_branch": "I-456/_", "entropy": 2.0}) + "\n")
            result = SimpleNamespace(returncode=0, stdout="", stderr="")
            # why: #95 empty-diff guard treats notes alone as an empty diff, so the agent also changes a source file
            if args[:3] == ["git", "rev-parse", "HEAD"]:
                result.stdout = "plan-tip-sha\n"
            elif "diff" in args and "--name-only" in args:
                result.stdout = "executions/E-1-agent-model.md\0src/app.py\0"
            return result

        def fake_run_turn(cmd, **kwargs):
            prompts.append(cmd[-1])
            assert scripted, "executor ran more agent turns than scripted"
            return scripted.pop(0)(kwargs["watch_path"])

        runner = _FakeRunner()
        exit_code = 0
        stdout, stderr = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory(prefix="sandbox_executor_test_") as tmp_dir:
            with pytest.MonkeyPatch.context() as mp:
                mp.setenv("HOLON_TARGET_WORKTREE", tmp_dir)
                for key, value in (env or {}).items():
                    mp.setenv(key, value)
                mp.setattr(seams, "run_cmd", fake_run_cmd)
                mp.setattr(seams, "run_turn", fake_run_turn)
                mp.setattr(seams, "get_runner", lambda *args, **kwargs: runner)
                mp.setattr(seams, "validate_mounted_workspace", _validate_stub)
                mp.setattr(sys, "argv", ["executor.py", "I-456/P-123/_", "antigravity-agent", "gemini-3.5-flash"])
                mp.setattr(sys, "stdout", stdout)
                mp.setattr(sys, "stderr", stderr)
                try:
                    executor.main()
                except SystemExit as exc:
                    exit_code = exc.code
            entries = read_merged_rows(os.path.join(tmp_dir, "holon-knowledge/ledger/executions.jsonl"))
        return {
            "exit_code": exit_code,
            "entries": entries,
            "prompts": prompts,
            "git_cmds": git_cmds,
            "stdout": stdout.getvalue(),
            "stderr": stderr.getvalue(),
        }

    @staticmethod
    def write_notes(content, **turn_fields):
        def turn(path):
            if content is not None:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "a", encoding="utf-8") as f:
                    f.write(content)
            return TurnResult(**{"returncode": 0, **turn_fields})

        return turn


class GitRemoteHarness:
    def _create_bare_remote_with_plan(self, base_dir: str, plan_branch: str) -> tuple[str, str]:
        bare_dir = os.path.join(base_dir, "bare_remote.git")
        subprocess.run(["git", "init", "--bare", "-b", "main", bare_dir], check=True, capture_output=True)
        seed_dir = os.path.join(base_dir, "seed_repo")
        subprocess.run(["git", "init", "-b", "main", seed_dir], check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Seed User"], cwd=seed_dir, check=True)
        subprocess.run(["git", "config", "user.email", "seed@example.com"], cwd=seed_dir, check=True)

        src_dir = os.path.join(seed_dir, "src")
        os.makedirs(src_dir, exist_ok=True)
        with open(os.path.join(src_dir, "codebase.py"), "w") as f:
            f.write("# Original codebase file\ndef app(): pass\n")

        ledger_dir = os.path.join(seed_dir, "holon-knowledge/ledger")
        os.makedirs(ledger_dir, exist_ok=True)
        with open(os.path.join(ledger_dir, "plans.jsonl"), "w") as f:
            f.write(
                json.dumps(
                    {
                        "plan_id": "P-123",
                        "intent_branch": "I-456/_",
                        "entropy": 2.0,
                        "entropy_budget": 5.0,
                    }
                )
                + "\n"
            )
        with open(os.path.join(ledger_dir, "intents.jsonl"), "w") as f:
            f.write(json.dumps({"branch": "I-456/_", "slug": "intent-456"}) + "\n")

        subprocess.run(["git", "add", "-A"], cwd=seed_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "initial plan commit"], cwd=seed_dir, check=True, capture_output=True)
        subprocess.run(["git", "branch", "-M", plan_branch], cwd=seed_dir, check=True, capture_output=True)
        subprocess.run(["git", "remote", "add", "origin", bare_dir], cwd=seed_dir, check=True, capture_output=True)
        subprocess.run(["git", "push", "-u", "origin", plan_branch], cwd=seed_dir, check=True, capture_output=True)

        tip_res = subprocess.run(["git", "rev-parse", "HEAD"], cwd=seed_dir, capture_output=True, text=True, check=True)
        plan_tip = tip_res.stdout.strip()
        return bare_dir, plan_tip

    def _clone_workspace(self, base_dir: str, bare_dir: str, plan_branch: str) -> str:
        workspace_dir = os.path.join(base_dir, "workspace")
        subprocess.run(
            ["git", "clone", "--branch", plan_branch, bare_dir, workspace_dir],
            check=True,
            capture_output=True,
        )
        return workspace_dir


def _git_without_command_trace(repo_dir: Path | str) -> Callable[[list[str]], str]:
    return lambda args: checked_git(repo_dir, *args, strip=False)


class PlanTipRepo:
    def __init__(self, root: Path, files: Mapping[str, str], branch: str) -> None:
        self.root = root
        self.git = _git_without_command_trace(root)
        checked_git(root, "init", "-q", "-b", branch)
        for relative, content in files.items():
            self.write(relative, content)
        self.commit_as_plan_tip()

    def commit_as_plan_tip(self) -> None:
        checked_git(self.root, "add", "-A")
        checked_git(self.root, "commit", "-q", "-m", "plan tip")
        self.plan_tip = checked_git(self.root, "rev-parse", "HEAD")

    def configure(self, settings: Mapping[str, str]) -> None:
        for name, value in settings.items():
            checked_git(self.root, "config", name, value)

    def write(self, relative: str, content: str) -> None:
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def append(self, relative: str, content: str) -> int:
        target = self.root / relative
        target.write_text(target.read_text(encoding="utf-8") + content, encoding="utf-8")
        return len(target.read_text(encoding="utf-8").splitlines())

    def execution(self, **intent: Any) -> SimpleNamespace:
        return SimpleNamespace(
            repo_dir=str(self.root),
            plan_tip=self.plan_tip,
            intent_data=intent,
            exec_status="success",
            args=SimpleNamespace(agent_name="fake-agent", model_name="fake-model"),
        )

    def replace(self, relative: str, old: str, new: str) -> None:
        target = self.root / relative
        content = target.read_text(encoding="utf-8")
        assert old in content
        target.write_text(content.replace(old, new), encoding="utf-8")

    def listing(self) -> list[str]:
        entries = (entry.relative_to(self.root) for entry in self.root.rglob("*"))
        return sorted(entry.as_posix() for entry in entries if entry.parts[0] != ".git")


class RepairTurnFake:
    def __init__(self, repair: Callable[[], Any] = lambda: None, verdict: Verdict | None = None) -> None:
        self.prompts: list[str] = []
        self._repair = repair
        self._verdict = verdict

    def __call__(self, repo_dir: str, agent_name: str, model_name: str, prompt: str) -> Verdict | None:
        self.prompts.append(prompt)
        self._repair()
        return self._verdict


class SessionFake:
    def __init__(
        self,
        returncode: int = 0,
        stdout: str = "",
        failure: Exception | None = None,
        results: Sequence[tuple[int, str]] = (),
    ) -> None:
        self.argument_lists: list[list[str]] = []
        self.working_directories: list[str] = []
        self.timeouts: list[float] = []
        self.copy_contents: list[str] = []
        self._results = list(results) or [(returncode, stdout)]
        self._failure = failure

    def __call__(
        self, argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> subprocess.CompletedProcess[str]:
        self.argument_lists.append(argv)
        self.working_directories.append(cwd)
        self.timeouts.append(timeout)
        self.copy_contents.append(Path(cwd, argv[-1].split("::")[0]).read_text(encoding="utf-8"))
        if self._failure is not None:
            raise self._failure
        returncode, stdout = self._results[min(len(self.argument_lists), len(self._results)) - 1]
        return subprocess.CompletedProcess(argv, returncode, stdout, "")


class PlanTipRunFake:
    def __init__(self, result: RerunResult, by_ids: Mapping[tuple[str, ...], RerunResult] | None = None) -> None:
        self.result = result
        self.by_ids = dict(by_ids or {})
        self.received_ids: list[tuple[str, ...]] = []
        self.sessions: list[Callable[..., Any]] = []

    def snapshot(self, worktree: str, plan_tip: str, session: Callable[..., Any]) -> "PlanTipRunFake":
        self.sessions.append(session)
        return self

    def __call__(self, failing_ids: tuple[str, ...]) -> RerunResult:
        self.received_ids.append(failing_ids)
        return self.by_ids.get(failing_ids, self.result)
