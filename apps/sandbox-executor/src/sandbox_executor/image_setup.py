from __future__ import annotations

import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from sandbox_executor.agent_id import normalise_agent_id
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.image_build_context import (
    CONTEXT_TEMP_PREFIX,
    PACKAGE_DIR,
    ImageBuildContext,
    ImageContextError,
    assemble_image_build_context,
)
from sandbox_executor.image_setup_docker import (
    IMAGE_CONTEXT_DIGEST_LABEL,
    bake_image,
    read_image_labels,
    require_docker_daemon,
    require_docker_for_build,
)
from sandbox_executor.preflight_image_commit import IMAGE_SOURCE_COMMIT_LABEL, CommandRunner, _full_sha_or_none
from sandbox_executor.runners import RUNNER_SPECS

IMAGE_PREFIX = "holon/"
BASE_IMAGE = f"{IMAGE_PREFIX}base"
ORCHESTRATOR_IMAGE = f"{IMAGE_PREFIX}orchestrator"
MISSING_REASON = "it is missing"


class ImageState(StrEnum):
    PRESENT = "present"
    MISSING = "missing"
    STALE = "stale"


@dataclass(frozen=True)
class ImageStatus:
    image: str
    state: ImageState
    reason: str = ""


@dataclass(frozen=True)
class ImageSelection:
    runner: str | None

    @property
    def images(self) -> tuple[str, ...]:
        if self.runner is None:
            runner_images = [spec.image for spec in RUNNER_SPECS.values()]
        else:
            runner_images = [RUNNER_SPECS[normalise_agent_id(self.runner)].image]
        return (BASE_IMAGE, ORCHESTRATOR_IMAGE, *runner_images)

    @property
    def repeat_command(self) -> str:
        return "holon setup --all" if self.runner is None else f"holon setup --agent {self.runner}"


EVERY_IMAGE = ImageSelection(runner=None)


@dataclass(frozen=True)
class BuildOutcome:
    failures: list[str]
    not_started: list[str]


@contextmanager
def _assembled_context(package_dir: Path, run: CommandRunner | None) -> Generator[ImageBuildContext]:
    with tempfile.TemporaryDirectory(prefix=CONTEXT_TEMP_PREFIX) as directory:
        try:
            context = assemble_image_build_context(Path(directory), package_dir, run)
        except (ImageContextError, OSError) as exc:
            raise CliRefusal(f"Error: the image build context could not be assembled: {exc}") from exc
        yield context


def _stale_reason(labels: dict[str, object], context: ImageBuildContext) -> str | None:
    if IMAGE_CONTEXT_DIGEST_LABEL not in labels:
        return f"it has no {IMAGE_CONTEXT_DIGEST_LABEL} label"
    if labels[IMAGE_CONTEXT_DIGEST_LABEL] != context.digest:
        return "it was built from other build inputs"
    image_commit = _full_sha_or_none(labels.get(IMAGE_SOURCE_COMMIT_LABEL))
    if image_commit is None and _full_sha_or_none(context.source_commit) is not None:
        return f"its {IMAGE_SOURCE_COMMIT_LABEL} label holds no full commit"
    return None


def _image_status(image: str, context: ImageBuildContext, run: CommandRunner | None) -> ImageStatus:
    labels = read_image_labels(image, run)
    if labels is None:
        return ImageStatus(image, ImageState.MISSING)
    reason = _stale_reason(labels, context)
    return ImageStatus(image, ImageState.PRESENT) if reason is None else ImageStatus(image, ImageState.STALE, reason)


def _build_problem(image: str, context: ImageBuildContext, run: CommandRunner | None) -> str | None:
    if not bake_image(image.removeprefix(IMAGE_PREFIX), context, run):
        return "docker buildx bake failed"
    try:
        labels = read_image_labels(image, run)
    except CliRefusal as refusal:
        return refusal.message.removeprefix("Error: ")
    if labels is None:
        return "docker buildx bake reported success, but the image is missing"
    expected = {IMAGE_CONTEXT_DIGEST_LABEL: context.digest, IMAGE_SOURCE_COMMIT_LABEL: context.source_commit}
    wrong = [label for label, value in expected.items() if labels.get(label) != value]
    if wrong:
        return f"docker buildx bake reported success, but the image has another value for {', '.join(wrong)}"
    return None


def _build_in_order(outdated: list[ImageStatus], context: ImageBuildContext, run: CommandRunner | None) -> BuildOutcome:
    failures: list[str] = []
    for position, status in enumerate(outdated, start=1):
        # why: an unflushed line would appear after the output Docker writes to the same terminal
        print(f"Building {status.image}: {status.reason or MISSING_REASON}.", flush=True)
        problem = _build_problem(status.image, context, run)
        if problem is None:
            continue
        failures.append(f"{status.image}: {problem}")
        if status.image == BASE_IMAGE:
            return BuildOutcome(failures, [later.image for later in outdated[position:]])
    return BuildOutcome(failures, [])


def _refuse_failed_builds(outcome: BuildOutcome, repeat_command: str) -> None:
    if not outcome.failures:
        return
    lines = ["Error: these images were not built:", *(f"  {failure}" for failure in outcome.failures)]
    if outcome.not_started:
        lines.append(f"Not started, because the base image failed: {', '.join(outcome.not_started)}")
    lines.append(f"Fix the cause, then run again: {repeat_command}")
    raise CliRefusal("\n".join(lines))


def build_selected_images(
    selection: ImageSelection, run: CommandRunner | None = None, package_dir: Path = PACKAGE_DIR
) -> None:
    require_docker_for_build(run)
    with _assembled_context(package_dir, run) as context:
        statuses = [_image_status(image, context, run) for image in selection.images]
        outdated = [status for status in statuses if status.state is not ImageState.PRESENT]
        if not outdated:
            print(f"The images are up to date: {', '.join(selection.images)}")
            return
        outcome = _build_in_order(outdated, context, run)
    _refuse_failed_builds(outcome, selection.repeat_command)
    print(f"The images are ready: {', '.join(selection.images)}")


def read_image_statuses(run: CommandRunner | None = None, package_dir: Path = PACKAGE_DIR) -> list[ImageStatus]:
    require_docker_daemon(run)
    with _assembled_context(package_dir, run) as context:
        return [_image_status(image, context, run) for image in EVERY_IMAGE.images]
