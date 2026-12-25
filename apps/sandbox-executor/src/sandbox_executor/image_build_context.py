from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from sandbox_executor.image_build_commit import resolve_source_commit
from sandbox_executor.preflight_image_commit import CommandRunner

PACKAGE_DIR = Path(__file__).resolve().parent
PACKAGED_INPUTS_DIRNAME = "image_build_inputs"
CONTEXT_APP_DIR = PurePosixPath("apps/sandbox-executor")
BUILD_FILES = ("Dockerfile", "docker-bake.hcl")
ENTRYPOINT_DIRNAME = "entrypoint"
DISPATCHER = PurePosixPath(ENTRYPOINT_DIRNAME, "role_dispatcher.sh")
SOURCE_SUFFIXES = frozenset({".py", ".json"})
ENTRYPOINT_SUFFIXES = frozenset({".sh", ".py"})
DATA_SUFFIX = ".json"
CREDENTIAL_NAME_MARKERS = ("credential", "secret")
SKIPPED_DIRNAMES = frozenset(
    {"__pycache__", "tests", ".pytest_cache", ".mypy_cache", ".ruff_cache", PACKAGED_INPUTS_DIRNAME}
)
EXECUTABLE_MODE = 0o755
REGULAR_FILE_MODE = 0o644
CONTEXT_TEMP_PREFIX = "holon-image-context-"


@dataclass(frozen=True)
class ImageBuildContext:
    directory: Path
    digest: str
    source_commit: str


def build_inputs_root(package_dir: Path) -> Path:
    packaged_inputs = package_dir / PACKAGED_INPUTS_DIRNAME
    checkout_app_dir = package_dir.parents[1]
    for candidate in (packaged_inputs, checkout_app_dir):
        if (candidate / BUILD_FILES[0]).is_file():
            return candidate
    raise FileNotFoundError(f"no image build inputs in {packaged_inputs} or {checkout_app_dir}")


def _is_selected_source(path: Path, suffixes: frozenset[str]) -> bool:
    if path.suffix not in suffixes or path.name.startswith(".") or path.is_symlink() or not path.is_file():
        return False
    # why: package modules may be named after credentials, but a credential-named data file may hold one
    return path.suffix != DATA_SUFFIX or not any(marker in path.stem.lower() for marker in CREDENTIAL_NAME_MARKERS)


def _copied_source_files(root: Path, suffixes: frozenset[str]) -> list[PurePosixPath]:
    copied: list[PurePosixPath] = []
    for current, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            dirname
            for dirname in dirnames
            if dirname not in SKIPPED_DIRNAMES and not dirname.startswith(".") and not dirname.endswith(".egg-info")
        ]
        for name in filenames:
            path = Path(current, name)
            if _is_selected_source(path, suffixes):
                copied.append(PurePosixPath(path.relative_to(root).as_posix()))
    return sorted(copied, key=str)


def content_digest(directory: Path) -> str:
    files = sorted((path.relative_to(directory).as_posix(), path) for path in directory.rglob("*") if path.is_file())
    digest = hashlib.sha256()
    for relative_path, path in files:
        content = path.read_bytes()
        digest.update(relative_path.encode("utf-8") + b"\0" + str(len(content)).encode("ascii") + b"\0")
        digest.update(content)
    return f"sha256:{digest.hexdigest()}"


def _prepared_destination(destination: Path | None, source_roots: tuple[Path, ...]) -> Path:
    if destination is None:
        return Path(tempfile.mkdtemp(prefix=CONTEXT_TEMP_PREFIX))
    resolved = destination.resolve()
    if any(resolved.is_relative_to(root.resolve()) for root in source_roots):
        raise ValueError(f"image build context destination {destination} lies inside its own sources")
    resolved.mkdir(parents=True, exist_ok=True)
    # why: a leftover file would silently enter both the digest and the image build
    if any(resolved.iterdir()):
        raise FileExistsError(f"image build context destination {destination} is not empty")
    return resolved


def _copy_tree_files(source_root: Path, target_root: Path, relative_paths: list[PurePosixPath]) -> None:
    for relative_path in relative_paths:
        target = target_root / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_root / relative_path, target)
        target.chmod(REGULAR_FILE_MODE)


def _copy_build_inputs(inputs_root: Path, package_dir: Path, app_dir: Path) -> None:
    _copy_tree_files(inputs_root, app_dir, [PurePosixPath(name) for name in BUILD_FILES])
    entrypoint_files = _copied_source_files(inputs_root / ENTRYPOINT_DIRNAME, ENTRYPOINT_SUFFIXES)
    _copy_tree_files(inputs_root / ENTRYPOINT_DIRNAME, app_dir / ENTRYPOINT_DIRNAME, entrypoint_files)
    source_files = _copied_source_files(package_dir, SOURCE_SUFFIXES)
    _copy_tree_files(package_dir, app_dir / "src" / package_dir.name, source_files)
    # why: wheel installers and zip extraction drop the executable bit, and the image runs the dispatcher directly
    (app_dir / DISPATCHER).chmod(EXECUTABLE_MODE)


def assemble_image_build_context(
    destination: Path | None = None,
    package_dir: Path = PACKAGE_DIR,
    run: CommandRunner | None = None,
) -> ImageBuildContext:
    inputs_root = build_inputs_root(package_dir)
    directory = _prepared_destination(destination, (package_dir, inputs_root))
    _copy_build_inputs(inputs_root, package_dir, directory / CONTEXT_APP_DIR)
    return ImageBuildContext(
        directory=directory,
        digest=content_digest(directory),
        source_commit=resolve_source_commit(package_dir, inputs_root, run),
    )
