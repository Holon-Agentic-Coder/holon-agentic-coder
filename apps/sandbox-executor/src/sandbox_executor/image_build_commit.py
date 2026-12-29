from __future__ import annotations

import json
import subprocess
from importlib import metadata
from pathlib import Path

from sandbox_executor.preflight_image_commit import (
    CommandRunner,
    _full_sha_or_none,
    host_source_commit,
    tracks_engine_dockerfile,
)

IMAGE_BUILD_COMMIT_STAMP = "image_build_commit.txt"
UNKNOWN_SOURCE_COMMIT = "unknown"
DISTRIBUTION_NAME = "holon"
DIRECT_URL_FILE = "direct_url.json"


def read_stamped_commit(package_dir: Path) -> str | None:
    try:
        stamp_text = (package_dir / IMAGE_BUILD_COMMIT_STAMP).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return _full_sha_or_none(stamp_text)


def read_installer_vcs_commit(direct_url_text: str | None) -> str | None:
    if direct_url_text is None:
        return None
    try:
        direct_url = json.loads(direct_url_text)
    except json.JSONDecodeError:
        return None
    vcs_info = direct_url.get("vcs_info") if isinstance(direct_url, dict) else None
    return _full_sha_or_none(vcs_info.get("commit_id")) if isinstance(vcs_info, dict) else None


def _installed_direct_url_text(package_dir: Path) -> str | None:
    try:
        distribution = metadata.distribution(DISTRIBUTION_NAME)
    except metadata.PackageNotFoundError:
        return None
    installed_package_dir = Path(str(distribution.locate_file(package_dir.name))).resolve()
    # why: an unrelated installed holon elsewhere on the path must not lend its commit to this package
    if installed_package_dir != package_dir.resolve():
        return None
    return distribution.read_text(DIRECT_URL_FILE)


def resolve_source_commit(
    package_dir: Path,
    checkout_dir: Path,
    run: CommandRunner | None = None,
    direct_url_text: str | None = None,
) -> str:
    stamped_commit = read_stamped_commit(package_dir)
    if stamped_commit is not None:
        return stamped_commit
    installer_text = direct_url_text if direct_url_text is not None else _installed_direct_url_text(package_dir)
    installer_commit = read_installer_vcs_commit(installer_text)
    if installer_commit is not None:
        return installer_commit
    runner = run if run is not None else subprocess.run
    if not tracks_engine_dockerfile(runner, checkout_dir):
        return UNKNOWN_SOURCE_COMMIT
    return host_source_commit(runner, checkout_dir) or UNKNOWN_SOURCE_COMMIT
