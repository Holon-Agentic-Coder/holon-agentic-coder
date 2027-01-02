from __future__ import annotations

import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from sandbox_executor.agent_defaults import (
    AGENT_IMAGE_MAPPING,
    MissingAgentRunnerError,
    UnmappedAgentRunnerError,
    normalise_agent_id,
    resolve_agent_runner,
)
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.image_build_context import PACKAGE_DIR, PACKAGED_INPUTS_DIRNAME
from sandbox_executor.image_setup import EVERY_IMAGE, ORCHESTRATOR_IMAGE, ImageSelection, build_selected_images
from sandbox_executor.launcher.image_presence import image_missing_locally
from sandbox_executor.preflight import preflight_skipped_by_env
from sandbox_executor.runner_image_check import (
    InstalledImageCheck,
    RunnerImageCheck,
    check_runner_image,
    runner_for_image,
)

_ACCEPTED_ANSWERS = frozenset({"y", "yes"})


def is_installed_package(package_dir: Path | None = None) -> bool:
    root = PACKAGE_DIR if package_dir is None else package_dir
    return (root / PACKAGED_INPUTS_DIRNAME).is_dir()


def is_interactive() -> bool:
    stdin = sys.stdin
    stdout = sys.stdout
    return stdin is not None and stdout is not None and bool(stdin.isatty() and stdout.isatty())


@dataclass(frozen=True)
class MissingInstalledImage:
    image: str
    runner: str

    @property
    def stale(self) -> bool:
        return True

    def describe(self) -> str:
        return f"image {self.image} is missing locally"


InstalledImageIssue = InstalledImageCheck | MissingInstalledImage


def missing_image_check(
    image: str,
    *,
    runner: str | None = None,
    is_missing: Callable[[str], bool] | None = None,
) -> MissingInstalledImage | None:
    probe = image_missing_locally if is_missing is None else is_missing
    if probe(image):
        return MissingInstalledImage(image=image, runner=runner or runner_for_image(image))
    return None


@dataclass(frozen=True)
class InstalledImageDeps:
    check: Callable[[str], RunnerImageCheck | None] = field(default_factory=lambda: check_runner_image)
    is_missing: Callable[[str], bool] = field(default_factory=lambda: image_missing_locally)
    is_tty: Callable[[], bool] = field(default_factory=lambda: is_interactive)
    prompt: Callable[[str], str] = field(default_factory=lambda: input)
    build: Callable[[ImageSelection], None] = field(default_factory=lambda: build_selected_images)
    package_dir: Path = field(default_factory=lambda: PACKAGE_DIR)


def _inspect_issue(image: str, deps: InstalledImageDeps) -> InstalledImageIssue | None:
    found = deps.check(image)
    if isinstance(found, InstalledImageCheck):
        return found if found.stale else None
    if found is None:
        return missing_image_check(image, is_missing=deps.is_missing)
    return None


def _refusal_message(
    issues: Sequence[InstalledImageIssue],
    selection: ImageSelection,
    *,
    after_build: bool = False,
) -> str:
    details = "; ".join(issue.describe() for issue in issues)
    if after_build:
        return f"Error: {details}; still not ready after building; run '{selection.repeat_command}'."
    return f"Error: {details}; run '{selection.repeat_command}'."


def _accepts_build_prompt(
    issues: Sequence[InstalledImageIssue],
    selection: ImageSelection,
    deps: InstalledImageDeps,
) -> bool:
    for issue in issues:
        print(issue.describe(), flush=True)
    try:
        answer = deps.prompt(f"Build required images now ({selection.repeat_command})? [y/N]: ")
    except (EOFError, KeyboardInterrupt):
        return False
    return answer.strip().lower() in _ACCEPTED_ANSWERS


def handle_installed_image_issue(
    issues: InstalledImageIssue | Sequence[InstalledImageIssue],
    selection: ImageSelection,
    recheck_images: Sequence[str],
    *,
    deps: InstalledImageDeps | None = None,
) -> None:
    active = deps or InstalledImageDeps()
    issue_list = [issues] if isinstance(issues, (InstalledImageCheck, MissingInstalledImage)) else list(issues)
    if not issue_list:
        return
    if not active.is_tty() or not _accepts_build_prompt(issue_list, selection, active):
        raise CliRefusal(_refusal_message(issue_list, selection))
    active.build(selection)
    remaining = [issue for image in recheck_images if (issue := _inspect_issue(image, active)) is not None]
    if remaining:
        raise CliRefusal(_refusal_message(remaining, selection, after_build=True))


def ensure_installed_images(
    agent: str,
    *,
    include_orchestrator: bool = False,
    skip: bool = False,
    dry_run: bool = False,
    deps: InstalledImageDeps | None = None,
) -> None:
    active = deps or InstalledImageDeps()
    if skip or dry_run or preflight_skipped_by_env() or not is_installed_package(active.package_dir):
        return
    runner = normalise_agent_id(agent)
    runner_image = AGENT_IMAGE_MAPPING.get(runner)
    if not runner_image:
        return
    images = list(dict.fromkeys((runner_image, ORCHESTRATOR_IMAGE) if include_orchestrator else (runner_image,)))
    issues = [issue for image in images if (issue := _inspect_issue(image, active)) is not None]
    if issues:
        handle_installed_image_issue(issues, ImageSelection(runner), images, deps=active)


def _orchestrator_selection(agent: str | None) -> ImageSelection:
    try:
        resolved = resolve_agent_runner(agent, log=False)
    except (MissingAgentRunnerError, UnmappedAgentRunnerError):
        return EVERY_IMAGE
    return ImageSelection(normalise_agent_id(resolved.value))


def ensure_installed_orchestrator_image(
    agent: str | None = None,
    *,
    skip: bool = False,
    dry_run: bool = False,
    deps: InstalledImageDeps | None = None,
) -> None:
    active = deps or InstalledImageDeps()
    if skip or dry_run or preflight_skipped_by_env() or not is_installed_package(active.package_dir):
        return
    issue = _inspect_issue(ORCHESTRATOR_IMAGE, active)
    if issue is None:
        return
    selection = _orchestrator_selection(agent)
    handle_installed_image_issue([issue], selection, (ORCHESTRATOR_IMAGE,), deps=active)
