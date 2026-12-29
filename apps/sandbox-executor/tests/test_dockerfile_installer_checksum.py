import hashlib
import os
import pathlib
import re
import subprocess
import sys

import pytest

DOCKERFILE_PATH = pathlib.Path(__file__).parent.parent / "Dockerfile"

APPROVED_SHA256 = "588bcc376fb7c3ba60f3720bccb3c431644e1e19aebffb32db2be857dcbd15d5"
INSTALLER_PATH = "/tmp/install.sh"
FAKE_INSTALLER = "touch installed\n"
REFUSAL = "ANTIGRAVITY_INSTALL_SHA256 must be exactly 64 lowercase hexadecimal characters"

ANTIGRAVITY_STAGE = re.compile(r"^FROM \S+ AS agent-antigravity\n(.*?)(?=^FROM |\Z)", flags=re.MULTILINE | re.DOTALL)
CHECKSUM_ARG = re.compile(r"^ARG ANTIGRAVITY_INSTALL_SHA256(?:=(.*))?$", flags=re.MULTILINE)
RUN_INSTRUCTION = re.compile(r"^RUN ((?:.*\\\n)*.*)$", flags=re.MULTILINE)
MOUNT_FLAGS = re.compile(r"\A(?:--mount=\S+\s+(?:\\\n\s*)?)+")
CHECKSUM_LINK = re.compile(r"printf [^|&;]*\| sha256sum -c - && ")

FAKE_CURL = f"""#!{sys.executable}
import pathlib, sys
pathlib.Path(sys.argv[sys.argv.index("-o") + 1]).write_text({FAKE_INSTALLER!r}, encoding="utf-8")
"""
FAKE_SHA256SUM = f"""#!{sys.executable}
import hashlib, pathlib, sys
pathlib.Path("compared").touch()
expected, path = sys.stdin.read().removesuffix("\\n").rsplit("  ", 1)
sys.exit(hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest() != expected)
"""


def _installer_command(dockerfile: str) -> str:
    stage = ANTIGRAVITY_STAGE.search(dockerfile)
    assert stage
    checksum_arg = CHECKSUM_ARG.search(stage.group(1))
    assert checksum_arg
    instructions = RUN_INSTRUCTION.findall(stage.group(1), checksum_arg.end())
    assert len(instructions) == 1
    command = MOUNT_FLAGS.sub("", instructions[0])
    assert INSTALLER_PATH in command
    return command


def _run_command(command: str, checksum: str, workdir: pathlib.Path) -> subprocess.CompletedProcess[str]:
    fakes = workdir / "fakes"
    fakes.mkdir()
    for name, script in (("curl", FAKE_CURL), ("sha256sum", FAKE_SHA256SUM)):
        (fakes / name).write_text(script, encoding="utf-8")
        (fakes / name).chmod(0o755)
    return subprocess.run(
        ["/bin/sh", "-c", command.replace(INSTALLER_PATH, str(workdir / "install.sh"))],
        cwd=workdir,
        env={"PATH": f"{fakes}{os.pathsep}{os.defpath}", "ANTIGRAVITY_INSTALL_SHA256": checksum},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_checksum_default_is_the_approved_digest() -> None:
    assert CHECKSUM_ARG.findall(DOCKERFILE_PATH.read_text(encoding="utf-8")) == [APPROVED_SHA256]


def test_matching_installer_runs(tmp_path: pathlib.Path) -> None:
    command = _installer_command(DOCKERFILE_PATH.read_text(encoding="utf-8"))
    result = _run_command(command, hashlib.sha256(FAKE_INSTALLER.encode()).hexdigest(), tmp_path)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "installed").exists()


def test_mismatching_installer_stops_the_build(tmp_path: pathlib.Path) -> None:
    result = _run_command(_installer_command(DOCKERFILE_PATH.read_text(encoding="utf-8")), APPROVED_SHA256, tmp_path)
    assert result.returncode != 0
    assert (tmp_path / "compared").exists()
    assert not (tmp_path / "installed").exists()


def test_dropping_the_checksum_link_lets_a_mismatching_installer_run(tmp_path: pathlib.Path) -> None:
    command = _installer_command(DOCKERFILE_PATH.read_text(encoding="utf-8"))
    unchecked_command, removals = CHECKSUM_LINK.subn("", command.replace("\\\n", ""))
    assert removals == 1
    _run_command(unchecked_command, APPROVED_SHA256, tmp_path)
    assert (tmp_path / "installed").exists()


@pytest.mark.parametrize(
    "checksum",
    [
        "",
        APPROVED_SHA256[:63],
        f"{APPROVED_SHA256}0",
        APPROVED_SHA256.upper(),
        f"{APPROVED_SHA256[:63]}g",
        f"{APPROVED_SHA256[:63]}\n",
        f" {APPROVED_SHA256[:63]}",
    ],
    ids=["empty", "short", "long", "uppercase", "non-hex", "trailing-newline", "leading-space"],
)
def test_malformed_checksum_is_refused_before_the_comparison(checksum: str, tmp_path: pathlib.Path) -> None:
    result = _run_command(_installer_command(DOCKERFILE_PATH.read_text(encoding="utf-8")), checksum, tmp_path)
    assert result.returncode != 0
    assert REFUSAL in result.stderr
    assert not (tmp_path / "compared").exists()
    assert not (tmp_path / "installed").exists()
