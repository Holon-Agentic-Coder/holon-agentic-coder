from __future__ import annotations

import ast
import importlib
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import sandbox_executor.entrypoint.executor as executor
from sandbox_executor.entrypoint.execution_args import ExecutionArgs
from sandbox_executor.entrypoint.executor import (
    agent_output,
    commands,
    outcome,
    pre_push,
    repair,
    run,
    seams,
    sub_intents,
)

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
executor_main = importlib.import_module("sandbox_executor.entrypoint.executor.main")
USAGE_LINE = "Usage: executor.py <plan_branch> [agent_name] [model_name] [partial_execution_branch]"
STEP_MODULES: tuple[ModuleType, ...] = (
    executor_main,
    run,
    outcome,
    agent_output,
    commands,
    sub_intents,
    repair,
    pre_push,
)
SEAM_REEXPORTERS: frozenset[ModuleType] = frozenset({executor_main, commands})
PACKAGE_NAME = executor.__name__
SEAM_BINDINGS_AT_IMPORT: dict[str, object] = dict(vars(seams))
PACKAGE_SEAM_REEXPORTS: frozenset[str] = frozenset(
    name for name in SEAM_BINDINGS_AT_IMPORT if not name.startswith("__") and hasattr(executor, name)
)


def seam_names_called_by(module: ModuleType) -> set[str]:
    tree = ast.parse(Path(module.__file__ or "").read_text())
    return {
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "seams"
    }


def seam_calls() -> list[tuple[ModuleType, str]]:
    return [(module, name) for module in STEP_MODULES for name in sorted(seam_names_called_by(module))]


def imported_module_names(module: ModuleType) -> set[str]:
    tree = ast.parse(Path(module.__file__ or "").read_text())
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def _run_python(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run the repository's interpreter on the in-repo ``src`` tree with a scrubbed environment."""
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(SRC_DIR)}
    return subprocess.run(
        [sys.executable, *args], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60, check=False
    )


def test_python_dash_m_runs_the_package_entry(tmp_path: Path) -> None:
    """``python -m sandbox_executor.entrypoint.executor`` with no arguments prints the usage line and exits 1."""
    result = _run_python(tmp_path, "-m", "sandbox_executor.entrypoint.executor")

    assert result.returncode == 1, result.stderr
    assert result.stdout.splitlines() == [USAGE_LINE]
    assert "cannot be directly executed" not in result.stderr
    assert result.stderr == ""


def test_python_dash_m_resolves_the_in_repo_package(tmp_path: Path) -> None:
    """The entry test above exercises this checkout's package, not another installed copy."""
    probe = "import sandbox_executor.entrypoint.executor as m; print(m.__file__)"
    result = _run_python(tmp_path, "-c", probe)

    assert result.returncode == 0, result.stderr
    assert Path(result.stdout.strip()) == SRC_DIR / "sandbox_executor" / "entrypoint" / "executor" / "__init__.py"


def _recording_run_cmd(calls: list[list[str]], returncode: int = 0) -> Callable[..., Any]:
    """A ``run_cmd`` stand-in that records each command and returns ``returncode`` without running anything."""

    def fake_run_cmd(args: list[str], cwd: str | None = None, check: bool = True, env: Any = None) -> Any:
        calls.append(list(args))
        return subprocess.CompletedProcess(args, returncode, stdout="", stderr="")

    return fake_run_cmd


def _drive_repair(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[list[str]]:
    calls: list[list[str]] = []
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.run_cmd", _recording_run_cmd(calls))
    repair._persist_safe_directory(str(tmp_path))
    return calls


def _drive_pre_push(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[list[str]]:
    calls: list[list[str]] = []
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.run_cmd", _recording_run_cmd(calls, returncode=1))
    ok, message = pre_push.sync_and_reconcile_pre_push(str(tmp_path), target_branch="main")
    assert (ok, message) == (True, "Remote branch origin/main not found")
    return calls


def _drive_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[list[str]]:
    calls: list[list[str]] = []

    class FakeRunner:
        def validate(self) -> None:
            calls.append(["runner.validate"])

    def fake_get_runner(agent_name: str) -> FakeRunner:
        calls.append(["get_runner", agent_name])
        return FakeRunner()

    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.get_runner", fake_get_runner)
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.get_workspace_dir", lambda: str(tmp_path))
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.workspace_mounted", lambda: False)
    execution = run.ExecutionRun(ExecutionArgs.from_argv(["executor.py", "I-x/P-1/_", "fake-agent", "fake-model"]))
    with pytest.raises(SystemExit) as excinfo:
        execution.run()
    assert excinfo.value.code == 1
    assert execution.repo_dir == str(tmp_path)
    return calls


def _drive_commands(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[list[str]]:
    calls: list[list[str]] = []

    def fake_safe_directories(repo_dir: str) -> list[str]:
        calls.append(["_get_local_safe_directories", repo_dir])
        return ["*"]

    def fake_subprocess_run(args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(args))
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams._get_local_safe_directories", fake_safe_directories)
    monkeypatch.setattr(seams.subprocess, "run", fake_subprocess_run)
    commands.run_cmd(["git", "status"], cwd=str(tmp_path))
    assert ["git", "-c", f"safe.directory={tmp_path}", "status"] in calls
    return calls


@pytest.mark.parametrize(
    "drive",
    [_drive_repair, _drive_pre_push, _drive_run, _drive_commands],
    ids=["repair", "pre_push", "run", "commands"],
)
def test_patching_seams_reaches_the_step_modules(
    drive: Callable[[pytest.MonkeyPatch, Path], list[list[str]]], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = drive(monkeypatch, tmp_path)

    assert calls, "the patched seams attribute was never called: the step module bypasses the seam"


def module_id(value: object) -> str:
    return value.__name__.rsplit(".", 1)[-1] if isinstance(value, ModuleType) else str(value)


@pytest.mark.parametrize(("module", "name"), seam_calls(), ids=module_id)
def test_a_patch_on_seams_is_what_the_step_module_looks_up(
    module: ModuleType, name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sentinel = object()
    monkeypatch.setattr(seams, name, sentinel)

    assert module.seams is seams
    assert getattr(module.seams, name) is sentinel


@pytest.mark.parametrize(("module", "name"), seam_calls(), ids=module_id)
def test_step_modules_bind_no_seam_name_of_their_own(module: ModuleType, name: str) -> None:
    if module in SEAM_REEXPORTERS and hasattr(module, name):
        assert getattr(module, name) is getattr(seams, name)
    else:
        assert not hasattr(module, name), f"{module.__name__} binds {name} itself; read it as seams.{name}"


def test_every_step_module_calls_through_seams_or_its_own_package_siblings() -> None:
    assert len(seam_calls()) > 0
    for module in STEP_MODULES:
        assert not hasattr(module, "executor_facade")
        assert PACKAGE_NAME not in imported_module_names(module)


def is_in_executor_package(module_name: str) -> bool:
    return module_name == PACKAGE_NAME or module_name.startswith(f"{PACKAGE_NAME}.")


def test_seams_imports_nothing_from_the_executor_package() -> None:
    assert not any(is_in_executor_package(name) for name in imported_module_names(seams))


@pytest.mark.parametrize("name", sorted(PACKAGE_SEAM_REEXPORTS), ids=str)
def test_the_package_reexports_seam_names_as_the_identical_object(name: str) -> None:
    assert getattr(executor, name) is SEAM_BINDINGS_AT_IMPORT[name]
