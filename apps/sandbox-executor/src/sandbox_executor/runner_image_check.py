from __future__ import annotations

import logging
import subprocess
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from sandbox_executor import preflight_image_commit
from sandbox_executor.image_build_context import (
    BUILD_FILES,
    CONTEXT_TEMP_PREFIX,
    DISPATCHER,
    PACKAGE_DIR,
    PACKAGED_INPUTS_DIRNAME,
    ImageBuildContext,
    ImageContextError,
    assemble_image_build_context,
)
from sandbox_executor.preflight_image_commit import (
    IMAGE_SOURCE_COMMIT_LABEL,
    CommandRunner,
    ImageCommitCheck,
    _full_sha_or_none,
)
from sandbox_executor.preflight_output import STALE_IMAGE_HINT
from sandbox_executor.runners import RUNNER_SPECS

logger = logging.getLogger(__name__)

IMAGE_CONTEXT_DIGEST_LABEL = "org.holon.build-context-digest"


def is_installed_package(package_dir: Path = PACKAGE_DIR) -> bool:
    return (package_dir / PACKAGED_INPUTS_DIRNAME).is_dir()


def runner_for_image(image: str) -> str:
    for runner_id, spec in RUNNER_SPECS.items():
        if spec.image == image:
            return runner_id
    return image.removeprefix("holon/agent-")


def image_stale_reason(labels: Mapping[str, object], context: ImageBuildContext) -> str | None:
    if IMAGE_CONTEXT_DIGEST_LABEL not in labels:
        return f"it has no {IMAGE_CONTEXT_DIGEST_LABEL} label"
    if labels[IMAGE_CONTEXT_DIGEST_LABEL] != context.digest:
        return "it was built from other build inputs"
    image_commit = _full_sha_or_none(labels.get(IMAGE_SOURCE_COMMIT_LABEL))
    if image_commit is None and _full_sha_or_none(context.source_commit) is not None:
        return f"its {IMAGE_SOURCE_COMMIT_LABEL} label holds no full commit"
    return None


@dataclass(frozen=True)
class InstalledImageCheck:
    image: str
    runner: str
    image_digest: str | None
    installed_digest: str | None
    reason: str = ""

    @property
    def stale(self) -> bool:
        return bool(self.reason)

    @property
    def fix_command(self) -> str:
        return f"holon setup --agent {self.runner}"

    def describe(self) -> str:
        if not self.stale:
            return (
                f"image {self.image} matches installed package "
                f"({IMAGE_CONTEXT_DIGEST_LABEL}={self.installed_digest})"
            )
        image_value = self.image_digest or "none"
        if self.installed_digest is None:
            return (
                f"image {self.image} has {IMAGE_CONTEXT_DIGEST_LABEL}={image_value}; "
                f"installed build context could not be read: {self.reason}"
            )
        return (
            f"image {self.image} has {IMAGE_CONTEXT_DIGEST_LABEL}={image_value}, "
            f"installed package expects {self.installed_digest} ({self.reason})"
        )


RunnerImageCheck = ImageCommitCheck | InstalledImageCheck


def stale_image_hint(check: RunnerImageCheck) -> str:
    if isinstance(check, InstalledImageCheck):
        return (
            f"Run '{check.fix_command}' to rebuild the runner image for the installed package, "
            "or pass --skip-preflight (HOLON_SKIP_PREFLIGHT=1) to launch anyway."
        )
    return STALE_IMAGE_HINT


def installed_stale_message(check: InstalledImageCheck) -> str:
    return f"{check.describe()}; run '{check.fix_command}' to rebuild it."


def _image_digest(labels: Mapping[str, object] | None) -> str | None:
    if labels is None:
        return None
    value = labels.get(IMAGE_CONTEXT_DIGEST_LABEL)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _require_packaged_inputs(package_dir: Path) -> None:
    packaged_inputs = package_dir / PACKAGED_INPUTS_DIRNAME
    for filename in BUILD_FILES:
        if not (packaged_inputs / filename).is_file():
            raise FileNotFoundError(f"missing packaged build input {packaged_inputs / filename}")
    if not (packaged_inputs / DISPATCHER).is_file():
        raise FileNotFoundError(f"missing packaged build input {packaged_inputs / DISPATCHER}")


def _check_installed_image(image: str, runner: CommandRunner, package_dir: Path) -> InstalledImageCheck | None:
    inspected, labels = preflight_image_commit._inspect_image_labels(image, runner)
    if not inspected:
        logger.warning("Image %s could not be inspected; skipping the digest check", image)
        return None
    image_digest = _image_digest(labels)
    runner_id = runner_for_image(image)
    try:
        _require_packaged_inputs(package_dir)
        with tempfile.TemporaryDirectory(prefix=CONTEXT_TEMP_PREFIX) as directory:
            context = assemble_image_build_context(Path(directory), package_dir, runner)
    except (ImageContextError, OSError) as exc:
        return InstalledImageCheck(
            image=image,
            runner=runner_id,
            image_digest=image_digest,
            installed_digest=None,
            reason=str(exc),
        )
    reason = image_stale_reason(labels or {}, context)
    return InstalledImageCheck(
        image=image,
        runner=runner_id,
        image_digest=image_digest,
        installed_digest=context.digest,
        reason=reason or "",
    )


def check_runner_image(
    image: str, run: CommandRunner | None = None, package_dir: Path = PACKAGE_DIR
) -> RunnerImageCheck | None:
    if not is_installed_package(package_dir):
        if package_dir == PACKAGE_DIR and run is None:
            return preflight_image_commit.check_image_source_commit(image)
        if package_dir == PACKAGE_DIR:
            return preflight_image_commit.check_image_source_commit(image, run=run)
        return preflight_image_commit.check_image_source_commit(image, run=run, source_dir=package_dir.parents[1])
    return _check_installed_image(image, run if run is not None else subprocess.run, package_dir)
