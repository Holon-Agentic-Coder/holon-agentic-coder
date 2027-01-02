from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

import pytest
from sandbox_executor.agent_defaults import HARNESS_MARKERS
from sandbox_executor.cli import main
from sandbox_executor.runners import RUNNER_SPECS

from tests.test_image_build_context import REAL_APP_DIR

RUNNER = next(iter(RUNNER_SPECS))
RUNNER_TARGET = RUNNER_SPECS[RUNNER].image.removeprefix("holon/")
RUNNER_TARGETS = ["base", "orchestrator", RUNNER_TARGET]
DIGEST_LABEL = "org.holon.build-context-digest"
BUILD_OUTPUT = "stand-in build output of"
STAND_IN_DOCKER = f"""#!{sys.executable} -IS
import json, os, sys
from pathlib import Path

state = Path(__file__).parent.parent / "docker-state"
arguments = sys.argv[1:]
call = {{
    "arguments": arguments,
    "directory": os.getcwd(),
    "commit": os.environ.get("SOURCE_COMMIT"),
    "bake_file_found": Path("apps/sandbox-executor/docker-bake.hcl").is_file(),
}}
with (state / "calls").open("a", encoding="utf-8") as calls:
    calls.write(json.dumps(call) + "\\n")


def labels_file(image):
    return state / (image.replace("/", "_") + ".json")


if arguments[:2] == ["buildx", "version"]:
    print("buildx v0.19")
elif arguments[0] == "version":
    if (state / "stopped").exists():
        sys.exit("Cannot connect to the Docker daemon")
    print("27.4.0")
elif arguments[:2] == ["buildx", "bake"]:
    target = arguments[-1]
    print("{BUILD_OUTPUT}", target, flush=True)
    if (state / ("fail-" + target)).exists():
        sys.exit(1)
    digest = arguments[arguments.index("--set") + 1].partition("=")[2]
    labels = {{"{DIGEST_LABEL}": digest, "org.holon.source-commit": os.environ["SOURCE_COMMIT"]}}
    labels_file("holon/" + target).write_text(json.dumps(labels), encoding="utf-8")
elif arguments[:2] == ["image", "inspect"]:
    if (state / "inspect-fails").exists():
        sys.exit("Error response from daemon: internal error")
    if not labels_file(arguments[-1]).exists():
        sys.exit("Error response from daemon: No such image: " + arguments[-1])
    print(labels_file(arguments[-1]).read_text(encoding="utf-8"))
elif arguments[:1] == ["run"]:
    print("OK")
"""


@dataclass(frozen=True)
class DockerCall:
    arguments: list[str]
    directory: str
    commit: str | None
    bake_file_found: bool


@dataclass(frozen=True)
class StandInDocker:
    state: Path

    @property
    def bin_dir(self) -> Path:
        return self.state.parent / "bin"

    @property
    def call_log(self) -> Path:
        return self.state / "calls"

    def calls(self) -> list[DockerCall]:
        if not self.call_log.exists():
            return []
        return [DockerCall(**json.loads(line)) for line in self.call_log.read_text(encoding="utf-8").splitlines()]

    def bake_calls(self) -> list[DockerCall]:
        return [call for call in self.calls() if call.arguments[:2] == ["buildx", "bake"]]

    def run_calls(self) -> list[DockerCall]:
        return [call for call in self.calls() if call.arguments[:1] == ["run"]]

    def baked_targets(self) -> list[str]:
        return [call.arguments[-1] for call in self.bake_calls()]

    def labels_of(self, target: str) -> Path:
        return self.state / f"holon_{target}.json"


def install_stand_in_docker(root: Path) -> StandInDocker:
    docker = StandInDocker(state=root / "docker-state")
    docker.state.mkdir()
    script = docker.bin_dir / "docker"
    script.parent.mkdir()
    script.write_text(STAND_IN_DOCKER, encoding="utf-8")
    script.chmod(0o755)
    return docker


@pytest.fixture
def docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> StandInDocker:
    installed = install_stand_in_docker(tmp_path)
    monkeypatch.setenv("PATH", f"{installed.bin_dir}{os.pathsep}{os.environ['PATH']}")
    return installed


@pytest.fixture(autouse=True)
def system_temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "system-temp"
    directory.mkdir()
    monkeypatch.setenv("TMPDIR", str(directory))
    monkeypatch.setattr(tempfile, "tempdir", None)
    return directory


def exit_code_of(*arguments: str) -> int:
    with pytest.raises(SystemExit) as finished:
        main(list(arguments))
    assert isinstance(finished.value.code, int)
    return finished.value.code


def default_group_targets() -> set[str]:
    printed_group = (REAL_APP_DIR / "docker-bake.hcl").read_text(encoding="utf-8").partition('group "default"')[2]
    return set(re.findall(r'"([^"]+)"', printed_group))


def _configure_non_interactive_setup(monkeypatch: pytest.MonkeyPatch, runner: str = RUNNER) -> None:
    spec = RUNNER_SPECS[runner]
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_test_token")
    monkeypatch.setenv("HOLON_MODEL", spec.default_model)
    cred_key = "HOLON_AGENT_KEY" if spec.accepts_generic_agent_key else "HOLON_AGENT_OAUTH_TOKEN"
    monkeypatch.setenv(cred_key, "test-runner-credential")


@pytest.mark.parametrize("source", ["flag", "environment", "harness"])
@pytest.mark.parametrize("command", [["setup"], ["images", "build"]], ids=["setup", "images build"])
def test_configured_runner_gets_its_three_images(
    docker: StandInDocker, monkeypatch: pytest.MonkeyPatch, system_temp: Path, command: list[str], source: str
) -> None:
    if command == ["setup"]:
        _configure_non_interactive_setup(monkeypatch)
    options: list[str] = []
    if source == "flag":
        options = ["--agent", RUNNER]
    elif source == "environment":
        monkeypatch.setenv("HOLON_AGENT", RUNNER)
    else:
        for guard in ("HOLON_ROLE", "HOLON_IN_SANDBOX"):
            monkeypatch.delenv(guard, raising=False)
        monkeypatch.setenv(next(marker for runner, marker, _kind in HARNESS_MARKERS if runner == RUNNER), "1")
    assert exit_code_of(*command, *options) == 0
    assert docker.baked_targets() == RUNNER_TARGETS
    assert list(system_temp.iterdir()) == []


@pytest.mark.parametrize("command", [["setup"], ["images", "build"]], ids=["setup", "images build"])
@pytest.mark.parametrize("options", [[], ["--agent", "no-such-runner"]], ids=["no runner", "unsupported runner"])
def test_unresolved_runner_is_refused_before_docker(
    docker: StandInDocker, capsys: pytest.CaptureFixture[str], command: list[str], options: list[str]
) -> None:
    assert exit_code_of(*command, *options) != 0
    message = capsys.readouterr().err
    assert all(name in message for name in ("--agent", "HOLON_AGENT", "--all"))
    assert docker.calls() == []


@pytest.mark.parametrize("command", [["setup"], ["images", "build"]], ids=["setup", "images build"])
def test_all_builds_the_default_group_without_a_runner(docker: StandInDocker, command: list[str]) -> None:
    assert exit_code_of(*command, "--all") == 0
    assert set(docker.baked_targets()) == default_group_targets()
    assert docker.baked_targets()[:2] == ["base", "orchestrator"]


def test_all_together_with_a_runner_is_refused(docker: StandInDocker) -> None:
    assert exit_code_of("setup", "--all", "--agent", RUNNER) != 0
    assert docker.calls() == []


def test_second_setup_builds_nothing(
    docker: StandInDocker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _configure_non_interactive_setup(monkeypatch)
    assert exit_code_of("setup", "--agent", RUNNER) == 0
    docker.call_log.unlink()
    capsys.readouterr()
    assert exit_code_of("setup", "--agent", RUNNER) == 0
    assert docker.baked_targets() == []
    assert "up to date" in capsys.readouterr().out


def test_failed_runner_image_is_named_with_the_command_to_repeat(
    docker: StandInDocker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], system_temp: Path
) -> None:
    _configure_non_interactive_setup(monkeypatch)
    (docker.state / f"fail-{RUNNER_TARGET}").touch()
    assert exit_code_of("setup", "--agent", RUNNER) != 0
    message = capsys.readouterr().err
    assert f"holon/{RUNNER_TARGET}" in message
    assert f"holon setup --agent {RUNNER}" in message
    assert list(system_temp.iterdir()) == []


def test_non_tty_missing_setup_items_refuses_before_docker(
    docker: StandInDocker, capsys: pytest.CaptureFixture[str]
) -> None:
    assert exit_code_of("setup", "--agent", "codex") != 0
    message = capsys.readouterr().err
    assert "gh auth login -h github.com -s workflow" in message
    assert "GITHUB_TOKEN" in message
    assert "HOLON_MODEL" in message
    assert "holon models --agent codex" in message
    assert "HOLON_AGENT_KEY" in message
    assert docker.calls() == []


def test_status_lists_present_missing_and_stale(docker: StandInDocker, capsys: pytest.CaptureFixture[str]) -> None:
    assert exit_code_of("setup", "--all") == 0
    docker.labels_of("base").unlink()
    docker.labels_of("orchestrator").write_text("{}", encoding="utf-8")
    docker.call_log.unlink()
    capsys.readouterr()
    assert exit_code_of("images", "status") == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[:2] == ["holon/base  missing", f"holon/orchestrator  stale  (it has no {DIGEST_LABEL} label)"]
    assert f"holon/{RUNNER_TARGET}  present" in lines
    assert len(lines) == len(default_group_targets())
    assert docker.baked_targets() == []


@pytest.mark.parametrize("problem", ["stopped", "inspect-fails"])
def test_status_refuses_when_docker_cannot_tell(
    docker: StandInDocker, capsys: pytest.CaptureFixture[str], problem: str
) -> None:
    (docker.state / problem).touch()
    assert exit_code_of("images", "status") != 0
    printed = capsys.readouterr()
    assert "Error: " in printed.err
    assert "missing" not in printed.out + printed.err


def test_status_without_docker_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    monkeypatch.setenv("PATH", str(empty_dir))
    assert exit_code_of("images", "status") != 0
    printed = capsys.readouterr()
    assert "Install Docker" in printed.err
    assert "missing" not in printed.out + printed.err


def test_build_output_reaches_the_terminal_after_the_line_of_its_image(
    docker: StandInDocker, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    _configure_non_interactive_setup(monkeypatch)
    assert exit_code_of("setup", "--agent", RUNNER) == 0
    printed = capfd.readouterr().out
    positions = [
        printed.index(line)
        for target in RUNNER_TARGETS
        for line in (f"Building holon/{target}: ", f"{BUILD_OUTPUT} {target}\n")
    ]
    assert positions == sorted(positions)
