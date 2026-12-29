import json
import logging
import os
import pathlib
import re
import subprocess
import sys
from functools import partial
from typing import NamedTuple

import pytest
from sandbox_executor import preflight, preflight_image_commit, preflight_outage, preflight_output
from sandbox_executor.cli import PACKAGE_LOGGER_NAME, _CurrentStderrHandler, main
from sandbox_executor.cli.preflight import preflight_gate
from sandbox_executor.flow import get_default_checkpoint_path
from sandbox_executor.launcher.coherence import FlowProxyChoice
from sandbox_executor.preflight import PreflightResult, PreflightStatus, run_preflight_probe

from tests.leak_assertions import assert_no_leak, make_probe
from tests.process_helpers import checked_git

_NO_PROXY = FlowProxyChoice(spawn_sidecar=False, attach_running_proxy=False)
_CLI_PROBE = "sandbox_executor.cli.preflight.run_preflight_probe"
_FLOW_GIT_SITES = (
    "sandbox_executor.flow.git_refs.run_git",
    "sandbox_executor.git_ref_helpers.run_git",
    "sandbox_executor.flow.github.pr.run_git",
    "sandbox_executor.flow.stage_conflicts.run_git",
    "sandbox_executor.flow.stages.calibrate.run_git",
    "sandbox_executor.flow.calibrate_sync.run_git",
    "sandbox_executor.flow.stages.review.run_git",
)


@pytest.fixture(autouse=True)
def stub_flow_terminal_gate(monkeypatch):
    # why: faked pipelines have no real pull request, so the gate would flip the exit code
    from sandbox_executor.cli.commands import flow as flow_command

    monkeypatch.setattr(flow_command, "apply_terminal_gate", lambda context, pipeline_exit, result_dict: pipeline_exit)


@pytest.fixture(autouse=True)
def stub_launch_admission(monkeypatch):
    # why: these fresh launches use a scopeless intent, which the real admission check would refuse as an empty scope
    from sandbox_executor.cli.commands import flow as flow_command

    monkeypatch.setattr(flow_command, "refuse_overlapping_launch", lambda args, context: None)


@pytest.fixture(autouse=True)
def stub_runner_image_refresh(monkeypatch):
    # why: these launches remove HOLON_SKIP_PREFLIGHT, so the real refresh would inspect docker images and could rebuild
    from sandbox_executor.cli.commands import flow as flow_command

    monkeypatch.setattr(flow_command, "refresh_stale_runner_image", lambda args, context, agent: None)


class _CallRecorder:
    def __init__(self, return_value=None, side_effect=None, *, stdout: str | None = None, returncode: int = 0):
        self.return_value = return_value
        self.side_effect = side_effect
        self.stdout = stdout
        self.returncode = returncode
        self.calls: list[tuple[tuple, dict]] = []

    @property
    def called(self) -> bool:
        return bool(self.calls)

    @property
    def call_count(self) -> int:
        return len(self.calls)

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if isinstance(self.side_effect, BaseException):
            raise self.side_effect
        if callable(self.side_effect):
            return self.side_effect(*args, **kwargs)
        if self.stdout is not None:
            return subprocess.CompletedProcess(args[0], self.returncode, self.stdout, "")
        return self.return_value


@pytest.fixture
def probe_env(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("HOLON_ROLE", "HOLON_IN_SANDBOX", "HOLON_SKIP_PREFLIGHT", "HOLON_AGENT_SETTINGS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOLON_AGENT_KEY", "sk-test-very-secret-value")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-test-very-secret-value")
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setattr(preflight, "DEFAULT_RETRY_DELAY_SECONDS", 0.0)
    return tmp_path


@pytest.fixture
def cli_logging():
    package_logger = logging.getLogger(PACKAGE_LOGGER_NAME)
    saved_level, saved_handlers = package_logger.level, list(package_logger.handlers)
    package_logger.handlers = [h for h in saved_handlers if not isinstance(h, _CurrentStderrHandler)]
    package_logger.setLevel(logging.NOTSET)
    yield package_logger
    package_logger.handlers = saved_handlers
    package_logger.setLevel(saved_level)


def _result(status: PreflightStatus, agent: str = "antigravity-agent") -> PreflightResult:
    exit_code = 0 if status is PreflightStatus.OK else 1
    return PreflightResult(status, agent, "m", "holon/agent-antigravity", exit_code, output_excerpt="", hint="")


def _run_main(monkeypatch, argv: list[str]) -> int:
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exc_info:
        main()
    return exc_info.value.code


def _env_file_of(cmd):
    return cmd[cmd.index("--env-file") + 1]


def _record_probe(seen):
    def runner_fn(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["env"] = kwargs.get("env")
        if "--env-file" in cmd:
            with open(_env_file_of(cmd), encoding="utf-8") as fh:
                seen["lines"] = fh.read().splitlines()
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="OK\n", stderr="")

    return runner_fn


@pytest.fixture
def flow_repo(probe_env):
    repo = probe_env / "repo"
    ledger_dir = repo / "holon-knowledge" / "ledger"
    ledger_dir.mkdir(parents=True)
    for name in ("intents", "plans", "executions"):
        (ledger_dir / f"{name}.jsonl").write_text(json.dumps({"seed": name}) + "\n", encoding="utf-8")
    intent_file = repo / "intent.json"
    intent_file.write_text(json.dumps({"slug": "preflight-abort", "description": "d", "goal": "g"}), encoding="utf-8")
    checked_git(repo.parent, "init", "-q", str(repo))
    checked_git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "add", ".")
    checked_git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "seed")
    return repo, intent_file


def test_quota_exhausted_probe_aborts_flow_before_stage_one(flow_repo, monkeypatch, capsys):
    repo, intent_file = flow_repo
    monkeypatch.setenv("HOLON_AGENT", "antigravity-agent")
    monkeypatch.setenv("HOLON_MODEL", "gemini-3.8-flash-medium")
    ledger_dir = repo / "holon-knowledge" / "ledger"
    before = {p.name: p.read_bytes() for p in ledger_dir.iterdir()}
    refs_before = checked_git(repo, "for-each-ref", strip=False)
    probe = _CallRecorder(return_value=_result(PreflightStatus.QUOTA_EXHAUSTED))
    intent_stage = _CallRecorder()
    pipeline = _CallRecorder()
    flow_git = _CallRecorder()
    monkeypatch.setattr(_CLI_PROBE, probe)
    monkeypatch.setattr("sandbox_executor.flow.pipeline.run_intent_stage", intent_stage)
    monkeypatch.setattr("sandbox_executor.cli.run_flow_pipeline", pipeline)
    monkeypatch.setattr("sandbox_executor.launcher.coherence.resolve_flow_proxy_choice", lambda *_, **__: _NO_PROXY)
    for target in _FLOW_GIT_SITES:
        monkeypatch.setattr(target, flow_git)
    code = _run_main(monkeypatch, ["holon", "flow", str(intent_file), "--target-worktree", str(repo)])
    assert code == 1
    assert probe.call_count == 1
    assert not intent_stage.called
    assert not pipeline.called
    assert not flow_git.called
    assert checked_git(repo, "branch", "--list", "I-*") == ""
    assert checked_git(repo, "for-each-ref", strip=False) == refs_before
    assert {p.name: p.read_bytes() for p in ledger_dir.iterdir()} == before
    assert not os.path.exists(get_default_checkpoint_path(str(repo), "preflight-abort"))
    assert not (repo / ".holon").exists()
    assert "Aborting before any branch" in capsys.readouterr().err


def test_dry_run_flow_skips_probe(flow_repo, monkeypatch):
    repo, intent_file = flow_repo
    monkeypatch.setenv("HOLON_AGENT", "antigravity-agent")
    monkeypatch.setenv("HOLON_MODEL", "gemini-3.8-flash-medium")
    probe = _CallRecorder()
    pipeline = _CallRecorder(return_value={})
    monkeypatch.setattr(_CLI_PROBE, probe)
    monkeypatch.setattr("sandbox_executor.cli.run_flow_pipeline", pipeline)
    monkeypatch.setattr("sandbox_executor.launcher.coherence.resolve_flow_proxy_choice", lambda *_, **__: _NO_PROXY)
    assert _run_main(monkeypatch, ["holon", "flow", str(intent_file), "--target-worktree", str(repo), "--dry-run"]) == 0
    assert not probe.called
    ctx = pipeline.calls[0][1]["context"]
    assert (ctx.agent, ctx.model) == ("antigravity-agent", "gemini-3.8-flash-medium")


def test_flow_explicit_runner_provenance_is_unchanged(flow_repo, monkeypatch):
    repo, intent_file = flow_repo
    probe = _CallRecorder(return_value=_result(PreflightStatus.OK))
    pipeline = _CallRecorder(return_value={})
    monkeypatch.setattr(_CLI_PROBE, probe)
    monkeypatch.setattr("sandbox_executor.cli.run_flow_pipeline", pipeline)
    monkeypatch.setattr("sandbox_executor.launcher.coherence.resolve_flow_proxy_choice", lambda *_, **__: _NO_PROXY)
    argv = ["holon", "flow", str(intent_file), "--target-worktree", str(repo)]
    assert _run_main(monkeypatch, [*argv, "--agent", "antigravity-agent", "--model", "gemini-3.8-flash-medium"]) == 0
    assert probe.calls[0][0][:2] == ("antigravity-agent", "gemini-3.8-flash-medium")
    ctx = pipeline.calls[0][1]["context"]
    assert (ctx.agent, ctx.model) == ("antigravity-agent", "gemini-3.8-flash-medium")


def _write_checkpoint(repo, stage: str) -> str:
    from sandbox_executor.flow import FlowCheckpoint, FlowContext, FlowStage

    runner = {"agent": "antigravity-agent", "model": "gemini-3.8-flash-medium"}
    ctx = FlowContext(target_worktree=str(repo), intent_data={"slug": "resume"}, **runner)
    path = repo / "resume_checkpoint.json"
    checkpoint = FlowCheckpoint(intent_slug="resume", current_stage=FlowStage(stage), context=ctx)
    path.write_text(json.dumps(checkpoint.to_dict()), encoding="utf-8")
    return str(path)


class _ResumeCase(NamedTuple):
    extra: list[str]
    expected: tuple[str, str]
    agent_source: str
    model_source: str


_CHECKPOINT_SOURCE = "(source: checkpoint, recorded in "
_AGENT_FLAG, _MODEL_FLAG = "(source: flag, --agent)", "(source: flag, --model)"
_CHECKPOINT_RUNNER = ("antigravity-agent", "gemini-3.8-flash-medium")
_CLAUDE_RUNNER = ("claude-agent", "claude-opus-5-5")


@pytest.mark.usefixtures("cli_logging")
@pytest.mark.parametrize(
    "case",
    [
        _ResumeCase(
            ["--agent", "claude-agent", "--model", "claude-opus-5-5"], _CLAUDE_RUNNER, _AGENT_FLAG, _MODEL_FLAG
        ),
        _ResumeCase(["--agent", "claude-agent", "--model", "m-x"], ("claude-agent", "m-x"), _AGENT_FLAG, _MODEL_FLAG),
        _ResumeCase(["--agent", "antigravity"], _CHECKPOINT_RUNNER, _AGENT_FLAG, _CHECKPOINT_SOURCE),
        _ResumeCase([], _CHECKPOINT_RUNNER, _CHECKPOINT_SOURCE, _CHECKPOINT_SOURCE),
    ],
)
def test_resume_with_new_runner_resolves_its_default_model(flow_repo, monkeypatch, capsys, case):
    repo, _ = flow_repo
    monkeypatch.delenv("HOLON_MODEL", raising=False)
    checkpoint = _write_checkpoint(repo, "plan")
    probe = _CallRecorder(return_value=_result(PreflightStatus.OK))
    pipeline = _CallRecorder(return_value={})
    monkeypatch.setattr(_CLI_PROBE, probe)
    monkeypatch.setattr("sandbox_executor.cli.run_flow_pipeline", pipeline)
    monkeypatch.setattr("sandbox_executor.launcher.coherence.resolve_flow_proxy_choice", lambda *_, **__: _NO_PROXY)
    argv = ["holon", "flow", "--checkpoint", checkpoint, "--target-worktree", str(repo), *case.extra]
    assert _run_main(monkeypatch, argv) == 0
    assert probe.calls[0][0][:2] == case.expected
    ctx = pipeline.calls[0][1]["context"]
    assert (ctx.agent, ctx.model) == case.expected
    err = capsys.readouterr().err
    agent_lines = [line for line in err.splitlines() if line.startswith("Agent runner resolved to ")]
    model_lines = [line for line in err.splitlines() if line.startswith("Model resolved to ")]
    assert agent_lines == [line for line in agent_lines if f"to {case.expected[0]} {case.agent_source}" in line]
    assert model_lines == [line for line in model_lines if f"to {case.expected[1]} {case.model_source}" in line]
    assert (len(agent_lines), len(model_lines)) == (1, 1)
    assert "checkpoint or flag" not in err


@pytest.mark.parametrize(
    ("stage", "probed"), [("plan", True), ("execute", True), ("review", True), ("calibrate", False)]
)
def test_resume_probes_only_when_an_agent_stage_remains(flow_repo, monkeypatch, stage, probed):
    repo, _ = flow_repo
    checkpoint = _write_checkpoint(repo, stage)
    probe = _CallRecorder(return_value=_result(PreflightStatus.QUOTA_EXHAUSTED))
    pipeline = _CallRecorder(return_value={})
    monkeypatch.setattr(_CLI_PROBE, probe)
    monkeypatch.setattr("sandbox_executor.cli.run_flow_pipeline", pipeline)
    monkeypatch.setattr("sandbox_executor.launcher.coherence.resolve_flow_proxy_choice", lambda *_, **__: _NO_PROXY)
    code = _run_main(monkeypatch, ["holon", "flow", "--checkpoint", checkpoint, "--target-worktree", str(repo)])
    assert probe.called is probed
    assert code == (1 if probed else 0)
    assert pipeline.called is not probed


def test_checkpoint_without_attribution_resumes_with_legacy_default():
    from sandbox_executor.flow import FlowContext

    ctx = FlowContext.from_dict({"repo_dir": ".", "token_reduce": False})
    assert (ctx.agent, ctx.model) == ("antigravity-agent", "gemini-3.8-flash-medium")


def test_probe_discovers_the_keychain_and_drops_a_stale_holon_agent_key(
    probe_env, monkeypatch, isolated_env_file_dir, fake_keychain
):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("HOLON_AGENT_KEY", make_probe("stale"))
    value = "sk-ant-" + "oat" + make_probe("k")
    fake_keychain.entry = value
    seen = {}
    assert run_preflight_probe("claude-agent", "claude-opus-5-5", runner_fn=_record_probe(seen)).ok
    assert f"CLAUDE_CODE_OAUTH_TOKEN={value}" in seen["lines"]
    assert not any(line.startswith(("HOLON_AGENT_KEY=", "ANTHROPIC_API_KEY=")) for line in seen["lines"])
    assert value not in " ".join(seen["cmd"])


def test_probe_container_withholds_the_maintainer_variables(probe_env, monkeypatch, isolated_env_file_dir):
    token = make_probe("maintainer")
    token_file = probe_env / "maintainer_auth"
    token_file.write_text(f"{token}\n", encoding="utf-8")
    monkeypatch.setenv("HOLON_MAINTAINER_AUTH", token)
    monkeypatch.setenv("HOLON_MAINTAINER_AUTH_FILE", str(token_file))
    monkeypatch.setenv("HOLON_AGENT_LOG_BYTES", "4096")
    seen = {}
    assert run_preflight_probe("claude-agent", "claude-opus-5-5", runner_fn=_record_probe(seen)).ok
    assert "HOLON_AGENT_LOG_BYTES=4096" in seen["lines"]
    assert not any(line.startswith("HOLON_MAINTAINER_AUTH") for line in seen["lines"])
    probe_command_line = " ".join(seen["cmd"])
    assert "HOLON_MAINTAINER_AUTH" not in probe_command_line
    assert_no_leak(token, probe_command_line, seen["lines"])
    assert_no_leak(str(token_file), probe_command_line, seen["lines"], length=len(str(token_file)))


def test_probe_remaps_a_mis_named_explicit_token_and_drops_the_wrong_variable(
    probe_env, monkeypatch, isolated_env_file_dir
):
    value = "sk-ant-" + "oat" + make_probe("mis")
    monkeypatch.setenv("ANTHROPIC_API_KEY", value)
    seen = {}
    assert run_preflight_probe("claude-agent", "claude-opus-5-5", runner_fn=_record_probe(seen)).ok
    assert f"CLAUDE_CODE_OAUTH_TOKEN={value}" in seen["lines"]
    assert not any(line.startswith("ANTHROPIC_API_KEY=") for line in seen["lines"])


APP_ROOT = pathlib.Path(__file__).resolve().parents[1]
IMAGE_BUILD_TARGETS = ("holon-base", "agent-claude", "agent-opencode", "agent-pi", "agent-codex", "agent-antigravity")
_REAL_RUN, _OLD_SHA, _NEW_SHA, _IMAGE = subprocess.run, "a" * 40, "b" * 40, "holon/agent-claude"
_LABEL = preflight_image_commit.IMAGE_SOURCE_COMMIT_LABEL
_CHECK_PATCH = "sandbox_executor.preflight_image_commit.check_image_source_commit"


_run = partial(_REAL_RUN, capture_output=True, text=True, check=False)


@pytest.mark.parametrize("stage_name", (*IMAGE_BUILD_TARGETS, "holon-orchestrator"))
def test_every_image_stage_stamps_the_source_commit_label(stage_name):
    parts = re.split(r"^FROM \S+ AS (\S+)$", (APP_ROOT / "Dockerfile").read_text(), flags=re.MULTILINE)
    stage = dict(zip(parts[1::2], parts[2::2], strict=True))[stage_name]
    assert re.search(r"^ARG SOURCE_COMMIT=unknown$", stage, flags=re.MULTILINE)
    label = re.search(r'^LABEL org\.holon\.source-commit="\$\{SOURCE_COMMIT\}"$', stage, flags=re.MULTILINE)
    assert label, f"{stage_name} must label the image with SOURCE_COMMIT"
    assert not re.search(r"^RUN ", stage[label.end() :], flags=re.MULTILINE), "no RUN may depend on the commit"


def test_bake_passes_the_source_commit_as_arg_and_label_to_every_target():
    bake = (APP_ROOT / "docker-bake.hcl").read_text()
    assert re.search(r'variable "SOURCE_COMMIT" \{\s*default = "unknown"\s*\}', bake)
    common = re.search(r'target "common" \{(.*?)\n\}', bake, flags=re.DOTALL).group(1)
    assert re.search(r"args = \{\s*SOURCE_COMMIT = SOURCE_COMMIT\s*\}", common)
    assert re.search(r'labels = \{\s*"org\.holon\.source-commit" = SOURCE_COMMIT\s*\}', common)
    targets = re.findall(r'^target "([^"]+)"', bake, flags=re.MULTILINE)
    assert len(targets) - 1 == bake.count('inherits = ["common"]') == len(IMAGE_BUILD_TARGETS) + 1


@pytest.mark.parametrize("preset", [None, "c" * 40])
def test_build_all_images_hands_the_source_commit_to_bake(tmp_path, preset):
    stub = tmp_path / "docker"
    stub.write_text(f'#!/usr/bin/env bash\nprintf "%s\\n%s\\n" "$SOURCE_COMMIT" "$*" >> "{tmp_path}/c"\n')
    stub.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k != "SOURCE_COMMIT"} | {
        "PATH": f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}",
        **({"SOURCE_COMMIT": preset} if preset else {}),
    }
    completed = _run(["bash", str(APP_ROOT / "build_all_images.sh")], env=env)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    head = _run(["git", "-C", str(APP_ROOT.parents[1]), "rev-parse", "--verify", "--quiet", "HEAD"])
    expected = preset or (head.stdout.strip() if head.returncode == 0 else "unknown")
    commit_line, args_line = (tmp_path / "c").read_text().splitlines()
    assert commit_line == expected and args_line.startswith("buildx bake")
    assert str(APP_ROOT / "docker-bake.hcl") in args_line and f"org.holon.source-commit={expected}" in completed.stdout


def test_resolve_source_commit_falls_back_to_unknown_outside_git(tmp_path):
    (tmp_path / "out").mkdir()
    env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(tmp_path), "S": str(APP_ROOT / "build_all_images.sh")}
    completed = _run(["bash", "-c", f'source "$S"; REPO_ROOT="{tmp_path}/out"; resolve_source_commit'], env=env)
    assert (completed.returncode, completed.stdout) == (0, "unknown\n"), completed.stderr


@pytest.mark.parametrize(
    ("run", "expected"),
    [
        (_CallRecorder(stdout=json.dumps({_LABEL: _NEW_SHA})), _NEW_SHA),
        (_CallRecorder(stdout=json.dumps({_LABEL: "unknown"})), None),
        (_CallRecorder(stdout="null"), None),
        (_CallRecorder(stdout=json.dumps({"other": _NEW_SHA})), None),
        (_CallRecorder(stdout=json.dumps({_LABEL: _NEW_SHA}), returncode=1), None),
        (_CallRecorder(stdout="{not json"), None),
        (_CallRecorder(side_effect=OSError("docker missing")), None),
        (_CallRecorder(side_effect=subprocess.TimeoutExpired(["docker"], 10)), None),
    ],
    ids=["sha", "unknown-label", "no-labels", "missing-key", "nonzero-exit", "invalid-json", "os-error", "timeout"],
)
def test_read_image_source_commit_reads_only_a_full_sha_label(run, expected):
    assert preflight_image_commit.read_image_source_commit(_IMAGE, run) == expected and run.call_count == 1
    assert run.calls[0][0][0] == ["docker", "image", "inspect", "--format", "{{json .Config.Labels}}", _IMAGE]


def _commit_all(repo: pathlib.Path, message: str = "c") -> str:
    for args in (["add", "-A"], ["-c", "user.email=t@e.invalid", "-c", "user.name=T", "commit", "-qm", message]):
        _REAL_RUN(["git", "-C", str(repo), *args], check=True)
    return _run(["git", "-C", str(repo), "rev-parse", "HEAD"]).stdout.strip()


@pytest.fixture
def engine_repo(tmp_path) -> tuple[pathlib.Path, str]:
    repo = tmp_path / "engine"
    files = {"src/x.py": "x = 1\n", "entrypoint/e.sh": "echo\n", "Dockerfile": "FROM x\n", "README.md": ""}
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    _REAL_RUN(["git", "init", "-q", str(repo)], check=True)
    return repo, _commit_all(repo)


def test_host_source_commit_and_build_inputs_changed_since_read_real_git(engine_repo, tmp_path):
    (repo, commit), changed = engine_repo, preflight_image_commit.build_inputs_changed_since
    host = preflight_image_commit.host_source_commit
    assert host(subprocess.run, repo) == commit and host(subprocess.run, tmp_path / "missing") is None
    assert changed(subprocess.run, repo, commit) is False
    (repo / "src" / "x.py").write_text("x = 2\n")
    assert changed(subprocess.run, repo, commit) is True
    _REAL_RUN(["git", "-C", str(repo), "checkout", "--", "src/x.py"], check=True)
    (repo / "src" / "new_module.py").write_text("y = 1\n")
    assert changed(subprocess.run, repo, commit) is True
    (repo / "src" / "new_module.py").unlink()
    (repo / "README.md").write_text("engine docs\n")
    _commit_all(repo)
    assert changed(subprocess.run, repo, commit) is False and changed(subprocess.run, repo, "f" * 40) is True


def _check(repo: pathlib.Path, image_commit: str | None = None, *, stdout: str | None = None, returncode: int = 0):
    out = json.dumps({_LABEL: image_commit}) if stdout is None else stdout
    return preflight_image_commit.check_image_source_commit(
        _IMAGE,
        lambda c, **kw: subprocess.CompletedProcess(c, returncode, out, "") if c[0] == "docker" else _REAL_RUN(c, **kw),
        repo,
    )


@pytest.mark.parametrize(
    ("edit", "stale", "verdict"),
    [(None, False, "match"), ("README.md", False, "match"), ("src/x.py", True, "differ"), ("old", True, "history")],
)
def test_check_image_source_commit_compares_build_inputs(engine_repo, caplog, edit, stale, verdict):
    repo, image_commit = engine_repo
    if edit in ("README.md", "src/x.py"):
        (repo / edit).write_text("edited\n")
    host_commit = _commit_all(repo) if edit and edit != "old" else image_commit
    image_commit = _OLD_SHA if edit == "old" else image_commit
    with caplog.at_level(logging.INFO, logger=preflight_image_commit.__name__):
        check = _check(repo, image_commit)
    assert (check.stale, check.image_commit_found, check.host_commit) == (stale, edit != "old", host_commit)
    assert image_commit in check.describe() and host_commit in check.describe() and verdict in check.describe()
    assert (image_commit in caplog.text) is (edit == "README.md")


@pytest.mark.parametrize(
    "stdout",
    [json.dumps({_LABEL: "unknown"}), json.dumps({_LABEL: "abc123"}), json.dumps({"other": "1"}), "null"],
    ids=["unknown-label", "short-sha", "missing-key", "null-labels"],
)
def test_check_image_source_commit_marks_unlabeled_local_image_stale_on_engine_checkout(engine_repo, stdout):
    check = _check(engine_repo[0], stdout=stdout)
    assert check is not None and check.stale and check.image_commit is None and not check.image_commit_found
    assert check.host_commit == engine_repo[1] and engine_repo[1] in check.describe() and _LABEL in check.describe()
    assert not preflight_output.matching_statuses(check.describe())


def test_check_image_source_commit_skips_failed_inspect_or_a_non_engine_dir(engine_repo, tmp_path, monkeypatch, caplog):
    with caplog.at_level(logging.WARNING, logger=preflight_image_commit.__name__):
        assert _check(engine_repo[0], stdout="", returncode=1) is None
    assert _IMAGE in caplog.text
    (tmp_path / "installed").mkdir()
    with monkeypatch.context() as mp:
        mp.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
        assert _check(tmp_path / "installed", _OLD_SHA) is None and _check(tmp_path / "installed", "unknown") is None
    assert _check(engine_repo[0] / "src", _OLD_SHA) is None, "a dir nested in another repo is not the engine"


def test_check_image_source_commit_without_a_runner_uses_the_patched_subprocess_run(monkeypatch, tmp_path):
    commands: list[list[str]] = []

    def recorder(cmd, **_kwargs):
        commands.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, "", "")

    monkeypatch.setattr(subprocess, "run", recorder)

    assert preflight_image_commit.check_image_source_commit(_IMAGE, source_dir=tmp_path) is None
    assert commands[0] == ["docker", "image", "inspect", "--format", "{{json .Config.Labels}}", _IMAGE]


_STALE_CHECK = preflight_image_commit.ImageCommitCheck(_IMAGE, _OLD_SHA, _NEW_SHA, build_inputs_changed=True)
_MATCHING_CHECK = preflight_image_commit.ImageCommitCheck(_IMAGE, _OLD_SHA, _NEW_SHA, build_inputs_changed=False)


def _probe_with(monkeypatch, check, run, call=lambda: run_preflight_probe("claude-agent", "claude-opus-5-5")):
    monkeypatch.setattr("sandbox_executor.preflight.shutil.which", lambda _: "/usr/bin/docker")
    monkeypatch.setattr(_CHECK_PATCH, lambda *_, **__: check)
    monkeypatch.setattr("sandbox_executor.preflight.subprocess.run", run)
    return call()


def test_probe_and_flow_gate_refuse_a_stale_image_before_running_the_runner(probe_env, monkeypatch, capsys):
    run = _CallRecorder()
    result = _probe_with(monkeypatch, _STALE_CHECK, run)
    assert not result.ok and _OLD_SHA in result.output_excerpt and _NEW_SHA in result.output_excerpt
    assert "--skip-preflight" in result.hint and preflight_outage.connectivity_reason(result) is None
    assert not preflight_output.matching_statuses(result.output_excerpt + result.hint)
    gate = _probe_with(
        monkeypatch, _STALE_CHECK, run, lambda: preflight_gate("claude-agent", "claude-opus-5-5", sleep=lambda _: 0)
    )
    stderr = capsys.readouterr().err
    assert gate is not None and not gate.ok and _OLD_SHA in stderr and _NEW_SHA in stderr
    assert "Aborting before any branch" in stderr and not run.called


@pytest.mark.parametrize("override", ["flag", "env"])
def test_skip_preflight_is_the_explicit_override_for_a_stale_image(probe_env, monkeypatch, override):
    if override == "env":
        monkeypatch.setenv("HOLON_SKIP_PREFLIGHT", "1")
    check = _CallRecorder(return_value=_STALE_CHECK)
    monkeypatch.setattr(_CHECK_PATCH, check)
    assert preflight_gate("claude-agent", "claude-opus-5-5", skip=override == "flag") is None
    assert not check.called


@pytest.mark.parametrize("check", [_MATCHING_CHECK, None], ids=["matching-inputs", "unverifiable"])
def test_probe_with_matching_or_unverifiable_image_runs_the_runner(
    probe_env, monkeypatch, isolated_env_file_dir, check
):
    run = _CallRecorder(stdout="OK")
    assert _probe_with(monkeypatch, check, run).ok and run.calls[0][0][0][:2] == ["docker", "run"]
