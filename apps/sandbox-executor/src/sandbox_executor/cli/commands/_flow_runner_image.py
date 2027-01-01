from __future__ import annotations

import argparse
import logging
import subprocess
from collections.abc import Callable
from typing import Any

from sandbox_executor.agent_defaults import AGENT_IMAGE_MAPPING
from sandbox_executor.agent_id import normalise_agent_id
from sandbox_executor.cli.preflight import flow_dispatches_agent
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.preflight import preflight_skipped_by_env
from sandbox_executor.preflight_image_commit import ENGINE_SOURCE_DIR
from sandbox_executor.runner_image_check import (
    InstalledImageCheck,
    RunnerImageCheck,
    check_runner_image,
    installed_stale_message,
)

logger = logging.getLogger(__name__)

_BUILD_TIMEOUT_SECONDS = 3600

ImageCheck = Callable[[str], RunnerImageCheck | None]


def _image_refresh_skipped(args: argparse.Namespace, context: Any | None) -> bool:
    dry_run = context.dry_run if context is not None else getattr(args, "dry_run", False)
    return (
        bool(dry_run)
        or bool(getattr(args, "skip_preflight", False))
        # why: HOLON_SKIP_PREFLIGHT equals --skip-preflight, the way past a stale image, so it must not rebuild
        or preflight_skipped_by_env()
        or not flow_dispatches_agent(getattr(args, "from_stage", None))
    )


def rebuild_runner_images() -> int:
    script = ENGINE_SOURCE_DIR / "build_all_images.sh"
    if not script.is_file():
        logger.warning("Cannot rebuild the runner images: %s does not exist", script)
        return -1
    # why: concurrent flows may each bake once; the buildx cache serves the second bake until a rebuild lock lands
    try:
        completed = subprocess.run(["bash", str(script)], check=False, timeout=_BUILD_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        logger.warning("Rebuilding the runner images timed out after %d s", _BUILD_TIMEOUT_SECONDS)
        return -1
    except OSError as exc:
        logger.warning("Rebuilding the runner images could not start: %s", exc)
        return -1
    return completed.returncode


def _rebuild_then_recheck(image: str, check: ImageCheck, build: Callable[[], int]) -> None:
    exit_code = build()
    if exit_code != 0:
        raise CliRefusal(
            f"Error: rebuilding runner image {image} failed with exit code {exit_code}; "
            "run apps/sandbox-executor/build_all_images.sh or pass --skip-preflight"
        )
    after = check(image)
    if after is not None and after.stale:
        raise CliRefusal(f"Error: runner image {image} is still stale after one rebuild: {after.describe()}")


def refresh_stale_runner_image(
    args: argparse.Namespace,
    context: Any | None,
    agent: str,
    *,
    check: ImageCheck = check_runner_image,
    build: Callable[[], int] = rebuild_runner_images,
) -> None:
    if _image_refresh_skipped(args, context):
        return
    image = AGENT_IMAGE_MAPPING.get(normalise_agent_id(agent))
    if not image:
        return
    found = check(image)
    if found is None or not found.stale:
        return
    if isinstance(found, InstalledImageCheck):
        raise CliRefusal(f"Error: {installed_stale_message(found)}")
    logger.info("Runner image %s is stale; rebuilding before the first stage: %s", image, found.describe())
    _rebuild_then_recheck(image, check, build)
