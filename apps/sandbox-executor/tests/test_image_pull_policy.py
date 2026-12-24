import ast
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import cli, preflight, preflight_outage
from sandbox_executor.launcher import image_presence, proxy_image
from sandbox_executor.launcher.sidecar_plan import _base_docker_run_args, _SidecarPlan
from sandbox_executor.preflight import run_preflight_probe
from sandbox_executor.preflight_cooldown import marker_path, model_marker_path
from sandbox_executor.preflight_output import classify_probe_output
from sandbox_executor.preflight_probe_cmd import build_probe_docker_cmd
from sandbox_executor.preflight_result import PreflightStatus

from tests import test_container_launch_characterisation as characterisation
from tests.flow.sleep_patch import time_with_sleep

launch_env = characterisation.launch_env

REPO = Path(__file__).resolve().parents[3]
IMAGE_PRESENCE_SOURCE = Path(image_presence.__file__)
NO_SUCH_IMAGE_OUTPUT = (
    "docker: Error response from daemon: No such image: holon/agent-pi:latest.\nSee 'docker run --help'.\n"
)
MISSING_INSPECT_STDERR = "Error: No such image: holon/agent-pi"
PI_IMAGE = "holon/agent-pi"
PI_MODEL = "gemini-3.8-flash"


class FakeInspect:
    def __init__(self, returncode: int = 1, stderr: str = MISSING_INSPECT_STDERR, raises: BaseException | None = None):
        self.returncode = returncode
        self.stderr = stderr
        self.raises = raises
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(cmd))
        if self.raises is not None:
            raise self.raises
        return subprocess.CompletedProcess(cmd, self.returncode, "", self.stderr)


class FakeEngine:
    def __init__(self, image_present: bool):
        self.image_present = image_present
        self.runs: list[list[str]] = []

    def __call__(self, cmd: list[str], *_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.runs.append(list(cmd))
        if cmd[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0 if self.image_present else 1, "", MISSING_INSPECT_STDERR)
        return subprocess.CompletedProcess(cmd, 125, "", NO_SUCH_IMAGE_OUTPUT)


class ProbeRunner:
    def __init__(self) -> None:
        self.commands: list[list[str]] = []

    def __call__(self, cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.commands.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 125, stdout="", stderr=NO_SUCH_IMAGE_OUTPUT)


@pytest.fixture
def probe_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[float]:
    for name in list(os.environ):
        if name.startswith("HOLON_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HOLON_AGENT_KEY", "sk-pull-policy-secret-value")
    sleeps: list[float] = []
    monkeypatch.setattr(preflight, "time", time_with_sleep(sleeps.append))
    return sleeps


def _launch_executor(launch_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setenv("GITHUB_TOKEN", characterisation.GITHUB_TOKEN)
    return cli.run_docker_container(
        "executor",
        "holon/agent-codex",
        ["exec-branch", "codex-agent", "gpt"],
        agent_id="codex",
        target_worktree=characterisation.WORKTREE,
        result_file=str(Path(launch_env["tmp"]) / "result.json"),
    )


def test_probe_command_never_pulls_and_keeps_the_env_file_after_run(probe_home):
    cmd, _secret_env = build_probe_docker_cmd("pi", PI_MODEL, PI_IMAGE, "holon-preflight-x", [])
    assert cmd[:4] == ["docker", "run", "--pull=never", "--rm"]
    assert cmd.index("--pull=never") < cmd.index(PI_IMAGE)
    cmd[2:2] = ["--env-file", "/tmp/env"]
    assert cmd[2] == "--env-file"
    assert cmd[4] == "--pull=never"


def test_role_launch_never_pulls_and_keeps_the_env_file_after_run(launch_env, monkeypatch):
    assert _launch_executor(launch_env, monkeypatch) == 0
    [argv] = [run for run in launch_env["runs"] if run[:2] == ["docker", "run"]]
    assert argv[2] == "--env-file"
    assert argv[4] == "--pull=never"
    assert argv.index("--pull=never") < argv.index("holon/agent-codex")


def test_sidecar_launch_keeps_its_pull_behaviour(monkeypatch):
    monkeypatch.delenv("HOLON_MITM_USER", raising=False)
    plan = _SidecarPlan(
        container_name="holon-proxy-x",
        network_name="holon-net-x",
        image=proxy_image.GHCR_COHERENCE_IMAGE,
        proxy_cache_dir="/c",
        mitm_ca_combined="/ca.pem",
        mitm_ca_cert="/ca-cert.pem",
        host_wire_log_dir="/w",
        host_cache_dir="/h",
        web_port=9090,
        mitm_web=True,
    )
    assert not any(arg.startswith("--pull") for arg in _base_docker_run_args(plan))


def test_proxy_image_selection_is_unchanged(monkeypatch):
    monkeypatch.setattr(proxy_image, "local_coherence_image", lambda: None)
    monkeypatch.delenv(proxy_image.COHERENCE_IMAGE_ENV, raising=False)
    assert proxy_image.coherence_proxy_image() == proxy_image.GHCR_COHERENCE_IMAGE
    monkeypatch.setenv(proxy_image.COHERENCE_IMAGE_ENV, "registry.example/proxy:1")
    assert proxy_image.coherence_proxy_image() == "registry.example/proxy:1"


@pytest.mark.parametrize(
    ("exit_code", "output", "expected"),
    [
        (125, NO_SUCH_IMAGE_OUTPUT, PreflightStatus.IMAGE_MISSING),
        (125, "docker: Error response from daemon: some other daemon error", PreflightStatus.UNKNOWN),
        (1, NO_SUCH_IMAGE_OUTPUT, PreflightStatus.UNKNOWN),
    ],
)
def test_only_an_engine_refusal_of_a_missing_image_is_image_missing(exit_code, output, expected):
    assert classify_probe_output(exit_code, output) is expected


def test_missing_image_probe_runs_once_with_no_wait_and_no_cooldown(probe_home):
    runner = ProbeRunner()
    result = run_preflight_probe("pi", PI_MODEL, timeout=5, runner_fn=runner)
    assert result.status is PreflightStatus.IMAGE_MISSING
    assert len(runner.commands) == 1
    assert "--pull=never" in runner.commands[0]
    assert probe_home == []
    assert result.image in result.hint
    assert "make build-images" in result.hint
    assert "IMAGE_MISSING" in result.format_report()
    assert not os.path.exists(marker_path("pi"))
    assert not os.path.exists(model_marker_path("pi", PI_MODEL))


def test_missing_image_probe_starts_no_outage_wait(probe_home):
    runner = ProbeRunner()
    result = run_preflight_probe("pi", PI_MODEL, timeout=5, runner_fn=runner)
    outage_sleeps: list[float] = []
    assert preflight_outage.connectivity_reason(result) is None
    outcome = preflight_outage.wait_out_outage(
        lambda: result, result, started_at=0.0, sleep=outage_sleeps.append, clock=lambda: 0.0
    )
    assert outcome.attempts == 1
    assert outage_sleeps == []


def test_launch_refused_for_a_missing_image_exits_one_naming_the_build(capsys):
    inspect = FakeInspect()
    assert image_presence.refused_launch_exit_code(125, PI_IMAGE, run=inspect) == 1
    err = capsys.readouterr().err
    assert PI_IMAGE in err
    assert "make build-images" in err
    assert inspect.calls == [["docker", "image", "inspect", "--format", "{{.Id}}", PI_IMAGE]]


@pytest.mark.parametrize(
    "inspect",
    [
        FakeInspect(returncode=0, stderr=""),
        FakeInspect(raises=OSError("docker vanished")),
        FakeInspect(raises=subprocess.TimeoutExpired(["docker"], 10.0)),
    ],
    ids=["image-present", "inspect-oserror", "inspect-timeout"],
)
def test_other_engine_refusals_keep_exit_code_125(inspect, capsys):
    assert image_presence.refused_launch_exit_code(125, PI_IMAGE, run=inspect) == 125
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("exit_code", [0, 2])
def test_non_refusal_exit_codes_never_inspect_the_image(exit_code):
    inspect = FakeInspect()
    assert image_presence.refused_launch_exit_code(exit_code, PI_IMAGE, run=inspect) == exit_code
    assert inspect.calls == []


@pytest.mark.parametrize(("image_present", "expected_code"), [(False, 1), (True, 125)])
def test_role_launch_turns_a_missing_image_refusal_into_exit_one(
    launch_env, monkeypatch, capsys, image_present, expected_code
):
    engine = FakeEngine(image_present)
    monkeypatch.setattr(subprocess, "run", engine)
    assert _launch_executor(launch_env, monkeypatch) == expected_code
    refused = "make build-images" in capsys.readouterr().err
    assert refused is not image_present
    assert [run[:3] for run in engine.runs] == [["docker", "run", "--env-file"], ["docker", "image", "inspect"]]


def test_docs_list_every_probe_status():
    executor_doc = (REPO / "docs/executor/agent_credentials_requirements.md").read_text(encoding="utf-8")
    planner_doc = (REPO / "docs/planner/agent_credentials_requirements.md").read_text(encoding="utf-8")
    for status in PreflightStatus:
        assert f"`{status.value}`" in executor_doc
    assert f"`{PreflightStatus.IMAGE_MISSING.value}`" in planner_doc


def test_image_presence_imports_only_the_standard_library():
    tree = ast.parse(IMAGE_PRESENCE_SOURCE.read_text(encoding="utf-8"))
    imported = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    imported |= {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
    assert imported
    assert {name.split(".")[0] for name in imported} <= sys.stdlib_module_names
