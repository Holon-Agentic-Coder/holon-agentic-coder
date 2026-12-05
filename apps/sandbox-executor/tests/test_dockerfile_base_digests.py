import pathlib
import re

import pytest

DOCKERFILE_PATH = pathlib.Path(__file__).parent.parent / "Dockerfile"

FROM_LINE = re.compile(r"^FROM\s+(?:--platform=\S+\s+)?(\S+)(?:\s+AS\s+(\S+))?\s*$", flags=re.MULTILINE | re.IGNORECASE)
DIGEST_PIN = re.compile(r"@sha256:[0-9a-f]{64}$")
UV_DIGEST = "96f40d3904aad8d0bd010539001d36c8e2188b981e1334471a90c4a1d93bb490"


def _stages(dockerfile: str) -> list[tuple[str, str]]:
    return [(match.group(1), match.group(2) or "") for match in FROM_LINE.finditer(dockerfile)]


def _external_images(dockerfile: str) -> list[str]:
    earlier_aliases: set[str] = set()
    external = []
    for image, alias in _stages(dockerfile):
        if image not in earlier_aliases and image != "scratch":
            external.append(image)
        earlier_aliases.add(alias)
    return external


def _unpinned_images(dockerfile: str) -> list[str]:
    return [image for image in _external_images(dockerfile) if not DIGEST_PIN.search(image)]


def _stage_image(dockerfile: str, alias: str) -> str:
    return next(image for image, stage_alias in _stages(dockerfile) if stage_alias == alias)


def test_every_external_base_image_is_digest_pinned() -> None:
    dockerfile = DOCKERFILE_PATH.read_text(encoding="utf-8")
    assert _external_images(dockerfile)
    assert _unpinned_images(dockerfile) == []


def test_dockerfile_pulls_exactly_the_uv_and_python_images() -> None:
    external = _external_images(DOCKERFILE_PATH.read_text(encoding="utf-8"))
    assert len(external) == 2
    assert external[0].startswith("ghcr.io/astral-sh/uv:")
    assert external[1].startswith("python:")


def test_pinned_base_images_keep_their_tags() -> None:
    dockerfile = DOCKERFILE_PATH.read_text(encoding="utf-8")
    assert _stage_image(dockerfile, "uv-bin").startswith("ghcr.io/astral-sh/uv:${UV_VERSION}@sha256:")
    assert re.fullmatch(r"python:\d+\.\d+-slim@sha256:[0-9a-f]{64}", _stage_image(dockerfile, "holon-base"))


@pytest.mark.parametrize(
    "image",
    [
        "python:3.13-slim",
        f"ghcr.io/astral-sh/uv:0.13.7@sha256:{UV_DIGEST.upper()}",
        f"ghcr.io/astral-sh/uv:0.13.7@sha256:{UV_DIGEST[:63]}",
        f"ghcr.io/astral-sh/uv:0.13.7@sha512:{UV_DIGEST * 2}",
    ],
)
def test_malformed_or_missing_digest_is_reported(image: str) -> None:
    assert _unpinned_images(f"FROM {image} AS base\n") == [image]


def test_stage_built_from_an_earlier_alias_is_not_external() -> None:
    dockerfile = f"FROM python:3.13-slim@sha256:{UV_DIGEST} AS base\nFROM base AS agent\n"
    assert _external_images(dockerfile) == [f"python:3.13-slim@sha256:{UV_DIGEST}"]


def test_alias_defined_only_later_is_external() -> None:
    dockerfile = f"FROM base AS agent\nFROM python:3.13-slim@sha256:{UV_DIGEST} AS base\n"
    assert _unpinned_images(dockerfile) == ["base"]


def test_platform_flag_does_not_hide_an_unpinned_image() -> None:
    assert _unpinned_images("FROM --platform=$BUILDPLATFORM node:24 AS tools\n") == ["node:24"]
