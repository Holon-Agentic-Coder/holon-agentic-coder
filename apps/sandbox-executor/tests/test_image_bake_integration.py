from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.image_build_context import ImageBuildContext, assemble_image_build_context
from sandbox_executor.image_setup import EVERY_IMAGE, IMAGE_PREFIX
from sandbox_executor.image_setup_docker import BAKE_FILE, bake_image

BAKE_PRINT_TIMEOUT_SECONDS = 60
FOREIGN_COMMIT = "f" * 40


def buildx_available() -> bool:
    if shutil.which("docker") is None:
        return False
    probe = subprocess.run(["docker", "buildx", "version"], capture_output=True, check=False, timeout=30)
    return probe.returncode == 0


@dataclass
class PrintingBake:
    printed: dict[str, Any] = field(default_factory=dict)

    def __call__(self, cmd: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        printing_cmd = [*cmd[:3], "--print", *cmd[3:]]
        assert printing_cmd[:4] == ["docker", "buildx", "bake", "--print"]
        completed = subprocess.run(
            printing_cmd, capture_output=True, text=True, timeout=BAKE_PRINT_TIMEOUT_SECONDS, **options
        )
        assert completed.returncode == 0, completed.stderr
        self.printed = json.loads(completed.stdout)
        return completed


@pytest.fixture
def context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ImageBuildContext:
    if not buildx_available():
        pytest.skip("docker buildx is not available")
    monkeypatch.setenv("SOURCE_COMMIT", FOREIGN_COMMIT)
    return assemble_image_build_context(tmp_path / "context")


@pytest.mark.integration_test
def test_bake_prints_both_labels_and_the_assembled_context_for_every_target(context: ImageBuildContext) -> None:
    for image in EVERY_IMAGE.images:
        name = image.removeprefix(IMAGE_PREFIX)
        bake = PrintingBake()
        assert bake_image(name, context, bake)
        assert list(bake.printed["target"]) == [name]
        target = bake.printed["target"][name]
        assert target["labels"] == {
            "org.holon.source-commit": context.source_commit,
            "org.holon.build-context-digest": context.digest,
        }
        assert target["args"]["SOURCE_COMMIT"] == context.source_commit
        assert target["tags"] == [image]
        build_directory = (context.directory / target["context"]).resolve()
        assert build_directory.is_relative_to(context.directory)
        assert (build_directory / target["dockerfile"]).is_file()


@pytest.mark.integration_test
def test_default_group_of_bake_holds_every_image(context: ImageBuildContext) -> None:
    bake = PrintingBake()
    bake(["docker", "buildx", "bake", "-f", str(BAKE_FILE)], cwd=context.directory)
    default_images = {f"{IMAGE_PREFIX}{name}" for name in bake.printed["group"]["default"]["targets"]}
    assert default_images == set(EVERY_IMAGE.images)
