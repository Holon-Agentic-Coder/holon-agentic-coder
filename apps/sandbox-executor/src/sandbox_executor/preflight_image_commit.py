from __future__ import annotations

import json
import logging
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

IMAGE_SOURCE_COMMIT_LABEL = "org.holon.source-commit"
FULL_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
ENGINE_SOURCE_DIR = Path(__file__).resolve().parents[2]
IMAGE_BUILD_INPUTS = ("src", "entrypoint", "Dockerfile")
GIT_TIMEOUT_SECONDS = 10.0
INSPECT_TIMEOUT_SECONDS = 10.0

CommandRunner = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class ImageCommitCheck:
    image: str
    image_commit: str | None
    host_commit: str | None
    build_inputs_changed: bool
    image_commit_found: bool = True

    @property
    def stale(self) -> bool:
        # why: inputs that cannot be compared are not known to match, so an unresolvable or missing label still blocks
        return self.build_inputs_changed or not self.image_commit_found or self.image_commit is None

    def describe(self) -> str:
        inputs = ", ".join(IMAGE_BUILD_INPUTS)
        if self.image_commit is None:
            verdict = f"cannot be compared: the image has no {IMAGE_SOURCE_COMMIT_LABEL} SHA label"
        elif not self.image_commit_found:
            verdict = "cannot be compared: the image commit is not in the host checkout's history"
        else:
            verdict = "differ" if self.build_inputs_changed else "match"
        return (
            f"image {self.image} built from {self.image_commit or 'unlabeled'}; "
            f"host engine at {self.host_commit or 'unresolved'}; build inputs ({inputs}) {verdict}"
        )


def _run_quietly(run: CommandRunner, cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str] | None:
    try:
        return run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _full_sha_or_none(value: object) -> str | None:
    if isinstance(value, str) and FULL_COMMIT_SHA_RE.match(value.strip()):
        return value.strip()
    return None


def _inspect_image_labels(image: str, run: CommandRunner) -> tuple[bool, dict[str, object] | None]:
    cmd = ["docker", "image", "inspect", "--format", "{{json .Config.Labels}}", image]
    completed = _run_quietly(run, cmd, INSPECT_TIMEOUT_SECONDS)
    if completed is None or completed.returncode != 0:
        return False, None
    try:
        labels = json.loads(completed.stdout or "")
    except json.JSONDecodeError:
        return False, None
    if labels is None:
        return True, None
    if not isinstance(labels, dict):
        return False, None
    return True, labels


def read_image_source_commit(image: str, run: CommandRunner) -> str | None:
    inspected, labels = _inspect_image_labels(image, run)
    if not inspected or labels is None:
        return None
    return _full_sha_or_none(labels.get(IMAGE_SOURCE_COMMIT_LABEL))


def host_source_commit(run: CommandRunner, source_dir: Path) -> str | None:
    completed = _run_quietly(run, ["git", "-C", str(source_dir), "rev-parse", "HEAD"], GIT_TIMEOUT_SECONDS)
    if completed is None or completed.returncode != 0:
        return None
    return _full_sha_or_none(completed.stdout)


def tracks_engine_dockerfile(run: CommandRunner, source_dir: Path) -> bool:
    # why: an installed package can sit inside an unrelated git repo whose history never holds the image commit
    cmd = ["git", "-C", str(source_dir), "ls-files", "--error-unmatch", "--", "Dockerfile"]
    completed = _run_quietly(run, cmd, GIT_TIMEOUT_SECONDS)
    return completed is not None and completed.returncode == 0


def commit_exists(run: CommandRunner, source_dir: Path, commit: str) -> bool:
    cmd = ["git", "-C", str(source_dir), "cat-file", "-e", f"{commit}^{{commit}}"]
    completed = _run_quietly(run, cmd, GIT_TIMEOUT_SECONDS)
    return completed is not None and completed.returncode == 0


def build_inputs_changed_since(run: CommandRunner, source_dir: Path, image_commit: str) -> bool:
    # why: the label records only HEAD, so uncommitted build-input edits cannot be shown in the image and count as stale
    cmd = ["git", "-C", str(source_dir), "diff", "--quiet", image_commit, "--", *IMAGE_BUILD_INPUTS]
    completed = _run_quietly(run, cmd, GIT_TIMEOUT_SECONDS)
    if completed is None or completed.returncode != 0:
        return True
    # why: git diff ignores untracked files, yet a new uncommitted module under src/ is still absent from the image
    cmd = ["git", "-C", str(source_dir), "ls-files", "--others", "--exclude-standard", "--", *IMAGE_BUILD_INPUTS]
    untracked = _run_quietly(run, cmd, GIT_TIMEOUT_SECONDS)
    return untracked is None or untracked.returncode != 0 or bool(untracked.stdout.strip())


def check_image_source_commit(
    image: str, run: CommandRunner | None = None, source_dir: Path = ENGINE_SOURCE_DIR
) -> ImageCommitCheck | None:
    runner = run if run is not None else subprocess.run
    inspected, labels = _inspect_image_labels(image, runner)
    if not inspected:
        logger.warning("Image %s could not be inspected; skipping the commit check", image)
        return None
    host_commit = host_source_commit(runner, source_dir) if tracks_engine_dockerfile(runner, source_dir) else None
    if host_commit is None:
        logger.warning("Host engine at %s is not an engine git checkout; skipping the image commit check.", source_dir)
        return None
    image_commit = _full_sha_or_none(labels.get(IMAGE_SOURCE_COMMIT_LABEL)) if labels is not None else None
    if image_commit is None or not commit_exists(runner, source_dir, image_commit):
        return ImageCommitCheck(
            image=image,
            image_commit=image_commit,
            host_commit=host_commit,
            build_inputs_changed=False,
            image_commit_found=False,
        )
    check = ImageCommitCheck(
        image=image,
        image_commit=image_commit,
        host_commit=host_commit,
        build_inputs_changed=build_inputs_changed_since(runner, source_dir, image_commit),
    )
    if image_commit != host_commit and not check.stale:
        logger.info("Image %s is from an older commit but its build inputs are unchanged: %s", image, check.describe())
    return check
