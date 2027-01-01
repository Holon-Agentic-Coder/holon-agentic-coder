from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, replace
from pathlib import Path

import pytest
from sandbox_executor.review_scoped_guard import (
    SCOPED_TEST_FILE_LIMIT,
    read_guard_record,
    scoped_turn_env,
    targeted_turn_env,
)

PLUGIN_SOURCE = Path(__file__).resolve().parents[1] / "entrypoint" / "pytest_guard"
TEST_FILES = 25
REFUSAL = "holon scoped review: this run would take the turn to"
MARKER_VARIABLE = "GUARD_PROBE_MARKER"
CONFTEST = f"""import os
import pathlib


def pytest_runtest_setup(item):
    pathlib.Path(os.environ["{MARKER_VARIABLE}"]).write_text("ran", encoding="utf-8")
"""
INI = "[pytest]\naddopts = -p no:cacheprovider\n"
SUBPROCESS_SCRIPT = "import subprocess, sys\nsys.exit(subprocess.call([sys.executable, '-m', 'pytest']))\n"
CHILD_RUN_SECONDS = 120


@dataclass(frozen=True)
class ScratchProject:
    tree: Path
    record: Path
    marker: Path
    env: dict[str, str]

    def run(self, command: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/sh", "-c", command],
            cwd=self.tree,
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
            timeout=CHILD_RUN_SECONDS,
        )

    def events(self) -> list[str]:
        return [str(entry.get("event")) for entry in read_guard_record(str(self.record))]


def _child_base_env(venv_bin: Path) -> dict[str, str]:
    base = {name: value for name, value in os.environ.items() if not name.startswith(("PYTEST_", "COV_CORE_"))}
    base["PATH"] = os.pathsep.join((str(venv_bin), base.get("PATH", "")))
    base["UV_OFFLINE"] = "1"
    return base


def _write_tree(tree: Path) -> None:
    (tree / "tests").mkdir(parents=True)
    (tree / "conf").mkdir()
    for number in range(1, TEST_FILES + 1):
        (tree / "tests" / f"test_f{number:02d}.py").write_text("def test_one():\n    assert True\n", encoding="utf-8")
    (tree / "conftest.py").write_text(CONFTEST, encoding="utf-8")
    (tree / "pytest.ini").write_text(INI, encoding="utf-8")
    (tree / "conf" / "other.ini").write_text(INI, encoding="utf-8")
    (tree / "run_suite.py").write_text(SUBPROCESS_SCRIPT, encoding="utf-8")


@pytest.fixture
def project(tmp_path: Path) -> ScratchProject:
    tree = tmp_path / "tree"
    _write_tree(tree)
    plugin_dir = shutil.copytree(PLUGIN_SOURCE, tmp_path / "plugin")
    record = tmp_path / "guard" / "record.jsonl"
    record.parent.mkdir()
    marker = tmp_path / "ran"
    base = {**_child_base_env(Path(sys.executable).parent), MARKER_VARIABLE: str(marker)}
    env = scoped_turn_env(str(tree), str(record), base=base, plugin_dir=str(plugin_dir))
    assert env is not None
    return ScratchProject(tree, record, marker, env)


BYPASSES = [
    "pytest",
    "py.test",
    "python -m pytest",
    "python -mpytest",
    "pytest -k f01 -k ''",
    "pytest -m smoke -m ''",
    "PYTEST_ADDOPTS='-k f01' pytest -k ''",
    "export PYTEST_ADDOPTS='-k f01'; pytest -k ''",
    "python -c 'import pytest; raise SystemExit(pytest.main([]))'",
    "python run_suite.py",
    "p=pytest; $p",
    'set -- pytest; "$@"',
    'CMD=pytest; eval "$CMD"',
    "$(printf pytest)",
    "printf 'pytest\\n' > run.sh; sh run.sh",
    "pytest -c conf/other.ini",
    "pytest --rootdir /",
    "pytest -n 2",
    "pytest -n 2 -k test",
]


@pytest.mark.parametrize("command", BYPASSES)
def test_a_wide_run_is_refused_before_any_test_runs_however_it_is_started(
    project: ScratchProject, command: str
) -> None:
    result = project.run(command)
    assert result.returncode != 0, result.stdout + result.stderr
    assert REFUSAL in result.stdout + result.stderr
    assert f"over the limit of {SCOPED_TEST_FILE_LIMIT}" in result.stdout + result.stderr
    assert not project.marker.exists()
    assert project.events()[0] == "start" and "refused" in project.events()


@pytest.mark.parametrize(
    ("command", "files"),
    [
        ("pytest tests/test_f01.py tests/test_f02.py", 2),
        ("pytest -k 'f01 or f02 or f03'", 3),
        ("pytest -n 2 tests/test_f01.py tests/test_f02.py", 2),
        ("PYTEST_ADDOPTS='-k f04' pytest", 1),
        ("pytest -k '' -k f05", 1),
    ],
)
def test_named_files_and_a_narrow_selection_run_and_are_recorded(
    project: ScratchProject, command: str, files: int
) -> None:
    result = project.run(command)
    assert result.returncode == 0, result.stdout + result.stderr
    assert project.marker.exists()
    allowed = [entry for entry in read_guard_record(str(project.record)) if entry.get("event") == "allowed"]
    assert len(allowed) == 1 and len(allowed[0]["files"]) == files


def test_a_collect_only_run_of_the_whole_tree_is_never_refused(project: ScratchProject) -> None:
    result = project.run("pytest --collect-only -q")
    assert result.returncode == 0, result.stdout + result.stderr
    assert project.events() == ["start", "collect_only"]
    assert not project.marker.exists()


def test_the_limit_is_cumulative_over_the_turn(project: ScratchProject) -> None:
    batches = [" ".join(f"tests/test_f{number:02d}.py" for number in range(start, start + 8)) for start in (1, 9, 17)]
    assert [project.run(f"pytest {batch}").returncode for batch in batches[:2]] == [0, 0]
    third = project.run(f"pytest {batches[2]}")
    assert third.returncode != 0 and "to 24 distinct test files" in third.stdout + third.stderr
    assert project.events().count("allowed") == 2 and project.events()[-1] == "refused"


def test_the_guard_is_inert_without_its_variable(project: ScratchProject) -> None:
    inert = {name: value for name, value in project.env.items() if name != "HOLON_SCOPED_TEST_GUARD"}
    result = subprocess.run(
        ["pytest", "-q"], cwd=project.tree, env=inert, capture_output=True, text=True, check=False, timeout=60
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert project.marker.exists() and not project.record.exists()


def _works_offline(project: ScratchProject, launcher: str) -> bool:
    if shutil.which("uv", path=project.env["PATH"]) is None:
        return False
    return project.run(f"{launcher} --version").returncode == 0


@pytest.mark.parametrize("launcher", ["uv run pytest", "uv run python -m pytest", "uvx pytest", "uv tool run py.test"])
def test_the_uv_spellings_are_refused_when_they_run_offline(project: ScratchProject, launcher: str) -> None:
    if not _works_offline(project, launcher):
        pytest.skip(f"{launcher} cannot start offline here")
    project.record.unlink(missing_ok=True)
    result = project.run(launcher)
    assert result.returncode != 0 and REFUSAL in result.stdout + result.stderr
    assert not project.marker.exists()


STRIPPING_CONFTEST = """import os

import pytest


@pytest.fixture(autouse=True)
def no_ambient_holon(monkeypatch):
    for name in list(os.environ):
        if name.startswith("HOLON_"):
            monkeypatch.delenv(name, raising=False)
"""
STRESS_TEST = f"""import os
import subprocess
import sys

import pytest


@pytest.mark.stress
def test_starts_a_child_run():
    child = f"import pathlib; pathlib.Path({{os.environ['{MARKER_VARIABLE}']!r}}).write_text('ran')"
    subprocess.run([sys.executable, "-c", child], check=True)
"""


@pytest.mark.parametrize("workers", ["", "-n 2"], ids=["one-process", "xdist"])
def test_targeted_mode_refuses_a_stress_test_before_its_fixtures_strip_the_guard(
    project: ScratchProject, workers: str
) -> None:
    (project.tree / "conftest.py").write_text(STRIPPING_CONFTEST, encoding="utf-8")
    (project.tree / "pytest.ini").write_text(f"{INI}markers =\n    stress: starts the suite\n", encoding="utf-8")
    (project.tree / "tests" / "test_survival.py").write_text(STRESS_TEST, encoding="utf-8")
    env = targeted_turn_env(
        str(project.tree), base=project.env, plugin_dir=project.env["PYTHONPATH"].split(os.pathsep)[0]
    )
    assert env is not None

    result = replace(project, env=env).run(f"pytest {workers} tests/test_survival.py")

    assert result.returncode == pytest.ExitCode.TESTS_FAILED, result.stdout + result.stderr
    assert "refusing a test marked stress" in result.stdout
    assert not project.marker.exists()


CHILD_PYTEST_TEST = """import os
import subprocess
import sys


def test_starts_a_child_pytest_with_an_import_path_of_its_own(tmp_path):
    (tmp_path / "test_child.py").write_text("def test_one():\\n    assert True\\n", encoding="utf-8")
    child = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "test_child.py"],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert child.returncode == 0, child.stdout + child.stderr
"""


@pytest.mark.parametrize("workers", ["", "-n 2"], ids=["one-process", "xdist"])
def test_a_child_pytest_that_replaces_the_import_path_runs_inside_a_targeted_turn(
    project: ScratchProject, workers: str
) -> None:
    (project.tree / "tests" / "test_child_run.py").write_text(CHILD_PYTEST_TEST, encoding="utf-8")
    env = targeted_turn_env(
        str(project.tree), base=project.env, plugin_dir=project.env["PYTHONPATH"].split(os.pathsep)[0]
    )
    assert env is not None
    targeted = replace(project, env=env)

    result = targeted.run(f"pytest {workers} tests/test_child_run.py")

    assert result.returncode == 0, result.stdout + result.stderr
    assert targeted.run("pytest").returncode == pytest.ExitCode.USAGE_ERROR


def test_targeted_guard_allows_real_whole_tree_list_and_refuses_unscoped_runs(tmp_path: Path) -> None:
    import json

    from sandbox_executor.entrypoint.whole_tree_tests import WHOLE_TREE_TESTS_RELPATH

    repo_root = Path(__file__).resolve().parents[3]
    listed = json.loads(repo_root.joinpath(*WHOLE_TREE_TESTS_RELPATH).read_text(encoding="utf-8"))["tests"]
    assert listed

    tree = tmp_path / "real_list_tree"
    affected = "apps/sandbox-executor/tests/test_affected_sample.py"
    for rel in [*listed, affected]:
        target = tree / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    (tree / "pytest.ini").write_text(
        "[pytest]\naddopts = -p no:cacheprovider --import-mode=importlib\n", encoding="utf-8"
    )

    plugin_dir = shutil.copytree(PLUGIN_SOURCE, tmp_path / "plugin_real_list")
    base = _child_base_env(Path(sys.executable).parent)
    env = targeted_turn_env(str(tree), base=base, plugin_dir=str(plugin_dir))
    assert env is not None

    def _run_args(args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "pytest", *args],
            cwd=tree,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=CHILD_RUN_SECONDS,
        )

    listed_run = _run_args(["-q", "-m", "not integration_test and not stress", *listed])
    assert listed_run.returncode == 0, listed_run.stdout + listed_run.stderr

    combined_run = _run_args(["-q", "-m", "not integration_test and not stress", *listed, affected])
    assert combined_run.returncode == 0, combined_run.stdout + combined_run.stderr

    no_files = _run_args(["-q"])
    assert no_files.returncode == pytest.ExitCode.USAGE_ERROR

    directory_run = _run_args(["-q", "apps/sandbox-executor/tests"])
    assert directory_run.returncode == pytest.ExitCode.USAGE_ERROR
