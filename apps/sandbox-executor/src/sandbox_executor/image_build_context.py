from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from sandbox_executor.image_build_commit import resolve_source_commit
from sandbox_executor.preflight_image_commit import (
    GIT_TIMEOUT_SECONDS,
    CommandRunner,
    _run_quietly,
)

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
GIT_TRACKED_EXIT_CODE = 0
GIT_UNTRACKED_EXIT_CODE = 1


class ImageContextError(RuntimeError):
    pass


@dataclass(frozen=True)
class ImageBuildContext:
    directory: Path
    digest: str
    source_commit: str


@dataclass(frozen=True)
class SelectedInputs:
    entrypoint_files: list[PurePosixPath]
    source_files: list[PurePosixPath]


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


def _is_copied_dirname(dirname: str) -> bool:
    return dirname not in SKIPPED_DIRNAMES and not dirname.startswith(".") and not dirname.endswith(".egg-info")


def _copied_source_files(root: Path, suffixes: frozenset[str]) -> list[PurePosixPath]:
    copied: list[PurePosixPath] = []
    for current, dirnames, filenames in os.walk(root):
        dirnames[:] = [dirname for dirname in dirnames if _is_copied_dirname(dirname)]
        for name in filenames:
            path = Path(current, name)
            if _is_selected_source(path, suffixes):
                copied.append(PurePosixPath(path.relative_to(root).as_posix()))
    return sorted(copied, key=str)


def _unanswered_by_git(completed: subprocess.CompletedProcess[str] | None, inputs_root: Path) -> ImageContextError:
    reason = "git did not answer" if completed is None else (completed.stderr or "").strip()
    return ImageContextError(f"git cannot list the tracked image build inputs in {inputs_root}: {reason}")


def _is_inside_repository(directory: Path) -> bool:
    resolved = directory.resolve()
    return any((candidate / ".git").exists() for candidate in (resolved, *resolved.parents))


def _tracks_build_inputs(run: CommandRunner, inputs_root: Path) -> bool:
    cmd = ["git", "-C", str(inputs_root), "ls-files", "--error-unmatch", "--", BUILD_FILES[0]]
    completed = _run_quietly(run, cmd, GIT_TIMEOUT_SECONDS)
    if completed is not None and completed.returncode in (GIT_TRACKED_EXIT_CODE, GIT_UNTRACKED_EXIT_CODE):
        return completed.returncode == GIT_TRACKED_EXIT_CODE
    # why: git exits with the same code for a broken repository and for no repository at all
    if _is_inside_repository(inputs_root):
        raise _unanswered_by_git(completed, inputs_root)
    return False


def _tracked_paths(run: CommandRunner, inputs_root: Path, source_dir: PurePosixPath) -> list[PurePosixPath]:
    cmd = ["git", "-C", str(inputs_root), "ls-files", "-z", "--", *BUILD_FILES, str(source_dir), ENTRYPOINT_DIRNAME]
    completed = _run_quietly(run, cmd, GIT_TIMEOUT_SECONDS)
    if completed is None or completed.returncode != 0:
        raise _unanswered_by_git(completed, inputs_root)
    # why: a merge conflict lists one path once per side
    return [PurePosixPath(name) for name in dict.fromkeys(completed.stdout.split("\0")) if name]


def _require_tracked_inputs(tracked: list[PurePosixPath], inputs_root: Path, source_dir: PurePosixPath) -> None:
    required = [*map(PurePosixPath, BUILD_FILES), source_dir, PurePosixPath(ENTRYPOINT_DIRNAME)]
    untracked = [str(needed) for needed in required if not any(path.is_relative_to(needed) for path in tracked)]
    if untracked:
        raise ImageContextError(f"git tracks no image build input at {', '.join(untracked)} in {inputs_root}")


def _is_copied_path(root: Path, relative_path: PurePosixPath, suffixes: frozenset[str]) -> bool:
    parents = relative_path.parents[:-1]
    return (
        all(_is_copied_dirname(parent.name) for parent in parents)
        and not any((root / parent).is_symlink() for parent in parents)
        and _is_selected_source(root / relative_path, suffixes)
    )


def _tracked_inputs(run: CommandRunner, inputs_root: Path, package_dir: Path) -> SelectedInputs:
    entrypoint_dir = PurePosixPath(ENTRYPOINT_DIRNAME)
    source_dir = PurePosixPath(package_dir.relative_to(inputs_root).as_posix())
    suffixes = {entrypoint_dir: ENTRYPOINT_SUFFIXES, source_dir: SOURCE_SUFFIXES}
    tracked = _tracked_paths(run, inputs_root, source_dir)
    _require_tracked_inputs(tracked, inputs_root, source_dir)
    # why: a tracked file deleted from the working tree has no current content, but a broken symlink must be refused
    present = [path for path in tracked if os.path.lexists(inputs_root / path)]
    files = {
        directory: [path.relative_to(directory) for path in present if path.is_relative_to(directory)]
        for directory in suffixes
    }
    refused = [
        str(directory / path)
        for directory, paths in files.items()
        for path in paths
        if not _is_copied_path(inputs_root / directory, path, suffixes[directory])
    ]
    if refused:
        raise ImageContextError(f"git tracks files that no image build context may hold: {', '.join(refused)}")
    return SelectedInputs(entrypoint_files=files[entrypoint_dir], source_files=files[source_dir])


def _selected_inputs(run: CommandRunner, inputs_root: Path, package_dir: Path) -> SelectedInputs:
    is_checkout = inputs_root != package_dir / PACKAGED_INPUTS_DIRNAME
    if is_checkout and _tracks_build_inputs(run, inputs_root):
        return _tracked_inputs(run, inputs_root, package_dir)
    return SelectedInputs(
        entrypoint_files=_copied_source_files(inputs_root / ENTRYPOINT_DIRNAME, ENTRYPOINT_SUFFIXES),
        source_files=_copied_source_files(package_dir, SOURCE_SUFFIXES),
    )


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


def _copy_build_inputs(selected: SelectedInputs, inputs_root: Path, package_dir: Path, app_dir: Path) -> None:
    _copy_tree_files(inputs_root, app_dir, [PurePosixPath(name) for name in BUILD_FILES])
    _copy_tree_files(inputs_root / ENTRYPOINT_DIRNAME, app_dir / ENTRYPOINT_DIRNAME, selected.entrypoint_files)
    _copy_tree_files(package_dir, app_dir / "src" / package_dir.name, selected.source_files)
    # why: wheel installers and zip extraction drop the executable bit, and the image runs the dispatcher directly
    (app_dir / DISPATCHER).chmod(EXECUTABLE_MODE)


def assemble_image_build_context(
    destination: Path | None = None,
    package_dir: Path = PACKAGE_DIR,
    run: CommandRunner | None = None,
) -> ImageBuildContext:
    inputs_root = build_inputs_root(package_dir)
    selected = _selected_inputs(run if run is not None else subprocess.run, inputs_root, package_dir)
    directory = _prepared_destination(destination, (package_dir, inputs_root))
    _copy_build_inputs(selected, inputs_root, package_dir, directory / CONTEXT_APP_DIR)
    return ImageBuildContext(
        directory=directory,
        digest=content_digest(directory),
        source_commit=resolve_source_commit(package_dir, inputs_root, run),
    )
