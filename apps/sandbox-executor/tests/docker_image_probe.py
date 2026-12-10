import subprocess

IMAGE_PROBE_TIMEOUT_SECONDS = 15


def docker_image_available(image_name: str) -> bool:
    try:
        # why: docker run exits 125 for an unresolvable image, so rejecting only 127 would pass without running anything
        probe = subprocess.run(
            ["docker", "image", "inspect", image_name],
            capture_output=True,
            text=True,
            timeout=IMAGE_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        # why: a daemon that does not answer in time counts as an unbuilt image, so real-image tests skip, not stall a worker
        return False
    return probe.returncode == 0
