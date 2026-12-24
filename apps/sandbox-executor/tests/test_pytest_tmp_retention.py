from __future__ import annotations

import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
PYTEST_CONFIGURATIONS = {
    "root": REPO_ROOT / "pyproject.toml",
    "sandbox_executor": REPO_ROOT / "apps" / "sandbox-executor" / "pyproject.toml",
}
EXPECTED_RETENTION = {"tmp_path_retention_policy": "failed", "tmp_path_retention_count": 1}
CHILD_TESTS = "\n".join(
    [
        "from pathlib import Path",
        "",
        "import pytest",
        "",
        'RECORDS = Path(__file__).parent / "records"',
        "",
        "",
        "def test_1_passes(tmp_path: Path) -> None:",
        '    (RECORDS / "passed").write_text(str(tmp_path), encoding="utf-8")',
        '    read_only_file = tmp_path / "read_only.txt"',
        '    read_only_file.write_text("kept read-only", encoding="utf-8")',
        "    read_only_file.chmod(0o400)",
        '    read_only_directory = tmp_path / "read_only_directory"',
        "    read_only_directory.mkdir()",
        "    # why: pytest removes with rmtree(ignore_errors=True), so only an empty read-only directory is removable;",
        "    # a read-only directory that still holds entries would be kept.",
        "    read_only_directory.chmod(0o500)",
        "",
        "",
        "def test_2_fails(tmp_path: Path) -> None:",
        '    (RECORDS / "failed").write_text(str(tmp_path), encoding="utf-8")',
        '    (tmp_path / "marker").write_text("failing test output", encoding="utf-8")',
        '    pytest.fail("expected failure")',
        "",
        "",
        "def test_3_observes() -> None:",
        '    passed_tmp_path = Path((RECORDS / "passed").read_text(encoding="utf-8"))',
        '    observation = "present" if passed_tmp_path.exists() else "absent"',
        '    (RECORDS / "observed_during_session").write_text(observation, encoding="utf-8")',
        "",
    ]
)


def _pytest_table(pyproject: Path) -> dict[str, object]:
    return tomllib.loads(pyproject.read_text(encoding="utf-8"))["tool"]["pytest"]["ini_options"]


def _hermetic_child_env(temproot: Path) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")}
    env["PYTEST_DEBUG_TEMPROOT"] = str(temproot)
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    return env


@pytest.mark.parametrize("pyproject", PYTEST_CONFIGURATIONS.values(), ids=PYTEST_CONFIGURATIONS.keys())
def test_pytest_table_keeps_only_failed_tmp_paths_of_one_session(pyproject: Path) -> None:
    table = _pytest_table(pyproject)

    assert {key: table[key] for key in EXPECTED_RETENTION} == EXPECTED_RETENTION
    assert type(table["tmp_path_retention_count"]) is int


@pytest.mark.parametrize("pyproject", PYTEST_CONFIGURATIONS.values(), ids=PYTEST_CONFIGURATIONS.keys())
def test_child_session_removes_passing_tmp_path_and_keeps_failing_one(tmp_path: Path, pyproject: Path) -> None:
    table = _pytest_table(pyproject)
    project = tmp_path / "project"
    records = project / "records"
    temproot = tmp_path / "temproot"
    records.mkdir(parents=True)
    temproot.mkdir()
    retention_lines = [f"{key} = {table[key]}" for key in EXPECTED_RETENTION]
    (project / "pytest.ini").write_text("\n".join(["[pytest]", *retention_lines, ""]), encoding="utf-8")
    (project / "test_retention_child.py").write_text(CHILD_TESTS, encoding="utf-8")

    child = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "test_retention_child.py"],
        cwd=project,
        env=_hermetic_child_env(temproot),
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    child_output = child.stdout + child.stderr
    passed_tmp_path = Path((records / "passed").read_text(encoding="utf-8"))
    failed_tmp_path = Path((records / "failed").read_text(encoding="utf-8"))
    assert child.returncode == 1, child_output
    assert (records / "observed_during_session").read_text(encoding="utf-8") == "absent", child_output
    assert not passed_tmp_path.exists(), child_output
    assert failed_tmp_path.exists(), child_output
    assert (failed_tmp_path / "marker").exists(), child_output
    assert passed_tmp_path.is_relative_to(temproot.resolve()), child_output
    assert failed_tmp_path.is_relative_to(temproot.resolve()), child_output
