from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.image_build_context import assemble_image_build_context
from sandbox_executor.image_setup import (
    EVERY_IMAGE,
    ImageSelection,
    ImageState,
    ImageStatus,
    build_selected_images,
    read_image_statuses,
)
from sandbox_executor.runners import RUNNER_SPECS

from tests.test_image_build_context import HEAD_COMMIT, REAL_APP_DIR, STAMPED_COMMIT, UNTRACKED, write_fake_package

DIGEST_LABEL = "org.holon.build-context-digest"
COMMIT_LABEL = "org.holon.source-commit"
RUNNER = next(iter(RUNNER_SPECS))
RUNNER_IMAGE = RUNNER_SPECS[RUNNER].image
ONE_RUNNER = ImageSelection(RUNNER)
OTHER_DIGEST = f"sha256:{'0' * 64}"

Labels = dict[str, object]


@dataclass
class DockerInMemory:
    images: dict[str, Labels] = field(default_factory=dict)
    failing: set[str] = field(default_factory=set)
    labels_after_build: Labels = field(default_factory=dict)
    vanishing: set[str] = field(default_factory=set)
    uninspectable: set[str] = field(default_factory=set)
    interrupted: bool = False
    stopped: bool = False
    baked: list[str] = field(default_factory=list)

    def __call__(self, cmd: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "git":
            return UNTRACKED(cmd)
        if cmd[1:3] == ["buildx", "bake"]:
            return self._bake(cmd, options)
        if cmd[1:3] == ["image", "inspect"]:
            return self._inspect(cmd)
        return subprocess.CompletedProcess(cmd, int(self.stopped), "" if self.stopped else "1.0\n", "")

    def _bake(self, cmd: list[str], options: dict[str, object]) -> subprocess.CompletedProcess[str]:
        image = f"holon/{cmd[-1]}"
        self.baked.append(image)
        if self.interrupted:
            raise KeyboardInterrupt
        if image in self.failing:
            return subprocess.CompletedProcess(cmd, 1)
        environment = options["env"]
        assert isinstance(environment, dict)
        digest = cmd[cmd.index("--set") + 1].partition("=")[2]
        labels = {DIGEST_LABEL: digest, COMMIT_LABEL: environment["SOURCE_COMMIT"]}
        if image not in self.vanishing:
            self.images[image] = {**labels, **self.labels_after_build}
        return subprocess.CompletedProcess(cmd, 0)

    def _inspect(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        image = cmd[-1]
        if image in self.uninspectable and image in self.baked:
            raise subprocess.TimeoutExpired(cmd, 10)
        if image not in self.images:
            return subprocess.CompletedProcess(cmd, 1, "", f"Error: No such image: {image}")
        return subprocess.CompletedProcess(cmd, 0, json.dumps(self.images[image]), "")


@pytest.fixture(autouse=True)
def docker_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")


@pytest.fixture(autouse=True)
def system_temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "system-temp"
    directory.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(directory))
    return directory


@pytest.fixture
def package_dir(tmp_path: Path) -> Path:
    return write_fake_package(tmp_path / "package")


@pytest.fixture
def current_labels(package_dir: Path, tmp_path: Path) -> Labels:
    context = assemble_image_build_context(tmp_path / "expected", package_dir, UNTRACKED)
    return {DIGEST_LABEL: context.digest, COMMIT_LABEL: context.source_commit}


def up_to_date_docker(labels: Labels) -> DockerInMemory:
    return DockerInMemory(images={image: dict(labels) for image in EVERY_IMAGE.images})


def refusal_message(selection: ImageSelection, docker: DockerInMemory, package_dir: Path) -> str:
    with pytest.raises(CliRefusal) as refusal:
        build_selected_images(selection, docker, package_dir)
    assert refusal.value.exit_code != 0
    return refusal.value.message


def default_group_images() -> set[str]:
    bake_text = (REAL_APP_DIR / "docker-bake.hcl").read_text(encoding="utf-8")
    group = re.search(r'group "default" \{\s*targets = \[(.*?)\]', bake_text, re.DOTALL)
    assert group is not None
    return {f"holon/{target}" for target in re.findall(r'"([^"]+)"', group.group(1))}


@pytest.mark.parametrize("runner", RUNNER_SPECS)
def test_one_runner_needs_base_orchestrator_and_its_own_image(runner: str) -> None:
    selection = ImageSelection(f"{runner}-agent")
    assert selection.images == ("holon/base", "holon/orchestrator", RUNNER_SPECS[runner].image)
    assert selection.repeat_command == f"holon setup --agent {runner}-agent"


def test_every_image_is_the_default_group_of_the_bake_file() -> None:
    assert EVERY_IMAGE.images[:2] == ("holon/base", "holon/orchestrator")
    assert len(EVERY_IMAGE.images) == len(set(EVERY_IMAGE.images))
    assert set(EVERY_IMAGE.images) == default_group_images()


@pytest.mark.parametrize("selection", [ONE_RUNNER, EVERY_IMAGE])
def test_missing_images_are_built_in_order_and_then_up_to_date(
    selection: ImageSelection, package_dir: Path, current_labels: Labels, capsys: pytest.CaptureFixture[str]
) -> None:
    docker = DockerInMemory()
    build_selected_images(selection, docker, package_dir)
    assert docker.baked == list(selection.images)
    assert docker.images == dict.fromkeys(selection.images, current_labels)
    docker.baked.clear()
    capsys.readouterr()
    build_selected_images(selection, docker, package_dir)
    assert docker.baked == []
    assert "up to date" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("changed_labels", "expected_reason"),
    [
        ({DIGEST_LABEL: None}, "built from other build inputs"),
        ({DIGEST_LABEL: OTHER_DIGEST}, "built from other build inputs"),
        ({COMMIT_LABEL: "unknown"}, "holds no full commit"),
        ({COMMIT_LABEL: None}, "holds no full commit"),
    ],
)
def test_only_the_stale_image_is_built(
    package_dir: Path,
    current_labels: Labels,
    changed_labels: Labels,
    expected_reason: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    docker = up_to_date_docker(current_labels)
    docker.images["holon/orchestrator"].update(changed_labels)
    build_selected_images(ONE_RUNNER, docker, package_dir)
    assert docker.baked == ["holon/orchestrator"]
    assert expected_reason in capsys.readouterr().out


def test_image_from_the_checkout_build_script_is_stale(package_dir: Path, current_labels: Labels) -> None:
    docker = up_to_date_docker(current_labels)
    docker.images[RUNNER_IMAGE] = {COMMIT_LABEL: STAMPED_COMMIT}
    statuses = {status.image: status for status in read_image_statuses(docker, package_dir)}
    assert statuses[RUNNER_IMAGE] == ImageStatus(RUNNER_IMAGE, ImageState.STALE, f"it has no {DIGEST_LABEL} label")
    build_selected_images(ONE_RUNNER, docker, package_dir)
    assert docker.baked == [RUNNER_IMAGE]


def test_older_commit_with_the_same_digest_is_up_to_date(package_dir: Path, current_labels: Labels) -> None:
    docker = up_to_date_docker({**current_labels, COMMIT_LABEL: HEAD_COMMIT})
    build_selected_images(EVERY_IMAGE, docker, package_dir)
    assert docker.baked == []


def test_missing_commit_label_is_accepted_when_the_package_has_no_commit(package_dir: Path) -> None:
    (package_dir / "image_build_commit.txt").unlink()
    docker = DockerInMemory()
    build_selected_images(ONE_RUNNER, docker, package_dir)
    docker.baked.clear()
    build_selected_images(ONE_RUNNER, docker, package_dir)
    assert docker.baked == []


def test_failed_runner_image_keeps_no_other_image_from_being_built(package_dir: Path) -> None:
    docker = DockerInMemory(failing={RUNNER_IMAGE})
    message = refusal_message(EVERY_IMAGE, docker, package_dir)
    assert set(docker.images) == set(EVERY_IMAGE.images) - {RUNNER_IMAGE}
    assert RUNNER_IMAGE in message
    assert "holon setup --all" in message


def test_failed_base_image_stops_every_further_build(package_dir: Path) -> None:
    docker = DockerInMemory(failing={"holon/base"})
    message = refusal_message(ONE_RUNNER, docker, package_dir)
    assert docker.baked == ["holon/base"]
    assert f"Not started, because the base image failed: holon/orchestrator, {RUNNER_IMAGE}" in message
    assert f"holon setup --agent {RUNNER}" in message


@pytest.mark.parametrize(
    ("docker", "expected_problem"),
    [
        (DockerInMemory(vanishing={RUNNER_IMAGE}), "the image is missing"),
        (DockerInMemory(uninspectable={RUNNER_IMAGE}), "could not be inspected"),
        (DockerInMemory(labels_after_build={DIGEST_LABEL: OTHER_DIGEST}), DIGEST_LABEL),
        (DockerInMemory(labels_after_build={COMMIT_LABEL: HEAD_COMMIT}), COMMIT_LABEL),
    ],
    ids=["missing", "not inspectable", "other digest", "other commit"],
)
def test_successful_bake_without_the_expected_image_is_a_failure(
    docker: DockerInMemory, expected_problem: str, package_dir: Path
) -> None:
    assert expected_problem in refusal_message(ONE_RUNNER, docker, package_dir)


def leave_package_whole(package_dir: Path) -> None:
    assert package_dir.is_dir()


def remove_bake_file(package_dir: Path) -> None:
    (package_dir.parents[1] / "docker-bake.hcl").unlink()


@pytest.mark.parametrize(
    ("docker", "prepare_package", "expected_end"),
    [
        (DockerInMemory(), leave_package_whole, None),
        (DockerInMemory(failing={"holon/base"}), leave_package_whole, CliRefusal),
        (DockerInMemory(), remove_bake_file, CliRefusal),
        (DockerInMemory(interrupted=True), leave_package_whole, KeyboardInterrupt),
    ],
    ids=["success", "failed build", "failed assembly", "interrupt"],
)
def test_temporary_context_is_removed(
    docker: DockerInMemory,
    prepare_package: Callable[[Path], None],
    expected_end: type[BaseException] | None,
    package_dir: Path,
    system_temp: Path,
) -> None:
    prepare_package(package_dir)
    if expected_end is None:
        build_selected_images(ONE_RUNNER, docker, package_dir)
    else:
        with pytest.raises(expected_end):
            build_selected_images(ONE_RUNNER, docker, package_dir)
    assert list(system_temp.iterdir()) == []


@pytest.mark.parametrize("use_docker", [read_image_statuses, lambda *given: build_selected_images(ONE_RUNNER, *given)])
def test_docker_problem_ends_before_assembly(
    use_docker: Callable[..., object], package_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse_assembly(*_: object) -> None:
        raise AssertionError("the context was assembled although Docker is not usable")

    monkeypatch.setattr("sandbox_executor.image_setup.assemble_image_build_context", refuse_assembly)
    docker = DockerInMemory(stopped=True)
    with pytest.raises(CliRefusal):
        use_docker(docker, package_dir)
    assert docker.baked == []


def test_statuses_cover_the_default_group_without_building(package_dir: Path, current_labels: Labels) -> None:
    docker = up_to_date_docker(current_labels)
    del docker.images["holon/base"]
    statuses = read_image_statuses(docker, package_dir)
    assert [status.image for status in statuses] == list(EVERY_IMAGE.images)
    assert statuses[0] == ImageStatus("holon/base", ImageState.MISSING)
    assert {status.state for status in statuses[1:]} == {ImageState.PRESENT}
    assert docker.baked == []
