from __future__ import annotations

import json
import shutil
import stat
import subprocess
import sys
import tarfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

import pytest
from sandbox_executor.agent_defaults import DEFAULT_MODELS
from sandbox_executor.image_build_commit import IMAGE_BUILD_COMMIT_STAMP, UNKNOWN_SOURCE_COMMIT
from sandbox_executor.image_build_context import assemble_image_build_context
from sandbox_executor.runners import RUNNER_SPECS

from tests.cli.test_setup_cli import RUNNER, RUNNER_TARGETS, StandInDocker, install_stand_in_docker
from tests.process_helpers import checked_git
from tests.test_image_build_context import (
    EXPECTED_CONTEXT_FILES,
    GUARD_PLUGIN_FILE,
    REAL_APP_DIR,
    UNTRACKED,
    assembled_files,
    assert_build_references_resolve,
    assert_dispatcher_executable,
    assert_holds_no_excluded_files,
    write_fake_package,
)

BUILD_TIMEOUT_SECONDS = 120
INSTALLER_COMMIT = "d" * 40
PACKAGED_INPUTS = (
    "sandbox_executor/image_build_inputs/Dockerfile",
    "sandbox_executor/image_build_inputs/docker-bake.hcl",
    "sandbox_executor/image_build_inputs/entrypoint/role_dispatcher.sh",
    "sandbox_executor/image_build_inputs/entrypoint/pytest_guard/holon_scoped_guard.py",
)
WHEEL_STAMP = f"sandbox_executor/{IMAGE_BUILD_COMMIT_STAMP}"
SDIST_MEMBERS = (
    "Dockerfile",
    "docker-bake.hcl",
    "entrypoint/role_dispatcher.sh",
    "entrypoint/pytest_guard/holon_scoped_guard.py",
    "hatch_build.py",
)
BUILD_PROGRAM = """
import os, sys
import hatchling.build as backend
project_dir, hook_name, out_dir = sys.argv[1:4]
os.chdir(project_dir)
print(getattr(backend, hook_name)(out_dir))
"""
ASSEMBLE_PROGRAM = """
import json, sys
from pathlib import Path
site_dir, destination = sys.argv[1:3]
sys.path.insert(0, site_dir)
import sandbox_executor.image_build_context as image_build_context
assert Path(image_build_context.__file__).resolve().is_relative_to(Path(site_dir).resolve())
context = image_build_context.assemble_image_build_context(Path(destination))
print(json.dumps({"directory": str(context.directory), "digest": context.digest, "commit": context.source_commit}))
"""
DOCTOR_RUNNER = "claude"
DOCTOR_MODEL = DEFAULT_MODELS[DOCTOR_RUNNER]
SETUP_PROGRAM = """
import sys
from pathlib import Path
site_dir, runner = sys.argv[1:3]
sys.path.insert(0, site_dir)
from sandbox_executor.cli.main import main
assert Path(sys.modules[main.__module__].__file__).resolve().is_relative_to(Path(site_dir).resolve())
main(["setup", "--agent", runner])
"""
DOCTOR_PROGRAM = """
import sys
from pathlib import Path
site_dir, runner, model = sys.argv[1:4]
sys.path.insert(0, site_dir)
from sandbox_executor.cli.main import main
assert Path(sys.modules[main.__module__].__file__).resolve().is_relative_to(Path(site_dir).resolve())
main(["doctor", "--agent", runner, "--model", model])
"""


@dataclass(frozen=True)
class InstalledContext:
    directory: Path
    digest: str
    commit: str


@dataclass(frozen=True)
class GitArtifacts:
    sdist: Path
    wheel_from_sdist: Path


def _source_tree_snapshot(project_dir: Path) -> dict[str, int]:
    return {
        path.relative_to(project_dir).as_posix(): path.stat().st_mtime_ns
        for path in project_dir.rglob("*")
        if ".git" not in path.relative_to(project_dir).parts
    }


def _build(project_dir: Path, hook_name: str, out_dir: Path) -> Path:
    before = _source_tree_snapshot(project_dir)
    completed = subprocess.run(
        [sys.executable, "-I", "-B", "-c", BUILD_PROGRAM, str(project_dir), hook_name, str(out_dir)],
        cwd=project_dir,
        check=True,
        timeout=BUILD_TIMEOUT_SECONDS,
        capture_output=True,
        text=True,
    )
    assert _source_tree_snapshot(project_dir) == before
    return out_dir / completed.stdout.strip().splitlines()[-1]


def _install(wheel: Path, site_dir: Path, direct_url: dict[str, object] | None = None) -> Path:
    with zipfile.ZipFile(wheel) as archive:
        archive.extractall(site_dir)
    if direct_url is not None:
        dist_info = next(site_dir.glob("holon-*.dist-info"))
        (dist_info / "direct_url.json").write_text(json.dumps(direct_url), encoding="utf-8")
    return site_dir


def _assemble_installed(site_dir: Path, work_dir: Path) -> InstalledContext:
    completed = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", ASSEMBLE_PROGRAM, str(site_dir), str(work_dir / "context")],
        cwd=work_dir,
        check=True,
        timeout=BUILD_TIMEOUT_SECONDS,
        capture_output=True,
        text=True,
    )
    reported = json.loads(completed.stdout)
    return InstalledContext(Path(reported["directory"]), reported["digest"], reported["commit"])


def _wheel_members(wheel: Path) -> set[str]:
    with zipfile.ZipFile(wheel) as archive:
        return set(archive.namelist())


def _copy_project(source: Path, destination: Path) -> Path:
    shutil.copytree(source, destination)
    return destination


@pytest.fixture(scope="module")
def source_copy(tmp_path_factory: pytest.TempPathFactory) -> Path:
    ignored = shutil.ignore_patterns(
        "__pycache__", "tests", "docs", ".*", "*.egg-info", "build", "dist", "uv.lock", "build_all_images.sh"
    )
    destination = tmp_path_factory.mktemp("image-build-source") / "sandbox-executor"
    shutil.copytree(REAL_APP_DIR, destination, ignore=ignored)
    return destination


@pytest.fixture(scope="module")
def checkout_digest(source_copy: Path, tmp_path_factory: pytest.TempPathFactory) -> str:
    destination = tmp_path_factory.mktemp("checkout-context") / "context"
    return assemble_image_build_context(destination, source_copy / "src/sandbox_executor", UNTRACKED).digest


@pytest.fixture(scope="module")
def git_project(source_copy: Path, tmp_path_factory: pytest.TempPathFactory, hermetic_git_config: str) -> Path:
    project_dir = _copy_project(source_copy, tmp_path_factory.mktemp("git-project") / "sandbox-executor")
    for git_args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "image build inputs"]):
        subprocess.run(["git", *git_args], cwd=project_dir, check=True, capture_output=True, timeout=30)
    return project_dir


@pytest.fixture(scope="module")
def head_commit(git_project: Path) -> str:
    completed = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=git_project, check=True, capture_output=True, text=True, timeout=30
    )
    return completed.stdout.strip()


@pytest.fixture(scope="module")
def git_artifacts(git_project: Path, tmp_path_factory: pytest.TempPathFactory) -> GitArtifacts:
    sdist = _build(git_project, "build_sdist", tmp_path_factory.mktemp("git-sdist"))
    unpacked = tmp_path_factory.mktemp("unpacked-sdist")
    with tarfile.open(sdist) as archive:
        archive.extractall(unpacked, filter="data")
    wheel = _build(next(unpacked.iterdir()), "build_wheel", tmp_path_factory.mktemp("wheel-from-sdist"))
    return GitArtifacts(sdist=sdist, wheel_from_sdist=wheel)


@pytest.fixture(scope="module")
def git_installed(git_artifacts: GitArtifacts, tmp_path_factory: pytest.TempPathFactory) -> InstalledContext:
    work_dir = tmp_path_factory.mktemp("git-install")
    return _assemble_installed(_install(git_artifacts.wheel_from_sdist, work_dir / "site"), work_dir)


@pytest.fixture(scope="module")
def plain_wheel(source_copy: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    wheel = _build(source_copy, "build_wheel", tmp_path_factory.mktemp("plain-wheel"))
    assert WHEEL_STAMP not in _wheel_members(wheel)
    return wheel


def test_installed_layout_gives_the_checkout_digest(tmp_path: Path) -> None:
    package_dir = write_fake_package(tmp_path / "checkout")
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


def test_installed_package_inside_an_unrelated_repository_is_copied_whole(tmp_path: Path) -> None:
    package_dir = write_fake_package(tmp_path / "checkout")
    repository = tmp_path / "unrelated"
    installed_package = repository / "site/sandbox_executor"
    shutil.copytree(package_dir, installed_package)
    shutil.copytree(package_dir.parents[1] / "entrypoint", installed_package / "image_build_inputs/entrypoint")
    for name in ("Dockerfile", "docker-bake.hcl"):
        shutil.copyfile(package_dir.parents[1] / name, installed_package / "image_build_inputs" / name)
    checked_git(tmp_path, "init", "-q", str(repository))
    checked_git(repository, "add", "site/sandbox_executor/image_build_inputs/Dockerfile")
    context = assemble_image_build_context(tmp_path / "context", installed_package)
    assert assembled_files(context.directory) == EXPECTED_CONTEXT_FILES


def test_sdist_carries_the_stamp_and_the_build_inputs(git_artifacts: GitArtifacts, head_commit: str) -> None:
    with tarfile.open(git_artifacts.sdist) as archive:
        root = archive.getnames()[0].split("/")[0]
        names = set(archive.getnames())
        stamp = archive.extractfile(f"{root}/src/sandbox_executor/{IMAGE_BUILD_COMMIT_STAMP}")
        assert stamp is not None
        assert stamp.read().decode("utf-8").strip() == head_commit
    assert {f"{root}/{member}" for member in SDIST_MEMBERS} <= names


def test_wheel_from_the_sdist_carries_the_inputs_and_one_stamp(git_artifacts: GitArtifacts) -> None:
    with zipfile.ZipFile(git_artifacts.wheel_from_sdist) as archive:
        names = archive.namelist()
    assert set(PACKAGED_INPUTS) <= set(names)
    assert names.count(WHEEL_STAMP) == 1


def test_installed_wheel_assembles_a_complete_context_with_its_commit(
    git_installed: InstalledContext, head_commit: str, checkout_digest: str
) -> None:
    assert git_installed.commit == head_commit
    assert_dispatcher_executable(git_installed.directory)
    assert_build_references_resolve(git_installed.directory)
    assert_holds_no_excluded_files(git_installed.directory)
    assert git_installed.digest == checkout_digest


def test_wheel_without_a_known_commit_reports_unknown_with_the_same_digest(
    plain_wheel: Path, tmp_path: Path, checkout_digest: str
) -> None:
    site_dir = _install(plain_wheel, tmp_path / "site")
    assert not (site_dir / PACKAGED_INPUTS[2]).stat().st_mode & stat.S_IXUSR
    installed = _assemble_installed(site_dir, tmp_path)
    assert installed.commit == UNKNOWN_SOURCE_COMMIT
    assert installed.digest == checkout_digest
    assert_dispatcher_executable(installed.directory)


def test_installer_vcs_metadata_supplies_the_commit(plain_wheel: Path, tmp_path: Path) -> None:
    direct_url = {"url": "https://example.invalid/holon.git", "vcs_info": {"vcs": "git", "commit_id": INSTALLER_COMMIT}}
    installed = _assemble_installed(_install(plain_wheel, tmp_path / "site", direct_url), tmp_path)
    assert installed.commit == INSTALLER_COMMIT


def test_changed_dockerfile_changes_the_installed_digest(
    source_copy: Path, tmp_path: Path, checkout_digest: str
) -> None:
    project_dir = _copy_project(source_copy, tmp_path / "changed-project")
    dockerfile = project_dir / "Dockerfile"
    dockerfile.write_bytes(dockerfile.read_bytes() + b"\n")
    wheel = _build(project_dir, "build_wheel", tmp_path / "wheel")
    installed = _assemble_installed(_install(wheel, tmp_path / "site"), tmp_path)
    assert installed.digest != checkout_digest


def test_editable_wheel_holds_no_stamp_and_no_input_copies(git_project: Path, tmp_path: Path) -> None:
    members = _wheel_members(_build(git_project, "build_editable", tmp_path))
    assert WHEEL_STAMP not in members
    assert not set(PACKAGED_INPUTS) & members
    assert any(member.endswith(".pth") for member in members)


def _run_installed_setup(
    site_dir: Path, work_dir: Path, docker: StandInDocker, runner: str = RUNNER
) -> subprocess.CompletedProcess[str]:
    home, system_temp = work_dir / "home", work_dir / "system-temp"
    for directory in (home, system_temp):
        directory.mkdir(exist_ok=True)
    cred_key = "HOLON_AGENT_KEY" if RUNNER_SPECS[runner].accepts_generic_agent_key else "HOLON_AGENT_OAUTH_TOKEN"
    return subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", SETUP_PROGRAM, str(site_dir), runner],
        cwd=work_dir,
        env={
            "PATH": str(docker.bin_dir),
            "HOME": str(home),
            "TMPDIR": str(system_temp),
            "GITHUB_TOKEN": "ghp_test_token",
            "HOLON_MODEL": DEFAULT_MODELS[runner],
            cred_key: "test-dummy-credential",
        },
        check=False,
        timeout=BUILD_TIMEOUT_SECONDS,
        capture_output=True,
        text=True,
    )


def _run_installed_doctor(
    site_dir: Path,
    work_dir: Path,
    docker: StandInDocker,
    runner: str = DOCTOR_RUNNER,
    model: str = DOCTOR_MODEL,
) -> subprocess.CompletedProcess[str]:
    home, system_temp = work_dir / "home", work_dir / "system-temp"
    for directory in (home, system_temp):
        directory.mkdir(exist_ok=True)
    return subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", DOCTOR_PROGRAM, str(site_dir), runner, model],
        cwd=work_dir,
        env={
            "PATH": str(docker.bin_dir),
            "HOME": str(home),
            "TMPDIR": str(system_temp),
            "GITHUB_TOKEN": "ghp_test_token",
            "HOLON_AGENT_KEY": "test-dummy-key",
            "ANTHROPIC_API_KEY": "test-dummy-key",
        },
        check=False,
        timeout=BUILD_TIMEOUT_SECONDS,
        capture_output=True,
        text=True,
    )


def test_installed_setup_builds_the_images_of_the_runner_without_a_clone(
    git_artifacts: GitArtifacts, git_installed: InstalledContext, head_commit: str, tmp_path: Path
) -> None:
    site_dir = _install(git_artifacts.wheel_from_sdist, tmp_path / "site")
    docker = install_stand_in_docker(tmp_path)

    first = _run_installed_setup(site_dir, tmp_path, docker)
    assert first.returncode == 0, first.stdout + first.stderr
    calls = docker.bake_calls()
    assert docker.baked_targets() == RUNNER_TARGETS
    assert {call.commit for call in calls} == {head_commit}
    digest_label = f"*.labels.org.holon.build-context-digest={git_installed.digest}"
    assert all(digest_label in call.arguments for call in calls)
    assert all(call.bake_file_found and not Path(call.directory).exists() for call in calls)

    docker.call_log.unlink()
    second = _run_installed_setup(site_dir, tmp_path, docker)
    assert second.returncode == 0, second.stdout + second.stderr
    assert docker.bake_calls() == []
    assert "up to date" in second.stdout


def _assert_stale_doctor_then_setup_passes(
    site_dir: Path,
    work_dir: Path,
    docker: StandInDocker,
    expected_image_digest: str,
    expected_installed_digest: str,
) -> None:
    system_temp = work_dir / "system-temp"
    if docker.call_log.exists():
        docker.call_log.unlink()
    stale = _run_installed_doctor(site_dir, work_dir, docker)
    combined = stale.stdout + stale.stderr
    assert stale.returncode != 0, combined
    assert docker.run_calls() == []
    assert docker.bake_calls() == []
    inspected_images = {call.arguments[-1] for call in docker.calls() if call.arguments[:2] == ["image", "inspect"]}
    assert {"holon/base", "holon/orchestrator", f"holon/agent-{DOCTOR_RUNNER}"} <= inspected_images
    assert f"holon/agent-{DOCTOR_RUNNER}" in combined
    assert expected_image_digest in combined
    assert expected_installed_digest in combined
    assert f"holon setup --agent {DOCTOR_RUNNER}" in combined
    assert list(system_temp.iterdir()) == []

    built = _run_installed_setup(site_dir, work_dir, docker, runner=DOCTOR_RUNNER)
    assert built.returncode == 0, built.stdout + built.stderr
    docker.call_log.unlink()
    fresh = _run_installed_doctor(site_dir, work_dir, docker)
    assert fresh.returncode == 0, fresh.stdout + fresh.stderr
    assert len(docker.run_calls()) == 1
    assert list(system_temp.iterdir()) == []


def test_installed_doctor_and_setup_across_upgrade_and_downgrade(
    git_artifacts: GitArtifacts, git_installed: InstalledContext, source_copy: Path, tmp_path: Path
) -> None:
    changed_project = _copy_project(source_copy, tmp_path / "wheel-b-project")
    dockerfile = changed_project / "Dockerfile"
    dockerfile.write_bytes(dockerfile.read_bytes() + b"\n# upgrade\n")
    wheel_b = _build(changed_project, "build_wheel", tmp_path / "wheel-b-out")
    probe_b_work = tmp_path / "probe-b-work"
    probe_b_work.mkdir()
    digest_b = _assemble_installed(_install(wheel_b, tmp_path / "probe-b-site"), probe_b_work).digest
    digest_a = git_installed.digest
    assert digest_b != digest_a

    site_dir = tmp_path / "site"
    docker = install_stand_in_docker(tmp_path)
    docker.labels_of(f"agent-{DOCTOR_RUNNER}").write_text("{}", encoding="utf-8")

    _install(git_artifacts.wheel_from_sdist, site_dir)
    _assert_stale_doctor_then_setup_passes(site_dir, tmp_path, docker, "none", digest_a)

    shutil.rmtree(site_dir)
    _install(wheel_b, site_dir)
    _assert_stale_doctor_then_setup_passes(site_dir, tmp_path, docker, digest_a, digest_b)

    shutil.rmtree(site_dir)
    _install(git_artifacts.wheel_from_sdist, site_dir)
    _assert_stale_doctor_then_setup_passes(site_dir, tmp_path, docker, digest_b, digest_a)
