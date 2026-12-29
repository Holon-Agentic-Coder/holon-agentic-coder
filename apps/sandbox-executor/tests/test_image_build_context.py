from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

import pytest
from sandbox_executor.image_build_commit import UNKNOWN_SOURCE_COMMIT, resolve_source_commit
from sandbox_executor.image_build_context import (
    CONTEXT_APP_DIR,
    PACKAGE_DIR,
    ImageContextError,
    assemble_image_build_context,
    content_digest,
)

REAL_APP_DIR = PACKAGE_DIR.parents[1]
HEAD_COMMIT = "a" * 40
STAMPED_COMMIT = "b" * 40
INSTALLER_COMMIT = "c" * 40
DISPATCHER = CONTEXT_APP_DIR / "entrypoint/role_dispatcher.sh"
GUARD_PLUGIN_FILE = "entrypoint/pytest_guard/holon_scoped_guard.py"
FORBIDDEN_DIRNAMES = {"__pycache__", "tests", ".pytest_cache", "image_build_inputs"}
FORBIDDEN_SUFFIXES = {".pyc", ".pyo", ".pem", ".key", ".env", ".netrc", ".txt", ".egg-info"}
PACKAGE_FILES = {
    "__init__.py": "",
    "test_slots.py": "SLOTS = 1\n",
    "claude_credential.py": "CREDENTIAL_SOURCE = 'keychain'\n",
    "flow/__init__.py": "",
    "flow/lazy_exports.json": '{"exports": []}\n',
    "__pycache__/x.cpython-313.pyc": "bytecode",
    "tests/test_x.py": "def test_x(): pass\n",
    ".env": "TOKEN=secret\n",
    "credentials.pem": "-----BEGIN-----\n",
    "credentials.json": '{"token": "secret"}\n',
    "flow/client_secret.json": '{"secret": "x"}\n',
    "image_build_commit.txt": f"{STAMPED_COMMIT}\n",
    "image_build_inputs/leftover.json": "{}\n",
}
EXPECTED_CONTEXT_FILES = {
    f"{CONTEXT_APP_DIR}/Dockerfile",
    f"{CONTEXT_APP_DIR}/docker-bake.hcl",
    f"{DISPATCHER}",
    f"{CONTEXT_APP_DIR}/{GUARD_PLUGIN_FILE}",
    *(
        f"{CONTEXT_APP_DIR}/src/sandbox_executor/{name}"
        for name in (
            "__init__.py",
            "test_slots.py",
            "claude_credential.py",
            "flow/__init__.py",
            "flow/lazy_exports.json",
        )
    ),
}


def git_runner(*, tracked: bool, head: str = HEAD_COMMIT):
    def run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        if "ls-files" in cmd:
            return subprocess.CompletedProcess(cmd, 0 if tracked else 1, "", "")
        return subprocess.CompletedProcess(cmd, 0, f"{head}\n", "")

    return run


UNTRACKED = git_runner(tracked=False)


def assembled_files(directory: Path) -> set[str]:
    return {path.relative_to(directory).as_posix() for path in directory.rglob("*") if path.is_file()}


def assert_holds_no_excluded_files(directory: Path) -> None:
    for path in directory.rglob("*"):
        assert path.name not in FORBIDDEN_DIRNAMES, path
        assert not path.name.startswith("."), path
        assert not FORBIDDEN_SUFFIXES.intersection(path.suffixes), path
        assert not path.name.endswith(".egg-info"), path
        assert not (path.suffix == ".json" and ("credential" in path.stem or "secret" in path.stem)), path


def dockerfile_copy_sources(dockerfile: Path) -> list[str]:
    sources: list[str] = []
    for line in dockerfile.read_text(encoding="utf-8").splitlines():
        tokens = line.split()
        if not tokens or tokens[0] != "COPY" or any(token.startswith("--from") for token in tokens):
            continue
        sources.extend(token for token in tokens[1:-1] if not token.startswith("--"))
    return sources


def assert_build_references_resolve(root: Path) -> None:
    bake_text = (root / CONTEXT_APP_DIR / "docker-bake.hcl").read_text(encoding="utf-8")
    context_dir = root / re.search(r'^\s*context\s*=\s*"([^"]+)"', bake_text, re.MULTILINE).group(1)
    dockerfile = context_dir / re.search(r'^\s*dockerfile\s*=\s*"([^"]+)"', bake_text, re.MULTILINE).group(1)
    assert dockerfile.is_file()
    sources = dockerfile_copy_sources(dockerfile)
    assert sources
    for source in sources:
        assert (context_dir / source).exists(), source


def assert_dispatcher_executable(root: Path) -> None:
    assert (root / DISPATCHER).stat().st_mode & stat.S_IXUSR


def write_fake_package(root: Path, *, reverse: bool = False) -> Path:
    app_dir = root / "apps/sandbox-executor"
    files = {
        "Dockerfile": (REAL_APP_DIR / "Dockerfile").read_text(encoding="utf-8"),
        "docker-bake.hcl": (REAL_APP_DIR / "docker-bake.hcl").read_text(encoding="utf-8"),
        "entrypoint/role_dispatcher.sh": '#!/bin/sh\nexec "$@"\n',
        GUARD_PLUGIN_FILE: (REAL_APP_DIR / GUARD_PLUGIN_FILE).read_text(encoding="utf-8"),
        "src/holon.egg-info/PKG-INFO": "Name: holon\n",
        **{f"src/sandbox_executor/{name}": text for name, text in PACKAGE_FILES.items()},
    }
    for name in sorted(files, reverse=reverse):
        path = app_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(files[name], encoding="utf-8")
    return app_dir / "src/sandbox_executor"


@pytest.fixture
def package_dir(tmp_path: Path) -> Path:
    package = write_fake_package(tmp_path / "checkout")
    (package.parents[1] / "entrypoint/role_dispatcher.sh").chmod(0o644)
    return package


def test_assembled_layout_mirrors_the_repository(package_dir: Path, tmp_path: Path) -> None:
    context = assemble_image_build_context(tmp_path / "context", package_dir, UNTRACKED)
    assert assembled_files(context.directory) == EXPECTED_CONTEXT_FILES
    assert_dispatcher_executable(context.directory)
    assert_build_references_resolve(context.directory)


def test_assembly_skips_bytecode_tests_credentials_and_stamp(package_dir: Path, tmp_path: Path) -> None:
    context = assemble_image_build_context(tmp_path / "context", package_dir, UNTRACKED)
    assert_holds_no_excluded_files(context.directory)
    source_dir = context.directory / CONTEXT_APP_DIR / "src/sandbox_executor"
    assert (source_dir / "test_slots.py").is_file()
    assert (source_dir / "claude_credential.py").is_file()


def test_digest_ignores_location_timestamps_and_creation_order(tmp_path: Path) -> None:
    first_package = write_fake_package(tmp_path / "first")
    second_package = write_fake_package(tmp_path / "second", reverse=True)
    for path in second_package.rglob("*"):
        os.utime(path, (1_000_000, 1_000_000))
    first = assemble_image_build_context(tmp_path / "a", first_package, UNTRACKED)
    second = assemble_image_build_context(tmp_path / "nested/b", second_package, UNTRACKED)
    assert first.digest == second.digest
    for path in first.directory.rglob("*"):
        os.utime(path, (2_000_000, 2_000_000))
    assert content_digest(first.directory) == first.digest


@pytest.mark.parametrize(
    "changed_input",
    [
        "../../Dockerfile",
        "../../docker-bake.hcl",
        "../../entrypoint/role_dispatcher.sh",
        f"../../{GUARD_PLUGIN_FILE}",
        "test_slots.py",
        "flow/lazy_exports.json",
        "new_module.py",
    ],
)
def test_digest_changes_with_any_build_input(package_dir: Path, tmp_path: Path, changed_input: str) -> None:
    before = assemble_image_build_context(tmp_path / "before", package_dir, UNTRACKED)
    with (package_dir / changed_input).open("a", encoding="utf-8") as handle:
        handle.write("\n")
    after = assemble_image_build_context(tmp_path / "after", package_dir, UNTRACKED)
    assert after.digest != before.digest


def test_installed_layout_gives_the_checkout_digest(package_dir: Path, tmp_path: Path) -> None:
    checkout = assemble_image_build_context(tmp_path / "checkout-context", package_dir, UNTRACKED)
    installed_package = tmp_path / "site/sandbox_executor"
    shutil.copytree(package_dir, installed_package)
    packaged_inputs = installed_package / "image_build_inputs"
    for name in ("Dockerfile", "docker-bake.hcl", "entrypoint/role_dispatcher.sh", GUARD_PLUGIN_FILE):
        (packaged_inputs / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(package_dir.parents[1] / name, packaged_inputs / name)
    installed = assemble_image_build_context(tmp_path / "installed-context", installed_package, UNTRACKED)
    assert installed.digest == checkout.digest
    assert_dispatcher_executable(installed.directory)


def test_non_empty_destination_is_refused(package_dir: Path, tmp_path: Path) -> None:
    destination = tmp_path / "context"
    destination.mkdir()
    (destination / "stale.py").write_text("", encoding="utf-8")
    with pytest.raises(FileExistsError):
        assemble_image_build_context(destination, package_dir, UNTRACKED)


def test_destination_inside_the_sources_is_refused(package_dir: Path) -> None:
    with pytest.raises(ValueError, match="inside its own sources"):
        assemble_image_build_context(package_dir / "context", package_dir, UNTRACKED)


def test_missing_destination_creates_a_fresh_temporary_directory(
    package_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "system-temp"))
    (tmp_path / "system-temp").mkdir()
    context = assemble_image_build_context(None, package_dir, UNTRACKED)
    assert context.directory.parent == tmp_path / "system-temp"
    assert assembled_files(context.directory) == EXPECTED_CONTEXT_FILES


def test_stamp_wins_over_installer_metadata_and_checkout(package_dir: Path) -> None:
    direct_url = json.dumps({"vcs_info": {"commit_id": INSTALLER_COMMIT}})
    commit = resolve_source_commit(package_dir, package_dir, git_runner(tracked=True), direct_url)
    assert commit == STAMPED_COMMIT


def test_malformed_stamp_falls_back_to_installer_metadata(package_dir: Path) -> None:
    (package_dir / "image_build_commit.txt").write_text("not-a-sha\n", encoding="utf-8")
    direct_url = json.dumps({"url": "https://example.invalid/holon.git", "vcs_info": {"commit_id": INSTALLER_COMMIT}})
    assert resolve_source_commit(package_dir, package_dir, UNTRACKED, direct_url) == INSTALLER_COMMIT


@pytest.mark.parametrize("direct_url", ["{", "[]", '{"vcs_info": {"commit_id": "short"}}', '{"dir_info": {}}'])
def test_checkout_commit_is_used_only_when_git_tracks_the_dockerfile(package_dir: Path, direct_url: str) -> None:
    (package_dir / "image_build_commit.txt").unlink()
    assert resolve_source_commit(package_dir, package_dir, git_runner(tracked=True), direct_url) == HEAD_COMMIT
    assert resolve_source_commit(package_dir, package_dir, UNTRACKED, direct_url) == UNKNOWN_SOURCE_COMMIT


def test_unknown_commit_still_gives_a_digest(package_dir: Path, tmp_path: Path) -> None:
    (package_dir / "image_build_commit.txt").unlink()
    context = assemble_image_build_context(tmp_path / "context", package_dir, UNTRACKED)
    assert context.source_commit == UNKNOWN_SOURCE_COMMIT
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", context.digest)


def test_checkout_context_holds_every_dockerfile_and_bake_reference(tmp_path: Path) -> None:
    context = assemble_image_build_context(tmp_path / "context", PACKAGE_DIR, UNTRACKED)
    assert_build_references_resolve(context.directory)
    assert_dispatcher_executable(context.directory)
    assert_holds_no_excluded_files(context.directory)
    assert (context.directory / CONTEXT_APP_DIR / "src/sandbox_executor/image_build_context.py").is_file()


def run_git(repository: Path, *arguments: str) -> None:
    subprocess.run(["git", *arguments], cwd=repository, check=True, capture_output=True, timeout=30)


def track_everything(repository: Path) -> None:
    run_git(repository, "init", "-q")
    run_git(repository, "add", "-A")
    run_git(repository, "commit", "-q", "-m", "image build inputs")


@pytest.fixture
def tracked_package_dir(tmp_path: Path) -> Path:
    package = write_fake_package(tmp_path / "tracked")
    for name in PACKAGE_FILES:
        if f"{CONTEXT_APP_DIR}/src/sandbox_executor/{name}" not in EXPECTED_CONTEXT_FILES:
            (package / name).unlink()
    track_everything(tmp_path / "tracked")
    return package


def test_checkout_context_takes_only_tracked_files(tracked_package_dir: Path, tmp_path: Path) -> None:
    for untracked_name in ("local_notes.json", "flow/scratch.py", "../../entrypoint/scratch.sh"):
        (tracked_package_dir / untracked_name).write_text("{}\n", encoding="utf-8")
    (tracked_package_dir / "test_slots.py").write_text("SLOTS = 2\n", encoding="utf-8")
    context = assemble_image_build_context(tmp_path / "context", tracked_package_dir)
    assert assembled_files(context.directory) == EXPECTED_CONTEXT_FILES
    copied_edit = context.directory / CONTEXT_APP_DIR / "src/sandbox_executor/test_slots.py"
    assert copied_edit.read_text(encoding="utf-8") == "SLOTS = 2\n"


def test_tracked_selection_gives_the_digest_of_the_directory_walk(tracked_package_dir: Path, tmp_path: Path) -> None:
    tracked = assemble_image_build_context(tmp_path / "from-git", tracked_package_dir)
    walked = assemble_image_build_context(tmp_path / "from-walk", tracked_package_dir, UNTRACKED)
    assert tracked.digest == walked.digest


def test_tracked_file_deleted_from_the_working_tree_is_left_out(tracked_package_dir: Path, tmp_path: Path) -> None:
    (tracked_package_dir / "test_slots.py").unlink()
    context = assemble_image_build_context(tmp_path / "context", tracked_package_dir)
    deleted = f"{CONTEXT_APP_DIR}/src/sandbox_executor/test_slots.py"
    assert assembled_files(context.directory) == EXPECTED_CONTEXT_FILES - {deleted}


@pytest.mark.parametrize("listing", ["fails", "times out", "is empty"])
def test_unlistable_checkout_is_refused_without_copying(package_dir: Path, tmp_path: Path, listing: str) -> None:
    def run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        if "-z" not in cmd or listing == "is empty":
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if listing == "times out":
            raise subprocess.TimeoutExpired(cmd, 10)
        return subprocess.CompletedProcess(cmd, 128, "", "fatal: index file corrupt")

    with pytest.raises(ImageContextError, match="git"):
        assemble_image_build_context(tmp_path / "context", package_dir, run)
    assert not (tmp_path / "context").exists()


@pytest.mark.parametrize(
    "refused_name",
    [
        "src/sandbox_executor/flow/schema.yaml",
        "src/sandbox_executor/tests/test_x.py",
        "src/sandbox_executor/credentials.json",
        "entrypoint/helper.pl",
    ],
)
def test_tracked_file_the_context_cannot_hold_is_named(
    tracked_package_dir: Path, tmp_path: Path, refused_name: str
) -> None:
    refused = tracked_package_dir.parents[1] / refused_name
    refused.parent.mkdir(exist_ok=True)
    refused.write_text("x\n", encoding="utf-8")
    run_git(refused.parent, "add", refused.name)
    with pytest.raises(ImageContextError, match=re.escape(refused_name)):
        assemble_image_build_context(tmp_path / "context", tracked_package_dir)


def test_untracked_bake_file_is_refused(tracked_package_dir: Path, tmp_path: Path) -> None:
    run_git(tracked_package_dir.parents[1], "rm", "-q", "--cached", "docker-bake.hcl")
    with pytest.raises(ImageContextError, match=re.escape("docker-bake.hcl")):
        assemble_image_build_context(tmp_path / "context", tracked_package_dir)


def test_installed_package_inside_an_unrelated_repository_is_copied_whole(package_dir: Path, tmp_path: Path) -> None:
    repository = tmp_path / "unrelated"
    installed_package = repository / "site/sandbox_executor"
    shutil.copytree(package_dir, installed_package)
    shutil.copytree(package_dir.parents[1] / "entrypoint", installed_package / "image_build_inputs/entrypoint")
    for name in ("Dockerfile", "docker-bake.hcl"):
        shutil.copyfile(package_dir.parents[1] / name, installed_package / "image_build_inputs" / name)
    run_git(tmp_path, "init", "-q", str(repository))
    run_git(repository, "add", "site/sandbox_executor/image_build_inputs/Dockerfile")
    context = assemble_image_build_context(tmp_path / "context", installed_package)
    assert assembled_files(context.directory) == EXPECTED_CONTEXT_FILES
