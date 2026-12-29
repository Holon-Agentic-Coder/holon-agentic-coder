import io
import json
import pathlib
import subprocess
import sys
import tempfile
import uuid
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor import calibration_format
from sandbox_executor.entrypoint import planner
from sandbox_executor.flow import stage_conflicts
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.turns import TurnResult

from tests.leak_assertions import assert_no_fragment, make_gh_probe


class TestPlanner:
    def test_get_file_structure(self, tmp_path):
        (tmp_path / "dir1").mkdir()
        (tmp_path / "dir1" / "file1.py").write_text("print('hello')")
        (tmp_path / "dir2").mkdir()
        (tmp_path / ".git").mkdir()
        (tmp_path / "dir1" / ".hidden").write_text("hidden")

        structure = planner.get_file_structure(str(tmp_path))
        assert "dir1/" in structure
        assert "file1.py" in structure
        assert ".git" not in structure
        assert ".hidden" not in structure

    def test_parse_metrics(self):
        content = """
# Plan

| metric              | value                 |
|---------------------|-----------------------|
| p_success_pred      | 0.85                  |
| entropy_pred        | 2.1                   |
| impact_pred         | 1.0                   |
| cost_pred           | 0.4                   |
| learning_value_pred | 3.5                   |
| ev_pred             | 4.2                   |
"""
        metrics = planner.parse_metrics(content)
        assert metrics.get("p_success") == 0.85
        assert metrics.get("entropy") == 2.1
        assert metrics.get("impact") == 1.0
        assert metrics.get("cost") == 0.4
        assert metrics.get("learning_value") == 3.5

    def test_parse_metrics_prefers_overall_section_over_step_tables(self):
        content = """
# Plan

## Overall Plan Metrics

| metric              | value |
| ------------------- | ----- |
| p_success_pred      | 0.80  |
| entropy_pred        | 5.8   |
| impact_pred         | 85.0  |
| cost_pred           | 16.0  |
| learning_value_pred | 4.0   |
| ev_pred             | 52.26 |

### Strategy Rationale

Subsections of the overall section are still in scope.

## Proposed Steps

### Step 5

#### Metrics

| metric              | value |
| ------------------- | ----- |
| p_success_pred      | 0.9   |
| entropy_pred        | 0.4   |
| impact_pred         | 10.0  |
| cost_pred           | 2.0   |
| learning_value_pred | 1.0   |
| ev_pred             | 7.38  |
"""
        metrics = planner.parse_metrics(content)
        assert metrics.get("p_success") == 0.80
        assert metrics.get("entropy") == 5.8
        assert metrics.get("impact") == 85.0
        assert metrics.get("cost") == 16.0
        assert metrics.get("learning_value") == 4.0
        assert metrics.get("ev") == 52.26

    def test_parse_metrics_overall_section_at_end_of_document(self):
        content = """
# Plan

### Step 1 Metrics

| metric         | value |
| -------------- | ----- |
| impact_pred    | 3.0   |

## Overall Plan Metrics

| metric         | value |
| -------------- | ----- |
| impact_pred    | 42.0  |
"""
        metrics = planner.parse_metrics(content)
        assert metrics == {"impact": 42.0}

    def test_load_metrics_config(self, tmp_path):
        tmp_dir = str(tmp_path)
        config = planner.load_metrics_config(tmp_dir)
        assert config["lambda"] == 0.3
        assert config["mu"] == 0.5

        metrics_dir = tmp_path / "holon-config" / "metrics"
        metrics_dir.mkdir(parents=True)
        ev_file = metrics_dir / "ev_config.json"
        ev_file.write_text(json.dumps({"lambda": 0.4, "mu": 0.6}))

        config2 = planner.load_metrics_config(tmp_dir)
        assert config2["lambda"] == 0.4
        assert config2["mu"] == 0.6

        ev_file.write_text("not valid json")
        config3 = planner.load_metrics_config(tmp_dir)
        assert config3["lambda"] == 0.3
        assert config3["mu"] == 0.5

        ev_file.write_text(json.dumps({"lambda": 0.2}))
        config4 = planner.load_metrics_config(tmp_dir)
        assert config4["lambda"] == 0.2
        assert config4["mu"] == 0.5

        ev_file.write_text(json.dumps({"lambda": "abc", "mu": 0.5}))
        config5 = planner.load_metrics_config(tmp_dir)
        assert config5["lambda"] == 0.3
        assert config5["mu"] == 0.5

        ev_file.write_text(json.dumps({"lambda": -1.0, "mu": 2.0}))
        config6 = planner.load_metrics_config(tmp_dir)
        assert config6["lambda"] == 0.3
        assert config6["mu"] == 0.5


VALID_PLAN = """# Plan for I-12345

- **Plan ID:** P-test

## Overall Plan Metrics

| metric              | value |
| ------------------- | ----- |
| p_success_pred      | 0.8   |
| entropy_pred        | 2.5   |
| impact_pred         | 10.0  |
| cost_pred           | 0.5   |
| learning_value_pred | 0.5   |
| ev_pred             | 6.0   |

### Strategy Rationale

The plan validates the artefact on disk before anything is committed, so a truncated final message cannot lose work.

## Step 1: Add the validator

- **Step Type:** IMPLEMENTATION
- **Implementation:** add a validator module, wire it into the planner entrypoint and cover it with tests that use a
  temporary workspace and a scripted fake agent rather than any real runner process.

| metric         | value |
| -------------- | ----- |
| p_success_pred | 0.9   |
| entropy_pred   | 1.0   |

## Step 2: Document the behaviour

- **Step Type:** DOCUMENTATION
- **Implementation:** describe the incremental write protocol and the stdout fallback warning in the sandbox docs.
"""

PARTIAL_PLAN = VALID_PLAN.replace(
    "### Strategy Rationale\n\nThe plan validates the artefact on disk before anything is committed, "
    "so a truncated final message cannot lose work.\n\n",
    "",
)

INTENT = {
    "branch": "I-12345",
    "intent_id": "I-12345",
    "description": "Test description",
    "goal": "Test goal",
    "entropy_budget": "15.0",
}


class _CallRecorder:
    def __init__(self, side_effect=None, return_value=None):
        self.side_effect = side_effect
        self.return_value = return_value
        self.calls = []

    @property
    def call_args(self):
        return self.calls[-1] if self.calls else None

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.side_effect is not None:
            return self.side_effect(*args, **kwargs)
        return self.return_value


class _FakeRunner:
    def __init__(self, build_cmd):
        self.build_cmd = build_cmd
        self.cleanup_ephemeral_credentials = _CallRecorder()

    def validate(self):
        return None

    def get_version(self):
        return "1.0.0"


@dataclass(frozen=True)
class _PlannerOverrides:
    env: Any = None
    build_cmd: Any = None
    intent: Any = None
    template: Any = None


class _PlannerHarness:
    def __init__(self, testcase, agent_turns, model="gemini", **overrides: Any):
        given = _PlannerOverrides(**overrides)
        self.testcase = testcase
        self.intent = INTENT if given.intent is None else given.intent
        self.template = given.template or "Template {intent_json} {plan_id} {safe_model}"
        self.build_cmd = given.build_cmd or (lambda model, pf, inf, prompt: ["pi", "-p", "--model", model, prompt])
        self.agent_turns = list(agent_turns)
        self.model = model
        self.env = given.env or {}
        self.git_cmds = []
        self.turn_prompts = []
        self.exit_code = None
        self.stdout = ""
        self.stderr = ""
        self.prettier_side_effect = None

    def _fake_run_cmd(self, args, cwd=None, env=None, check=True):
        self.git_cmds.append(list(args))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def _fake_start_branch(self, repo, repo_dir, base_branch, new_branch):
        # why: the host already fetched the base, so the branch is created locally from it
        self.git_cmds.append(["git", "checkout", "-B", new_branch, base_branch])
        self.branch_args = (repo_dir, base_branch, new_branch)

    def _seed_workspace(self):
        ledger = pathlib.Path(self.repo_dir) / "holon-knowledge" / "ledger"
        ledger.mkdir(parents=True, exist_ok=True)
        (ledger / "intents.jsonl").write_text(json.dumps(self.intent) + "\n")
        prompts = pathlib.Path(self.repo_dir) / "holon-config" / "prompts"
        prompts.mkdir(parents=True, exist_ok=True)
        (prompts / "planner.template.md").write_text(self.template)

    def _fake_run_turn(self, cmd, **kwargs):
        self.turn_prompts.append(cmd[-1])
        if self.testcase is not None:
            self.testcase.assertTrue(self.agent_turns, "planner ran more agent turns than scripted")
        else:
            assert self.agent_turns, "planner ran more agent turns than scripted"
        return self.agent_turns.pop(0)(cmd, kwargs["watch_path"])

    def run(self):
        self.runner = _FakeRunner(self.build_cmd)
        self.mock_prettier = _CallRecorder(side_effect=self.prettier_side_effect, return_value=None)
        self.tmp = tempfile.TemporaryDirectory()
        self.cleanup = self.tmp.cleanup
        self.repo_dir = self.tmp.name
        ledger = pathlib.Path(self.repo_dir) / "holon-knowledge" / "ledger"
        self.ledger_lines = lambda name: read_merged_rows(str(ledger / name))
        self._seed_workspace()
        out, err = io.StringIO(), io.StringIO()
        with pytest.MonkeyPatch.context() as mp, redirect_stdout(out), redirect_stderr(err):
            workspace_env = {"HOLON_AGENT_KEY": "dummy", "HOLON_TARGET_WORKTREE": self.repo_dir}
            for key, value in {**workspace_env, **self.env}.items():
                mp.setenv(key, value)
            mp.setattr(sys, "argv", ["planner.py", "I-12345/_", "pi-agent", self.model])
            mp.setattr(planner, "get_workspace_dir", lambda *args, **kwargs: self.repo_dir)
            mp.setattr(planner, "start_branch_from_host_fetch", self._fake_start_branch)
            mp.setattr(planner, "get_runner", lambda *args, **kwargs: self.runner)
            mp.setattr(planner, "run_cmd", self._fake_run_cmd)
            mp.setattr(planner, "run_turn", self._fake_run_turn)
            mp.setattr(calibration_format, "repository_prettier_failure", self.mock_prettier)
            mp.setattr(stage_conflicts, "check_and_resolve_stage_conflicts", lambda *args, **kwargs: None)
            try:
                planner.main()
                self.exit_code = 0
            except SystemExit as exc:
                self.exit_code = exc.code
        self.stdout, self.stderr = out.getvalue(), err.getvalue()
        return self

    def committed_plan(self):
        row = self.ledger_lines("plans.jsonl")[0]
        return row, (pathlib.Path(self.repo_dir) / row["plan_file"]).read_text(encoding="utf-8")

    def committed(self):
        n = len(planner.PLANNER_GIT_IDENTITY)
        return any(
            cmd[:n] == list(planner.PLANNER_GIT_IDENTITY) and cmd[n : n + 1] == ["commit"] for cmd in self.git_cmds
        )


REMOTE_GIT_VERBS = {"clone", "fetch", "pull", "push", "ls-remote"}


def remote_git_cmds(cmds):
    return [cmd for cmd in cmds if cmd[:1] == ["git"] and REMOTE_GIT_VERBS & set(cmd[1:3])]


def write_file(content, returncode=0, stdout="", breach=None):
    def turn(cmd, watch_path):
        if content is not None:
            with open(watch_path, "w", encoding="utf-8") as f:
                f.write(content)
        return TurnResult(returncode=returncode, stdout=stdout, breach=breach, stop_reason=None)

    return turn


def append_file(content, returncode=0):
    def turn(cmd, watch_path):
        with open(watch_path, "a", encoding="utf-8") as f:
            f.write(content)
        return TurnResult(returncode=returncode)

    return turn


API_ERROR_LINE = (
    'API Error: 400 {"type":"error","error":{"type":"invalid_request_error","message":"system.2.cache_control.ttl: '
    "a ttl='1h' cache_control block must not come after a ttl='5m' cache_control block\"}}"
)


def stdout_only(stdout, returncode=0):
    return lambda cmd, watch_path: TurnResult(returncode=returncode, stdout=stdout)


@pytest.fixture
def clone_leak_env(monkeypatch):
    sample = make_gh_probe()
    for name in ("GH_TOKEN", "HOLON_AGENT_KEY", "HOLON_MITM_WEB_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", sample)
    url = f"https://x-access-token:{sample}@github.com/myorg/myrepo.git"
    argv = ["git", "clone", "--branch", "I-1792762862-x/_", "--single-branch", "--depth", "1", url, "."]
    failed = SimpleNamespace(
        returncode=128,
        stdout=f"Cloning into '.' from {url}",
        stderr=f"fatal: unable to access '{url}/': The requested URL returned error: 403",
    )
    return sample, argv, failed


def test_run_cmd_clone_echo_and_failure_carry_no_token_fragment(clone_leak_env, capsys, monkeypatch):
    sample, argv, failed = clone_leak_env
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: failed)
    with pytest.raises(SystemExit):
        planner.run_cmd(argv, check=True)
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert_no_fragment(output, sample)
    assert "Running: git clone --branch I-1792762862-x/_ --single-branch" in output
    assert "github.com/myorg/myrepo.git" in output
    assert "returned error: 403" in output


def _fake_provider_value() -> str:
    # why: assembled at runtime so no provider-shaped literal is committed
    return "sk" + "-ant-" + "oat01-" + uuid.uuid4().hex + uuid.uuid4().hex


def test_agent_cmd_echo_masks_settings_json_before_truncation():
    value = _fake_provider_value()
    settings_blob = json.dumps({"env": {"CLAUDE_CODE_OAUTH_TOKEN": value}})
    argv = ["claude", "--model", "claude-opus-5-5", "--settings", settings_blob, "-p", "x" * 500]
    shown = planner.format_agent_cmd_for_display(argv)
    assert_no_fragment(shown, value)
    assert shown.startswith("claude --model claude-opus-5-5 --settings <redacted> -p ")
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in shown
    assert shown.endswith("x" * 100 + "...")


def test_agent_cmd_echo_masks_bare_provider_value_in_long_arg():
    value = _fake_provider_value()
    # why: the value straddles the 100-character clamp, the case a truncate-then-redact order leaks
    argv = ["pi", "-p", "a" * 90 + value]
    shown = planner.format_agent_cmd_for_display(argv)
    assert_no_fragment(shown, value)
    assert shown.startswith("pi -p " + "a" * 90)


@pytest.mark.parametrize("agent_fails", [False, True], ids=["agent_ok", "agent_fails_echoing_value"])
def test_planner_main_agent_echo_carries_no_settings_value(agent_fails):
    value = _fake_provider_value()
    settings_blob = json.dumps({"env": {"CLAUDE_CODE_OAUTH_TOKEN": value}})
    # why: a failing agent writes no plan file and no stdout, which routes main() to the stdout/stderr dump
    turn = (
        (lambda cmd, watch_path: TurnResult(returncode=1, stdout="", stderr=f"auth rejected for {value}"))
        if agent_fails
        else write_file(VALID_PLAN)
    )
    h = _PlannerHarness(
        None,
        [turn],
        model="claude-opus-5-5",
        build_cmd=lambda model, pf, inf, prompt: ["claude", "--settings", settings_blob, "-p", prompt],
    ).run()
    try:
        combined = h.stdout + h.stderr
        assert "Running command: claude --settings " in combined
        if agent_fails:
            assert "Error: agent command failed or returned empty. code=1" in combined
        assert_no_fragment(combined, value)
    finally:
        h.cleanup()


def test_render_placeholders_plan_path() -> None:
    assert planner.render_placeholders("plans/{plan_id}.md", {"plan_id": "P-1793241058-a-b"}) == (
        "plans/P-1793241058-a-b.md"
    )


@pytest.mark.parametrize(("template", "expected"), [("x {plan_id y", "x P-1 y"), ("x {plan_id", "x P-1")])
def test_render_placeholders_unmatched_brace(template: str, expected: str) -> None:
    assert planner.render_placeholders(template, {"plan_id": "P-1"}) == expected


def test_render_placeholders_order_independent() -> None:
    values = {"plan_id": "P-1", "agent": "claude", "date": "2026-10-29"}
    template = "{plan_id} {plan_id {agent}/{date} plans/{plan_id}.md"
    forward = planner.render_placeholders(template, values)
    reverse = planner.render_placeholders(template, dict(reversed(list(values.items()))))
    assert forward == reverse == "P-1 P-1 claude/2026-10-29 plans/P-1.md"


def test_render_placeholders_inserts_values_literally() -> None:
    literal = "{agent} \\1 \\g<0> \\n {plan_id"
    rendered = planner.render_placeholders("[{description}] {agent}", {"description": literal, "agent": "claude"})
    assert rendered == f"[{literal}] claude"


def test_render_placeholders_leaves_unknown_and_prose_braces() -> None:
    template = "{plan_identifier} {unknown} {standard | elevated} {"
    assert planner.render_placeholders(template, {"plan_id": "P-1"}) == template
    assert planner.render_placeholders(template, {}) == template
