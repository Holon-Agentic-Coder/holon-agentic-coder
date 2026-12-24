from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import ModuleType
from typing import Any

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

PACKAGE_SOURCE = Path("src/sandbox_executor")
PACKAGED_INPUTS_DIR = f"{PACKAGE_SOURCE.name}/image_build_inputs"
IMAGE_BUILD_INPUTS = ("Dockerfile", "docker-bake.hcl", "entrypoint")
COMMIT_HELPERS = PACKAGE_SOURCE / "preflight_image_commit.py"
COMMIT_HELPERS_MODULE = "_holon_image_commit_helpers"
COMMIT_STAMP_NAME = "image_build_commit.txt"
STAMP_TARGETS = {
    "sdist": (PACKAGE_SOURCE / COMMIT_STAMP_NAME).as_posix(),
    "wheel": f"{PACKAGE_SOURCE.name}/{COMMIT_STAMP_NAME}",
}


def _load_commit_helpers(root: Path) -> ModuleType:
    helpers_path = root / COMMIT_HELPERS
    helpers = ModuleType(COMMIT_HELPERS_MODULE)
    helpers.__file__ = str(helpers_path)
    sys.modules[COMMIT_HELPERS_MODULE] = helpers
    # why: an import would write bytecode under src/ before hatchling collects the package files
    exec(compile(helpers_path.read_text(encoding="utf-8"), helpers_path, "exec"), helpers.__dict__)
    return helpers


def _checkout_commit(root: Path) -> str | None:
    helpers = _load_commit_helpers(root)
    if not helpers.tracks_engine_dockerfile(subprocess.run, root):
        return None
    return helpers.host_source_commit(subprocess.run, root)


class ImageBuildContextHook(BuildHookInterface):
    stamp_dir: Path | None = None

    def initialize(self, version: str, build_data: dict[str, Any]) -> None:
        # why: an editable install runs from the checkout, which already holds the inputs and its git commit
        if self.target_name not in STAMP_TARGETS or version == "editable":
            return
        root = Path(self.root)
        if self.target_name == "wheel":
            for build_input in IMAGE_BUILD_INPUTS:
                build_data["force_include"][str(root / build_input)] = f"{PACKAGED_INPUTS_DIR}/{build_input}"
        # why: a wheel built from an unpacked sdist has no git metadata, so the stamp the sdist carries is the truth
        if (root / PACKAGE_SOURCE / COMMIT_STAMP_NAME).is_file():
            return
        commit = _checkout_commit(root)
        if commit is not None:
            self._stamp_commit(commit, build_data)

    def _stamp_commit(self, commit: str, build_data: dict[str, Any]) -> None:
        self.stamp_dir = Path(tempfile.mkdtemp(prefix="holon-image-commit-"))
        stamp = self.stamp_dir / COMMIT_STAMP_NAME
        stamp.write_text(f"{commit}\n", encoding="utf-8")
        build_data["force_include"][str(stamp)] = STAMP_TARGETS[self.target_name]

    def finalize(self, version: str, build_data: dict[str, Any], artifact_path: str) -> None:
        if self.stamp_dir is not None:
            shutil.rmtree(self.stamp_dir, ignore_errors=True)
            self.stamp_dir = None
