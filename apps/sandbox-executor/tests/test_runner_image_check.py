from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import image_setup, local_llm, preflight, runner_image_check
from sandbox_executor.image_build_commit import IMAGE_BUILD_COMMIT_STAMP
from sandbox_executor.image_build_context import (
    PACKAGED_INPUTS_DIRNAME,
    ImageBuildContext,
    assemble_image_build_context,
)
from sandbox_executor.preflight_image_commit import IMAGE_SOURCE_COMMIT_LABEL, ImageCommitCheck
from sandbox_executor.preflight_outage import connectivity_reason
from sandbox_executor.preflight_output import matching_statuses
from sandbox_executor.preflight_result import PreflightStatus, redact_output
from sandbox_executor.runner_image_check import (
    IMAGE_CONTEXT_DIGEST_LABEL,
    InstalledImageCheck,
    check_runner_image,
    installed_stale_message,
    is_installed_package,
    stale_image_hint,
)

from tests.cli.test_setup_cli import RUNNER, StandInDocker, install_stand_in_docker
from tests.process_helpers import checked_git
from tests.test_image_build_context import GUARD_PLUGIN_FILE, UNTRACKED, write_fake_package

IMAGE = "holon/agent-claude"
COMMIT_A = "a" * 40
COMMIT_B = "b" * 40
OTHER_DIGEST = "sha256:" + "1" * 64


@pytest.fixture(autouse=True)
def system_temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "system-temp"
    directory.mkdir()
    monkeypatch.setenv("TMPDIR", str(directory))
    monkeypatch.setattr(tempfile, "tempdir", None)
    return directory


def _write_installed_package(root: Path, *, commit: str | None = None) -> tuple[Path, ImageBuildContext]:
    checkout_pkg = write_fake_package(root / "src-template")
    installed_pkg = root / "site" / "sandbox_executor"
    shutil.copytree(checkout_pkg, installed_pkg)
    packaged = installed_pkg / PACKAGED_INPUTS_DIRNAME
    for name in ("Dockerfile", "docker-bake.hcl", "entrypoint/role_dispatcher.sh", GUARD_PLUGIN_FILE):
        (packaged / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(checkout_pkg.parents[1] / name, packaged / name)
    if commit is not None:
        (installed_pkg / IMAGE_BUILD_COMMIT_STAMP).write_text(f"{commit}\n", encoding="utf-8")
    context = assemble_image_build_context(root / "expected-context", installed_pkg, UNTRACKED)
    return installed_pkg, context


def _inspect_runner(labels: dict[str, object] | None, *, returncode: int = 0) -> Any:
    def run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["docker", "image", "inspect"]:
            if returncode != 0:
                return subprocess.CompletedProcess(cmd, returncode, "", "No such image")
            return subprocess.CompletedProcess(cmd, 0, json.dumps(labels), "")
        if cmd[:2] == ["docker", "version"]:
            return subprocess.CompletedProcess(cmd, 0, "27.4.0\n", "")
        raise AssertionError(f"unexpected command: {cmd}")

    return run


def test_installed_mismatched_digest_is_stale_and_names_both_digests_and_setup(
    tmp_path: Path, system_temp: Path
) -> None:
    package_dir, context = _write_installed_package(tmp_path)
    assert is_installed_package(package_dir)
    check = check_runner_image(IMAGE, run=_inspect_runner({IMAGE_CONTEXT_DIGEST_LABEL: OTHER_DIGEST}), package_dir=package_dir)
    assert isinstance(check, InstalledImageCheck)
    assert check.stale
    text = f"{check.describe()}\n{stale_image_hint(check)}\n{installed_stale_message(check)}"
    assert IMAGE in text
    assert OTHER_DIGEST in text
    assert context.digest in text
    assert "holon setup --agent claude" in text
    assert "make build-images" not in text
    assert "build_all_images.sh" not in text
    assert "checkout" not in text.lower()
    assert list(system_temp.iterdir()) == []


@pytest.mark.parametrize(
    ("labels", "expected_image_value"),
    [
        ({}, "none"),
        ({IMAGE_SOURCE_COMMIT_LABEL: COMMIT_A}, "none"),
        ({IMAGE_CONTEXT_DIGEST_LABEL: ""}, "none"),
        ({IMAGE_CONTEXT_DIGEST_LABEL: "   "}, "none"),
        ({IMAGE_CONTEXT_DIGEST_LABEL: "not-the-installed-digest"}, "not-the-installed-digest"),
    ],
    ids=["missing", "make-build-images-same-commit", "empty", "whitespace", "wrong-value"],
)
def test_installed_missing_empty_or_wrong_digest_label_is_stale(
    tmp_path: Path, labels: dict[str, object], expected_image_value: str
) -> None:
    package_dir, context = _write_installed_package(tmp_path, commit=COMMIT_A)
    check = check_runner_image(IMAGE, run=_inspect_runner(labels), package_dir=package_dir)
    assert isinstance(check, InstalledImageCheck)
    assert check.stale
    description = check.describe()
    assert IMAGE in description
    assert f"{IMAGE_CONTEXT_DIGEST_LABEL}={expected_image_value}" in description
    assert context.digest in description
    assert "holon setup --agent claude" in stale_image_hint(check)


def test_installed_missing_or_uninspectable_image_returns_none(tmp_path: Path) -> None:
    package_dir, _ = _write_installed_package(tmp_path)
    assert check_runner_image(IMAGE, run=_inspect_runner(None, returncode=1), package_dir=package_dir) is None


def test_shared_rule_matching_digest_with_different_commit_is_up_to_date_for_check_and_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package_dir, context = _write_installed_package(tmp_path, commit=COMMIT_B)
    labels = {IMAGE_CONTEXT_DIGEST_LABEL: context.digest, IMAGE_SOURCE_COMMIT_LABEL: COMMIT_A}
    run = _inspect_runner(labels)
    check = check_runner_image(IMAGE, run=run, package_dir=package_dir)
    assert isinstance(check, InstalledImageCheck)
    assert not check.stale

    monkeypatch.setattr("sandbox_executor.image_setup_docker.shutil.which", lambda _cmd: "/usr/bin/docker")
    statuses = {status.image: status for status in image_setup.read_image_statuses(run=run, package_dir=package_dir)}
    assert statuses[IMAGE].state is image_setup.ImageState.PRESENT


def test_shared_rule_missing_full_commit_is_stale_for_both_check_and_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package_dir, context = _write_installed_package(tmp_path, commit=COMMIT_A)
    labels = {IMAGE_CONTEXT_DIGEST_LABEL: context.digest, IMAGE_SOURCE_COMMIT_LABEL: "unknown"}
    run = _inspect_runner(labels)
    check = check_runner_image(IMAGE, run=run, package_dir=package_dir)
    assert isinstance(check, InstalledImageCheck)
    assert check.stale
    assert IMAGE_SOURCE_COMMIT_LABEL in check.describe()

    monkeypatch.setattr("sandbox_executor.image_setup_docker.shutil.which", lambda _cmd: "/usr/bin/docker")
    statuses = {status.image: status for status in image_setup.read_image_statuses(run=run, package_dir=package_dir)}
    assert statuses[IMAGE].state is image_setup.ImageState.STALE


def test_checkout_uses_only_commit_check_not_digest_label(tmp_path: Path, hermetic_git_config: str) -> None:
    package_dir = write_fake_package(tmp_path / "checkout")
    shutil.rmtree(package_dir / PACKAGED_INPUTS_DIRNAME)
    assert not is_installed_package(package_dir)
    app_dir = package_dir.parents[1]
    checked_git(app_dir, "init", "-q")
    checked_git(app_dir, "add", "-A")
    checked_git(app_dir, "commit", "-q", "-m", "initial")
    head = checked_git(app_dir, "rev-parse", "HEAD").strip()
    digest = assemble_image_build_context(tmp_path / "ctx", package_dir, UNTRACKED).digest

    def git_and_inspect(labels: dict[str, object]) -> Any:
        def run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["docker", "image", "inspect"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps(labels), "")
            return subprocess.run(cmd, **kwargs)

        return run

    without_digest = check_runner_image(
        IMAGE, run=git_and_inspect({IMAGE_SOURCE_COMMIT_LABEL: head}), package_dir=package_dir
    )
    assert isinstance(without_digest, ImageCommitCheck)
    assert not without_digest.stale

    (app_dir / "Dockerfile").write_text("FROM scratch\nRUN echo changed\n", encoding="utf-8")
    with_matching_digest = check_runner_image(
        IMAGE,
        run=git_and_inspect({IMAGE_SOURCE_COMMIT_LABEL: head, IMAGE_CONTEXT_DIGEST_LABEL: digest}),
        package_dir=package_dir,
    )
    assert isinstance(with_matching_digest, ImageCommitCheck)
    assert with_matching_digest.stale


def test_installed_check_needs_no_git_calls_only_inspect_and_cleans_temp_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, system_temp: Path
) -> None:
    package_dir, context = _write_installed_package(tmp_path, commit=COMMIT_A)
    docker: StandInDocker = install_stand_in_docker(tmp_path)
    docker.labels_of(f"agent-{RUNNER}").write_text(
        json.dumps({IMAGE_CONTEXT_DIGEST_LABEL: context.digest, IMAGE_SOURCE_COMMIT_LABEL: COMMIT_A}),
        encoding="utf-8",
    )
    monkeypatch.setenv("PATH", str(docker.bin_dir))

    fresh = check_runner_image(f"holon/agent-{RUNNER}", package_dir=package_dir)
    assert isinstance(fresh, InstalledImageCheck)
    assert not fresh.stale
    assert [call.arguments[:2] for call in docker.calls()] == [["image", "inspect"]]
    assert list(system_temp.iterdir()) == []

    docker.labels_of(f"agent-{RUNNER}").write_text(
        json.dumps({IMAGE_CONTEXT_DIGEST_LABEL: OTHER_DIGEST}), encoding="utf-8"
    )
    stale = check_runner_image(f"holon/agent-{RUNNER}", package_dir=package_dir)
    assert isinstance(stale, InstalledImageCheck)
    assert stale.stale
    assert [call.arguments[:2] for call in docker.calls()] == [["image", "inspect"], ["image", "inspect"]]
    assert list(system_temp.iterdir()) == []


def test_installed_package_inside_unrelated_git_repo_still_runs_digest_check(
    tmp_path: Path, hermetic_git_config: str
) -> None:
    repo = tmp_path / "unrelated-repo"
    repo.mkdir()
    checked_git(repo, "init", "-q")
    package_dir, context = _write_installed_package(repo)
    check = check_runner_image(
        IMAGE, run=_inspect_runner({IMAGE_CONTEXT_DIGEST_LABEL: OTHER_DIGEST}), package_dir=package_dir
    )
    assert isinstance(check, InstalledImageCheck)
    assert check.stale
    assert context.digest in check.describe()


@pytest.mark.parametrize("missing_file", ["Dockerfile", "docker-bake.hcl"])
def test_incomplete_packaged_inputs_report_stale_with_reason_and_never_fall_back(
    tmp_path: Path, system_temp: Path, missing_file: str
) -> None:
    package_dir, _ = _write_installed_package(tmp_path)
    (package_dir.parents[1] / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    (package_dir / PACKAGED_INPUTS_DIRNAME / missing_file).unlink()

    check = check_runner_image(
        IMAGE, run=_inspect_runner({IMAGE_CONTEXT_DIGEST_LABEL: OTHER_DIGEST}), package_dir=package_dir
    )
    assert isinstance(check, InstalledImageCheck)
    assert check.stale
    assert check.installed_digest is None
    assert missing_file in check.describe()
    assert list(system_temp.iterdir()) == []


def test_unreadable_packaged_inputs_report_stale_with_reason_and_clean_temp_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, system_temp: Path
) -> None:
    package_dir, _ = _write_installed_package(tmp_path)

    def denied(*_args: object, **_kwargs: object) -> ImageBuildContext:
        raise PermissionError("permission denied reading Dockerfile")

    monkeypatch.setattr(runner_image_check, "assemble_image_build_context", denied)
    check = check_runner_image(
        IMAGE, run=_inspect_runner({IMAGE_CONTEXT_DIGEST_LABEL: OTHER_DIGEST}), package_dir=package_dir
    )
    assert isinstance(check, InstalledImageCheck)
    assert check.stale
    assert "permission denied reading Dockerfile" in check.describe()
    assert list(system_temp.iterdir()) == []


def test_preflight_probe_blocks_stale_installed_image_before_container_and_passes_text_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package_dir, context = _write_installed_package(tmp_path)
    stale = InstalledImageCheck(
        image=IMAGE,
        runner="claude",
        image_digest=OTHER_DIGEST,
        installed_digest=context.digest,
        reason="it was built from other build inputs",
    )
    monkeypatch.setattr(preflight.shutil, "which", lambda _cmd: "/usr/bin/docker")
    monkeypatch.setattr(runner_image_check, "check_runner_image", lambda _image: stale)
    monkeypatch.setattr(preflight.subprocess, "run", lambda *_a, **_kw: pytest.fail("container must not start"))

    result = preflight.run_preflight_probe("claude-agent", "claude-sonnet-4-6")
    assert result.status is PreflightStatus.UNKNOWN
    assert IMAGE in result.output_excerpt
    assert OTHER_DIGEST in result.output_excerpt
    assert context.digest in result.output_excerpt
    assert "holon setup --agent claude" in result.hint
    assert "make build-images" not in result.hint
    assert "checkout" not in result.hint.lower()

    combined = f"{result.output_excerpt}\n{result.hint}"
    assert redact_output(combined) == combined
    assert not matching_statuses(combined)
    assert connectivity_reason(result) is None


def test_host_local_model_mode_still_blocks_stale_installed_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, context = _write_installed_package(tmp_path)
    stale = InstalledImageCheck(
        image="holon/agent-pi",
        runner="pi",
        image_digest=None,
        installed_digest=context.digest,
        reason=f"it has no {IMAGE_CONTEXT_DIGEST_LABEL} label",
    )
    monkeypatch.setattr(local_llm, "local_llm_requested", lambda: True)
    monkeypatch.setattr(preflight, "unreachable_local_endpoint_hint", lambda _agent, _model: None)
    monkeypatch.setattr(preflight.shutil, "which", lambda _cmd: "/usr/bin/docker")
    monkeypatch.setattr(runner_image_check, "check_runner_image", lambda _image: stale)

    result = preflight.run_preflight_probe("pi-agent", "qwen3-coder:30b")
    assert result.status is PreflightStatus.UNKNOWN
    assert not result.skipped
    assert "holon/agent-pi" in result.output_excerpt
    assert f"{IMAGE_CONTEXT_DIGEST_LABEL}=none" in result.output_excerpt
    assert context.digest in result.output_excerpt
    assert "holon setup --agent pi" in result.hint
