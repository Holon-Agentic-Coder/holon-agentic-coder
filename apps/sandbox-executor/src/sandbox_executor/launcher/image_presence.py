import re
import subprocess
import sys
from collections.abc import Callable

NEVER_PULL_OPTION = "--pull=never"
BUILD_IMAGES_COMMAND = "make build-images"
# why: docker run exits 125 when the engine itself refuses to create the container.
ENGINE_REFUSED_EXIT_CODE = 125
IMAGE_INSPECT_TIMEOUT_SECONDS = 10.0
_NO_SUCH_IMAGE = re.compile(r"no such image", re.IGNORECASE)


def engine_refused_missing_image(exit_code: int | None, output: str) -> bool:
    return exit_code == ENGINE_REFUSED_EXIT_CODE and _NO_SUCH_IMAGE.search(output or "") is not None


def missing_image_message(image: str) -> str:
    return (
        f"The local image {image} is missing, and Holon never pulls the images that receive credentials. "
        f"Build it in a Holon checkout with {BUILD_IMAGES_COMMAND}, then rerun."
    )


def image_missing_locally(image: str, run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run) -> bool:
    try:
        probe = run(
            ["docker", "image", "inspect", "--format", "{{.Id}}", image],
            capture_output=True,
            text=True,
            check=False,
            timeout=IMAGE_INSPECT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return probe.returncode != 0 and _NO_SUCH_IMAGE.search(probe.stderr or "") is not None


def refused_launch_exit_code(
    exit_code: int, image: str, run: Callable[..., subprocess.CompletedProcess[str]] | None = None
) -> int:
    if exit_code != ENGINE_REFUSED_EXIT_CODE or not image_missing_locally(image, run or subprocess.run):
        return exit_code
    print(f"Error: {missing_image_message(image)}", file=sys.stderr)
    return 1
