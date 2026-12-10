import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from tests import docker_image_probe
from tests.docker_image_probe import IMAGE_PROBE_TIMEOUT_SECONDS, docker_image_available

TESTS_DIR = Path(__file__).parent
REPO_ROOT = TESTS_DIR.parents[2]
DOCKER_ADJACENT_UNIT_MODULES = ("cli/test_flow_cli.py", "test_preflight_flow_and_image.py")
RECORDING_DOCKER_STUB = '#!/bin/sh\nprintf "%s :: %s\\n" "$PYTEST_CURRENT_TEST" "$*" >> "{call_log}"\nexit 1\n'


def _write_recording_docker_stub(bin_dir: Path, call_log: Path) -> None:
    bin_dir.mkdir()
    stub = bin_dir / "docker"
    stub.write_text(RECORDING_DOCKER_STUB.format(call_log=call_log), encoding="utf-8")
    os.chmod(stub, stat.S_IRWXU | stat.S_IXGRP | stat.S_IXOTH)


def _child_env(bin_dir: Path) -> dict[str, str]:
    env = {name: value for name, value in os.environ.items() if not name.startswith("PYTEST_XDIST_")}
    env.pop("PYTEST_CURRENT_TEST", None)
    # why: the stub must win every shutil.which and subprocess.run lookup so a real docker daemon is never reached
    env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
    return env


def _recorded_docker_calls(call_log: Path) -> str:
    return call_log.read_text(encoding="utf-8") if call_log.exists() else ""


def test_docker_adjacent_unit_tests_never_call_docker(tmp_path: Path) -> None:
    bin_dir, call_log = tmp_path / "bin", tmp_path / "docker-calls.log"
    _write_recording_docker_stub(bin_dir, call_log)
    command = [sys.executable, "-m", "pytest", "-p", "no:xdist", "-p", "no:randomly", "-p", "no:cacheprovider", "-q"]
    command += ["-m", "not integration_test and not stress"]
    command += [str(TESTS_DIR / module) for module in DOCKER_ADJACENT_UNIT_MODULES]

    result = subprocess.run(
        command, cwd=REPO_ROOT, env=_child_env(bin_dir), capture_output=True, text=True, timeout=120, check=False
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert _recorded_docker_calls(call_log) == "", _recorded_docker_calls(call_log)


def test_docker_image_probe_reads_a_timed_out_inspect_as_not_built(monkeypatch: pytest.MonkeyPatch) -> None:
    timeouts: list[object] = []

    def stalled_daemon(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        timeouts.append(kwargs.get("timeout"))
        raise subprocess.TimeoutExpired(cmd, IMAGE_PROBE_TIMEOUT_SECONDS)

    monkeypatch.setattr(docker_image_probe.subprocess, "run", stalled_daemon)

    assert docker_image_available("holon/agent-pi") is False
    assert timeouts == [IMAGE_PROBE_TIMEOUT_SECONDS]
