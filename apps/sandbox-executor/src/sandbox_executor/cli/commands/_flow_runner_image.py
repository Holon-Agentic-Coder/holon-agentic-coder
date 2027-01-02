from __future__ import annotations

import argparse
import logging
import subprocess
from collections.abc import Callable
from typing import Any

from sandbox_executor.agent_defaults import AGENT_IMAGE_MAPPING
from sandbox_executor.agent_id import normalise_agent_id
from sandbox_executor.cli.commands._installed_image_setup import (
    InstalledImageDeps,
    InstalledImageIssue,
    handle_installed_image_issue,
    is_installed_package,
    missing_image_check,
)
from sandbox_executor.cli.preflight import flow_dispatches_agent
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.image_setup import ORCHESTRATOR_IMAGE, ImageSelection
from sandbox_executor.preflight import preflight_skipped_by_env
from sandbox_executor.preflight_image_commit import ENGINE_SOURCE_DIR
from sandbox_executor.runner_image_check import (
    InstalledImageCheck,
    RunnerImageCheck,
    check_runner_image,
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


def _inspect_orchestrator_issue(check: ImageCheck) -> InstalledImageIssue | None:
    orchestrator = check(ORCHESTRATOR_IMAGE)
    if isinstance(orchestrator, InstalledImageCheck):
        return orchestrator if orchestrator.stale else None
    if orchestrator is None:
        return missing_image_check(ORCHESTRATOR_IMAGE)
    return None


def _handle_installed_flow_images(
    runner: str,
    image: str,
    found: InstalledImageCheck | None,
    check: ImageCheck,
) -> None:
    deps = InstalledImageDeps(check=check)
    selection = ImageSelection(runner)
    if isinstance(found, InstalledImageCheck):
        if not is_installed_package():
            if found.stale:
                handle_installed_image_issue(found, selection, (image,), deps=deps)
            return
        runner_issue = found if found.stale else None
        orchestrator_issue = _inspect_orchestrator_issue(check)
        issues = [issue for issue in (runner_issue, orchestrator_issue) if issue is not None]
        if issues:
            recheck_images = (image, ORCHESTRATOR_IMAGE) if found.stale else (ORCHESTRATOR_IMAGE,)
            handle_installed_image_issue(issues, selection, recheck_images, deps=deps)
        return
    if not is_installed_package():
        return
    issues = [issue for issue in (missing_image_check(image), _inspect_orchestrator_issue(check)) if issue is not None]
    if issues:
        handle_installed_image_issue(issues, selection, (image, ORCHESTRATOR_IMAGE), deps=deps)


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
    runner = normalise_agent_id(agent)
    image = AGENT_IMAGE_MAPPING.get(runner)
    if not image:
        return
    found = check(image)
    if found is None or isinstance(found, InstalledImageCheck):
        _handle_installed_flow_images(runner, image, found, check)
        return
    if not found.stale:
        return
    logger.info("Runner image %s is stale; rebuilding before the first stage: %s", image, found.describe())
    _rebuild_then_recheck(image, check, build)
