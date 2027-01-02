from __future__ import annotations

import os
import shutil
import subprocess

from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.image_build_context import CONTEXT_APP_DIR, ImageBuildContext
from sandbox_executor.launcher.image_presence import image_missing_locally
from sandbox_executor.preflight_image_commit import CommandRunner, _inspect_image_labels, _run_quietly
from sandbox_executor.runner_image_check import IMAGE_CONTEXT_DIGEST_LABEL as IMAGE_CONTEXT_DIGEST_LABEL

SOURCE_COMMIT_VARIABLE = "SOURCE_COMMIT"
BAKE_FILE = CONTEXT_APP_DIR / "docker-bake.hcl"
DOCKER_CHECK_TIMEOUT_SECONDS = 10.0
PERMISSION_DENIED = "permission denied"


def _require_docker_command() -> None:
    if shutil.which("docker") is None:
        raise CliRefusal("Error: 'docker' is not on the PATH. Install Docker, then rerun.")


def _require_buildx(run: CommandRunner) -> None:
    completed = _run_quietly(run, ["docker", "buildx", "version"], DOCKER_CHECK_TIMEOUT_SECONDS)
    if completed is None or completed.returncode != 0 or not (completed.stdout or "").strip():
        raise CliRefusal(
            "Error: 'docker buildx version' gave no version. Install or repair the Docker Buildx plugin, then rerun."
        )


def _require_daemon(run: CommandRunner) -> None:
    cmd = ["docker", "version", "--format", "{{.Server.Version}}"]
    completed = _run_quietly(run, cmd, DOCKER_CHECK_TIMEOUT_SECONDS)
    if completed is None:
        raise CliRefusal(
            f"Error: the Docker daemon did not answer within {DOCKER_CHECK_TIMEOUT_SECONDS:g} seconds. "
            "Restart Docker, then rerun."
        )
    if completed.returncode == 0 and (completed.stdout or "").strip():
        return
    docker_message = (completed.stderr or "").strip() or "Docker reported no server version."
    if PERMISSION_DENIED in docker_message.lower():
        raise CliRefusal(
            f"Error: this user may not use the Docker daemon: {docker_message}\n"
            "Give this user access to the Docker socket or select a Docker context it may use, then rerun."
        )
    raise CliRefusal(f"Error: the Docker daemon is not reachable: {docker_message}\nStart Docker, then rerun.")


def require_docker_daemon(run: CommandRunner | None = None) -> None:
    _require_docker_command()
    _require_daemon(run or subprocess.run)


def require_docker_for_build(run: CommandRunner | None = None) -> None:
    runner = run or subprocess.run
    _require_docker_command()
    _require_buildx(runner)
    _require_daemon(runner)


def read_image_labels(image: str, run: CommandRunner | None = None) -> dict[str, object] | None:
    runner = run or subprocess.run
    inspected, labels = _inspect_image_labels(image, runner)
    if inspected:
        return labels or {}
    if image_missing_locally(image, runner):
        return None
    raise CliRefusal(
        f"Error: image {image} could not be inspected, so its state is unknown. "
        f"Run 'docker image inspect {image}' to see why, then rerun."
    )


def bake_image(target: str, context: ImageBuildContext, run: CommandRunner | None = None) -> bool:
    digest_label = f"*.labels.{IMAGE_CONTEXT_DIGEST_LABEL}={context.digest}"
    cmd = ["docker", "buildx", "bake", "-f", str(BAKE_FILE), "--load", "--set", digest_label, target]
    # why: a SOURCE_COMMIT preset by the user would otherwise put a foreign commit on the image
    bake_environment = {**os.environ, SOURCE_COMMIT_VARIABLE: context.source_commit}
    runner = run or subprocess.run
    try:
        completed = runner(cmd, cwd=context.directory, env=bake_environment, check=False)
    except OSError:
        return False
    return completed.returncode == 0
