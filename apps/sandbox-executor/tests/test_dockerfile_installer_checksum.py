import hashlib
import os
import pathlib
import re
import shlex
import subprocess

import pytest

DOCKERFILE_PATH = pathlib.Path(__file__).parent.parent / "Dockerfile"

APPROVED_DIGEST = "588bcc376fb7c3ba60f3720bccb3c431644e1e19aebffb32db2be857dcbd15d5"
WRONG_DIGEST = "0" * 64
INSTALLER_PATH = "/tmp/install.sh"
CHECK_COMMAND = f'echo "${{ANTIGRAVITY_INSTALL_SHA256}}  {INSTALLER_PATH}" | sha256sum -c -'
RUN_INSTALLER = f"bash {INSTALLER_PATH}"
NEXT_COMMAND = " && \\\n    "

ANTIGRAVITY_STAGE = re.compile(r"^FROM holon-base AS agent-antigravity\n(.*?)(?=^FROM |\Z)", re.MULTILINE | re.DOTALL)
RUN_INSTRUCTION = re.compile(r"^RUN (?:.*\\\n)*.*$", re.MULTILINE)
MOUNT_OPTION = re.compile(r"--mount=\S+\s+(?:\\\n\s*)?")
DIGEST_ARG = re.compile(r"^ARG ANTIGRAVITY_INSTALL_SHA256(?:=(\S*))?\s*$", re.MULTILINE)


def _antigravity_stage(dockerfile: str) -> str:
    stage = ANTIGRAVITY_STAGE.search(dockerfile)
    assert stage is not None
    return stage.group(1)


def _install_command(dockerfile: str, installer: pathlib.Path) -> str:
    [run_instruction] = RUN_INSTRUCTION.findall(_antigravity_stage(dockerfile))
    command = MOUNT_OPTION.sub("", run_instruction.removeprefix("RUN "))
    assert INSTALLER_PATH in command
    return command.replace(INSTALLER_PATH, str(installer))


def _fixture_installer(tmp_path: pathlib.Path) -> str:
    return f"touch {shlex.quote(str(tmp_path / 'installer-ran'))}\n"


def _run_install_command(dockerfile: str, digest: str, tmp_path: pathlib.Path) -> tuple[int, bool]:
    served_installer = tmp_path / "served.sh"
    served_installer.write_text(_fixture_installer(tmp_path), encoding="utf-8")
    downloaded_installer = tmp_path / "install.sh"
    stub_directory = tmp_path / "bin"
    stub_directory.mkdir()
    stub_curl = stub_directory / "curl"
    stub_curl.write_text(
        f"#!/bin/sh\ncp {shlex.quote(str(served_installer))} {shlex.quote(str(downloaded_installer))}\n"
    )
    stub_curl.chmod(0o755)
    completed = subprocess.run(
        ["sh", "-c", _install_command(dockerfile, downloaded_installer)],
        env={"PATH": f"{stub_directory}{os.pathsep}{os.environ['PATH']}", "ANTIGRAVITY_INSTALL_SHA256": digest},
        cwd=tmp_path,
        capture_output=True,
        timeout=30,
        check=False,
    )
    return completed.returncode, (tmp_path / "installer-ran").exists()


def test_approved_digest_is_the_arg_default_declared_before_the_run() -> None:
    stage = _antigravity_stage(DOCKERFILE_PATH.read_text(encoding="utf-8"))
    before_run, _, _ = stage.partition("\nRUN ")
    assert DIGEST_ARG.findall(stage) == [APPROVED_DIGEST]
    assert DIGEST_ARG.findall(before_run) == [APPROVED_DIGEST]


def test_installer_with_the_expected_digest_runs(tmp_path: pathlib.Path) -> None:
    digest = hashlib.sha256(_fixture_installer(tmp_path).encode()).hexdigest()
    outcome = _run_install_command(DOCKERFILE_PATH.read_text(encoding="utf-8"), digest, tmp_path)
    assert outcome == (0, True)


@pytest.mark.parametrize("digest", [WRONG_DIGEST, ""], ids=["wrong", "empty"])
def test_installer_without_a_matching_digest_never_runs(digest: str, tmp_path: pathlib.Path) -> None:
    exit_code, installer_ran = _run_install_command(DOCKERFILE_PATH.read_text(encoding="utf-8"), digest, tmp_path)
    assert exit_code != 0
    assert not installer_ran


@pytest.mark.parametrize(
    ("safe_form", "unsafe_form"),
    [
        (f"{CHECK_COMMAND}{NEXT_COMMAND}", ""),
        (f"{CHECK_COMMAND} &&", f"{CHECK_COMMAND} ;"),
        (f"{CHECK_COMMAND}{NEXT_COMMAND}{RUN_INSTALLER}", f"{RUN_INSTALLER}{NEXT_COMMAND}{CHECK_COMMAND}"),
    ],
    ids=["check-removed", "check-result-ignored", "check-after-run"],
)
def test_unsafe_install_command_is_detected(safe_form: str, unsafe_form: str, tmp_path: pathlib.Path) -> None:
    dockerfile = DOCKERFILE_PATH.read_text(encoding="utf-8")
    unsafe_dockerfile = dockerfile.replace(safe_form, unsafe_form)
    assert unsafe_dockerfile != dockerfile
    _, installer_ran = _run_install_command(unsafe_dockerfile, WRONG_DIGEST, tmp_path)
    assert installer_ran
