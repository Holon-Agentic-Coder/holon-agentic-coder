from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.image_build_context import ImageBuildContext
from sandbox_executor.image_setup_docker import (
    bake_image,
    read_image_labels,
    require_docker_daemon,
    require_docker_for_build,
)

IMAGE = "holon/base"
PACKAGE_COMMIT = "a" * 40
DIGEST = f"sha256:{'1' * 64}"
BAKE_COMMAND = [
    "docker",
    "buildx",
    "bake",
    "-f",
    "apps/sandbox-executor/docker-bake.hcl",
    "--load",
    "--set",
    f"*.labels.org.holon.build-context-digest={DIGEST}",
    "base",
]
SOCKET_REFUSAL = "Permission Denied while trying to connect to the Docker daemon socket"
STOPPED_DAEMON = "Cannot connect to the Docker daemon at unix:///var/run/docker.sock."
RECORDING_DOCKER = """#!/bin/sh
{ printf '%s\\n' "$SOURCE_COMMIT" "$PWD" "$@"; } > "$CALL_DIR/docker"
exec buildx-plugin "$@"
"""
RECORDING_PLUGIN = """#!/bin/sh
{ printf '%s\\n' "$SOURCE_COMMIT" "$PWD" "$@"; } > "$CALL_DIR/plugin"
"""

Reply = subprocess.CompletedProcess[str] | Exception
Runner = Callable[..., subprocess.CompletedProcess[str]]


def reply(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


def docker_replying(*, buildx: Reply | None = None, daemon: Reply | None = None) -> Runner:
    replies = {"buildx": buildx or reply(stdout="buildx v0.19\n"), "version": daemon or reply(stdout="27.4.0\n")}

    def run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        answer = replies[cmd[1]]
        if isinstance(answer, Exception):
            raise answer
        return answer

    return run


def inspecting(*replies: Reply) -> Runner:
    remaining = list(replies)

    def run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        assert cmd[:3] == ["docker", "image", "inspect"]
        answer = remaining.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return run


@pytest.fixture
def docker_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")


@pytest.fixture
def context(tmp_path: Path) -> ImageBuildContext:
    directory = tmp_path / "context"
    directory.mkdir()
    return ImageBuildContext(directory=directory, digest=DIGEST, source_commit=PACKAGE_COMMIT)


def write_script(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


@pytest.mark.parametrize("check", [require_docker_for_build, require_docker_daemon])
def test_missing_docker_command_asks_for_an_install(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, check: Callable[..., None]
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(CliRefusal) as refusal:
        check(docker_replying())
    assert "Install Docker" in refusal.value.message


@pytest.mark.usefixtures("docker_on_path")
@pytest.mark.parametrize(
    "buildx", [reply(1, stderr="unknown command"), reply(stdout=" \n"), subprocess.TimeoutExpired("docker", 10)]
)
def test_unusable_buildx_asks_for_the_plugin(buildx: Reply) -> None:
    with pytest.raises(CliRefusal) as refusal:
        require_docker_for_build(docker_replying(buildx=buildx))
    assert "Install or repair the Docker Buildx plugin" in refusal.value.message


@pytest.mark.usefixtures("docker_on_path")
@pytest.mark.parametrize("check", [require_docker_for_build, require_docker_daemon])
@pytest.mark.parametrize(
    ("daemon", "expected"),
    [
        (reply(1, stderr=STOPPED_DAEMON), (STOPPED_DAEMON, "Start Docker")),
        (reply(stdout="\n"), ("no server version", "Start Docker")),
        (subprocess.TimeoutExpired("docker", 10), ("within 10 seconds", "Restart Docker")),
        (reply(1, stderr=SOCKET_REFUSAL), (SOCKET_REFUSAL, "access to the Docker socket")),
    ],
    ids=["stopped", "blank version", "silent", "no access"],
)
def test_unusable_daemon_names_its_fix(check: Callable[..., None], daemon: Reply, expected: tuple[str, str]) -> None:
    with pytest.raises(CliRefusal) as refusal:
        check(docker_replying(daemon=daemon))
    assert all(part in refusal.value.message for part in expected)


@pytest.mark.usefixtures("docker_on_path")
def test_refused_access_does_not_advise_starting_the_daemon() -> None:
    with pytest.raises(CliRefusal) as refusal:
        require_docker_for_build(docker_replying(daemon=reply(1, stderr=SOCKET_REFUSAL)))
    assert "start" not in refusal.value.message.lower()


@pytest.mark.usefixtures("docker_on_path")
def test_working_docker_passes_and_status_needs_no_buildx() -> None:
    require_docker_for_build(docker_replying())
    require_docker_daemon(docker_replying(buildx=reply(1)))


@pytest.mark.parametrize(("printed", "labels"), [(json.dumps({"a": "b"}), {"a": "b"}), ("null", {})])
def test_inspection_returns_the_labels(printed: str, labels: dict[str, object]) -> None:
    assert read_image_labels(IMAGE, inspecting(reply(stdout=printed))) == labels


def test_missing_image_has_no_labels() -> None:
    missing = reply(1, stderr=f"Error response from daemon: No such image: {IMAGE}")
    assert read_image_labels(IMAGE, inspecting(missing, missing)) is None


@pytest.mark.parametrize(
    "failure",
    [subprocess.TimeoutExpired("docker", 10), reply(1, stderr=STOPPED_DAEMON), reply(stdout="not json")],
    ids=["timeout", "daemon error", "unreadable"],
)
def test_failed_inspection_is_refused_and_never_called_missing(failure: Reply) -> None:
    with pytest.raises(CliRefusal) as refusal:
        read_image_labels(IMAGE, inspecting(failure, failure))
    assert IMAGE in refusal.value.message
    assert "missing" not in refusal.value.message


def test_bake_builds_one_target_with_uncaptured_output(context: ImageBuildContext) -> None:
    calls: list[tuple[list[str], dict[str, object]]] = []

    def run(cmd: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        calls.append((cmd, options))
        return reply()

    assert bake_image("base", context, run)
    [(cmd, options)] = calls
    assert cmd == BAKE_COMMAND
    assert set(options) == {"cwd", "env", "check"}
    assert options["cwd"] == context.directory


@pytest.mark.parametrize("failure", [reply(1), FileNotFoundError("docker")])
def test_failed_bake_is_reported(context: ImageBuildContext, failure: Reply) -> None:
    def run(_cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        if isinstance(failure, Exception):
            raise failure
        return failure

    assert not bake_image("base", context, run)


def test_bake_child_gets_package_commit_and_context_directory(
    context: ImageBuildContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir, call_dir = tmp_path / "bin", tmp_path / "calls"
    bin_dir.mkdir()
    call_dir.mkdir()
    write_script(bin_dir / "docker", RECORDING_DOCKER)
    write_script(bin_dir / "buildx-plugin", RECORDING_PLUGIN)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("CALL_DIR", str(call_dir))
    monkeypatch.setenv("SOURCE_COMMIT", "f" * 40)
    environment_before = dict(os.environ)

    assert bake_image("base", context)

    expected = [PACKAGE_COMMIT, str(context.directory), *BAKE_COMMAND[1:]]
    assert (call_dir / "docker").read_text(encoding="utf-8").splitlines() == expected
    assert (call_dir / "plugin").read_text(encoding="utf-8").splitlines() == expected
    assert dict(os.environ) == environment_before
