import hashlib
import os
import pathlib
import re
import subprocess
from typing import NamedTuple

import pytest

DOCKERFILE_PATH = pathlib.Path(__file__).parent.parent / "Dockerfile"
APPROVED_DIGEST = "588bcc376fb7c3ba60f3720bccb3c431644e1e19aebffb32db2be857dcbd15d5"
WRONG_DIGEST = "0" * 64
DOWNLOADED_INSTALLER = "/tmp/install.sh"
INSTALLER_CALL = f"bash {DOWNLOADED_INSTALLER}"
FIXTURE_INSTALLER = 'touch "$(dirname "$0")/installer-ran"\n'
FIXTURE_DIGEST = hashlib.sha256(FIXTURE_INSTALLER.encode()).hexdigest()

ANTIGRAVITY_STAGE = re.compile(
    r"^FROM holon-base AS agent-antigravity\n(.*?)(?=^FROM |\Z)", flags=re.MULTILINE | re.DOTALL
)
RUN_INSTRUCTION = re.compile(r"^RUN ((?:.*\\\n)*.*)$", flags=re.MULTILINE)
MOUNT_OPTION = re.compile(r"--mount=\S+")
DIGEST_ARG = re.compile(r"^ARG ANTIGRAVITY_INSTALL_SHA256(?:=(\S*))?$", flags=re.MULTILINE)
CHECKSUM_CHECK = re.compile(r'(echo "[^"\n]*" \| sha256sum -c -) &&(?: |\\\n)+')


class InstallOutcome(NamedTuple):
    exit_code: int
    installer_ran: bool


def _antigravity_stage(dockerfile: str) -> str:
    stages = ANTIGRAVITY_STAGE.findall(dockerfile)
    assert len(stages) == 1
    return stages[0]


def _install_command(dockerfile: str) -> str:
    instructions = RUN_INSTRUCTION.findall(_antigravity_stage(dockerfile))
    assert len(instructions) == 1
    return MOUNT_OPTION.sub("", instructions[0])


def _run_install(dockerfile: str, digest: str, tmp_path: pathlib.Path) -> InstallOutcome:
    fixture_installer = tmp_path / "fixture.sh"
    fixture_installer.write_text(FIXTURE_INSTALLER, encoding="utf-8")
    downloaded_installer = tmp_path / "install.sh"
    stub_directory = tmp_path / "bin"
    stub_directory.mkdir()
    stub_curl = stub_directory / "curl"
    stub_curl.write_text(f"#!/bin/sh\ncp '{fixture_installer}' '{downloaded_installer}'\n", encoding="utf-8")
    stub_curl.chmod(0o755)

    completed = subprocess.run(
        ["sh", "-c", _install_command(dockerfile).replace(DOWNLOADED_INSTALLER, str(downloaded_installer))],
        env={
            "PATH": f"{stub_directory}{os.pathsep}{os.environ['PATH']}",
            "ANTIGRAVITY_INSTALL_SHA256": digest,
        },
        capture_output=True,
        check=False,
        timeout=30,
    )
    return InstallOutcome(completed.returncode, (tmp_path / "installer-ran").exists())


def _weaken(dockerfile: str, weakness: str) -> str:
    check = CHECKSUM_CHECK.search(dockerfile)
    assert check
    unchecked = dockerfile.replace(check.group(0), "")
    return {
        "check removed": unchecked,
        "check result ignored": dockerfile.replace(check.group(0), f"{check.group(1)} ; "),
        "check after installer call": unchecked.replace(INSTALLER_CALL, f"{INSTALLER_CALL} && {check.group(1)}"),
    }[weakness]


def test_approved_digest_is_the_arg_default_declared_before_the_install_command() -> None:
    stage = _antigravity_stage(DOCKERFILE_PATH.read_text(encoding="utf-8"))
    declarations = list(DIGEST_ARG.finditer(stage))
    assert [declaration.group(1) for declaration in declarations] == [APPROVED_DIGEST]
    install_instruction = RUN_INSTRUCTION.search(stage)
    assert install_instruction
    assert declarations[0].start() < install_instruction.start()


def test_installer_with_the_expected_digest_runs(tmp_path: pathlib.Path) -> None:
    outcome = _run_install(DOCKERFILE_PATH.read_text(encoding="utf-8"), FIXTURE_DIGEST, tmp_path)
    assert outcome == InstallOutcome(exit_code=0, installer_ran=True)


@pytest.mark.parametrize("digest", [WRONG_DIGEST, ""], ids=["wrong", "empty"])
def test_installer_without_the_expected_digest_stops_the_build(digest: str, tmp_path: pathlib.Path) -> None:
    outcome = _run_install(DOCKERFILE_PATH.read_text(encoding="utf-8"), digest, tmp_path)
    assert outcome.exit_code != 0
    assert not outcome.installer_ran


@pytest.mark.parametrize("weakness", ["check removed", "check result ignored", "check after installer call"])
def test_weakened_check_is_detected_by_the_installer_running(weakness: str, tmp_path: pathlib.Path) -> None:
    dockerfile = DOCKERFILE_PATH.read_text(encoding="utf-8")
    weakened = _weaken(dockerfile, weakness)
    assert weakened != dockerfile
    assert _run_install(weakened, WRONG_DIGEST, tmp_path).installer_ran
