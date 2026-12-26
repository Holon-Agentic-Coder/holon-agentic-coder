from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor import review_scoped_guard, turns
from sandbox_executor.entrypoint import conflict_resolver, conflict_resolver_verify
from sandbox_executor.entrypoint.conflict_resolver import ResolverInput
from sandbox_executor.entrypoint.execution_args import TARGETED_EXECUTE_TESTS_FLAG, ExecutionArgs
from sandbox_executor.entrypoint.executor import ExecutionRun
from sandbox_executor.entrypoint.executor import seams as executor_seams
from sandbox_executor.entrypoint.executor.targeted import executor_turn_env
from sandbox_executor.review_scoped_guard import (
    DEFAULT_TARGETED_COMMAND,
    GUARD_PLUGIN,
    GUARD_VARIABLE,
    TARGETED_MODE,
    targeted_turn_env,
)
from sandbox_executor.turn_supervision import build_turn_env

PLUGIN_SOURCE = Path(__file__).resolve().parents[1] / "entrypoint" / "pytest_guard"
REPO_ROOT = Path(__file__).resolve().parents[3]
EXECUTOR_TEMPLATE = (REPO_ROOT / "holon-config" / "prompts" / "executor.template.md").read_text(encoding="utf-8")
GROUP_A_FILES = 24
GROUP_B_FILES = 6
TEST_FILES = GROUP_A_FILES + GROUP_B_FILES
MARKER_VARIABLE = "TARGETED_GUARD_PROBE_MARKER"
TARGETED_CMD = "uv run pytest -m 'not integration_test and not stress' tests/group_a/test_f01.py"
CONFTEST = f"""import os
import pathlib


def pytest_runtest_setup(item):
    pathlib.Path(os.environ["{MARKER_VARIABLE}"]).write_text("ran", encoding="utf-8")
"""
PYPROJECT = """[tool.pytest.ini_options]
testpaths = ["tests"]
addopts = "-p no:cacheprovider"
markers = [
    "integration_test: slow integration tests",
    "stress: slow stress tests",
]
"""
APP_PYPROJECT = """[tool.pytest.ini_options]
testpaths = ["apps/sandbox-executor/tests"]
addopts = "-p no:cacheprovider"
markers = [
    "integration_test: slow integration tests",
    "stress: slow stress tests",
]
"""


def _write_executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _make_fake_bin(bin_dir: Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    python = sys.executable
    _write_executable(
        bin_dir / "task",
        f"""#!/bin/sh
if [ "$1" = "test" ]; then
    shift
    exec "{python}" -m pytest -m "not integration_test and not stress" "$@"
fi
exit 2
""",
    )
    _write_executable(
        bin_dir / "uv",
        f"""#!/bin/sh
if [ "$1" = "run" ]; then
    shift
    if [ "$1" = "pytest" ]; then
        shift
        exec "{python}" -m pytest "$@"
    fi
    if [ "$1" = "task" ]; then
        shift
        exec "{bin_dir / "task"}" "$@"
    fi
fi
exit 2
""",
    )


def _child_base_env(bin_dir: Path, marker: Path) -> dict[str, str]:
    venv_bin = Path(sys.executable).parent
    base = {name: value for name, value in build_turn_env().items() if not name.startswith(("PYTEST_", "COV_CORE_"))}
    base["PATH"] = os.pathsep.join((str(bin_dir), str(venv_bin), base.get("PATH", "")))
    base[MARKER_VARIABLE] = str(marker)
    return base


def _populate_test_groups(tests_root: Path) -> None:
    (tests_root / "group_a").mkdir(parents=True, exist_ok=True)
    (tests_root / "group_b").mkdir(parents=True, exist_ok=True)
    for number in range(1, GROUP_A_FILES + 1):
        (tests_root / "group_a" / f"test_f{number:02d}.py").write_text(
            "def test_one():\n    assert True\n", encoding="utf-8"
        )
    for number in range(GROUP_A_FILES + 1, TEST_FILES + 1):
        (tests_root / "group_b" / f"test_f{number:02d}.py").write_text(
            "def test_one():\n    assert True\n", encoding="utf-8"
        )


def _build_scratch_tree(tmp_path: Path) -> tuple[Path, Path, Path, dict[str, str]]:
    tree = tmp_path / "tree"
    _populate_test_groups(tree / "tests")
    (tree / "conftest.py").write_text(CONFTEST, encoding="utf-8")
    (tree / "pyproject.toml").write_text(PYPROJECT, encoding="utf-8")
    bin_dir = tmp_path / "bin"
    _make_fake_bin(bin_dir)
    plugin_dir = shutil.copytree(PLUGIN_SOURCE, tmp_path / "plugin")
    marker = tmp_path / "ran"
    base = _child_base_env(bin_dir, marker)
    env = targeted_turn_env(str(tree), base=base, targeted_command=TARGETED_CMD, plugin_dir=str(plugin_dir))
    assert env is not None
    return tree, marker, bin_dir, env


def _build_app_layout_tree(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    tree = tmp_path / "repo"
    _populate_test_groups(tree / "apps" / "sandbox-executor" / "tests")
    (tree / "conftest.py").write_text(CONFTEST, encoding="utf-8")
    (tree / "pyproject.toml").write_text(APP_PYPROJECT, encoding="utf-8")
    bin_dir = tmp_path / "bin"
    _make_fake_bin(bin_dir)
    plugin_dir = shutil.copytree(PLUGIN_SOURCE, tmp_path / "plugin")
    marker = tmp_path / "ran"
    base = _child_base_env(bin_dir, marker)
    env = targeted_turn_env(str(tree), base=base, targeted_command=TARGETED_CMD, plugin_dir=str(plugin_dir))
    assert env is not None
    return tree, marker, env


@pytest.mark.parametrize(
    "command",
    [
        "pytest",
        "uv run pytest",
        "uv run task test",
        "task test",
        "pytest tests",
        "pytest .",
        "pytest tests/group_a tests/group_b",
        "pytest tests/group_a/test_f01.py tests",
        "pytest -k 'not nonexistent_case'",
        "pytest -k 'not f01'",
        "pytest -m 'not integration_test and not stress'",
        "pytest -n 2 -m 'not integration_test and not stress'",
        "FOO=1 uv run pytest",
        "BAR=2 task test",
    ],
)
def test_targeted_guard_refuses_unscoped_runs_through_real_pytest(tmp_path: Path, command: str) -> None:
    tree, marker, _bin_dir, env = _build_scratch_tree(tmp_path)

    result = subprocess.run(
        ["/bin/sh", "-c", command],
        cwd=tree,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert TARGETED_CMD in output
    assert not marker.exists()


@pytest.mark.parametrize(
    ("subdir", "command"),
    [
        ("", "pytest apps/sandbox-executor/tests"),
        ("", "pytest apps/sandbox-executor"),
        ("", "pytest ."),
        ("", "pytest apps/sandbox-executor/tests/group_a apps/sandbox-executor/tests/group_b"),
        ("", "pytest apps/sandbox-executor/tests/group_a/test_f01.py apps/sandbox-executor/tests"),
        ("apps/sandbox-executor", "pytest tests"),
    ],
)
def test_targeted_guard_refuses_app_layout_wide_spellings_through_real_pytest(
    tmp_path: Path, subdir: str, command: str
) -> None:
    tree, marker, env = _build_app_layout_tree(tmp_path)
    cwd = tree / subdir if subdir else tree

    result = subprocess.run(
        ["/bin/sh", "-c", command],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert TARGETED_CMD in output
    assert not marker.exists()


def test_targeted_guard_runs_first_half_of_and_chain_and_refuses_full_suite(tmp_path: Path) -> None:
    tree, marker, _bin_dir, env = _build_scratch_tree(tmp_path)
    side_effect = tree / "side_effect"

    result = subprocess.run(
        ["/bin/sh", "-c", f"printf ok > {side_effect} && uv run task test"],
        cwd=tree,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert side_effect.read_text(encoding="utf-8") == "ok"
    assert TARGETED_CMD in output
    assert not marker.exists()


def test_targeted_guard_allows_twenty_four_or_more_named_files_and_markers(tmp_path: Path) -> None:
    tree, marker, _bin_dir, env = _build_scratch_tree(tmp_path)
    twenty_four_files = " ".join(f"tests/group_a/test_f{number:02d}.py" for number in range(1, GROUP_A_FILES + 1))

    result = subprocess.run(
        ["/bin/sh", "-c", f"uv run pytest -m 'not integration_test and not stress' {twenty_four_files}"],
        cwd=tree,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert marker.exists()


@pytest.mark.parametrize(
    "command",
    [
        "pytest tests/group_b",
        "pytest tests/group_a/test_f01.py::test_one",
        "pytest -k f01",
    ],
)
def test_targeted_guard_allows_narrower_dir_file_and_keyword(tmp_path: Path, command: str) -> None:
    tree, marker, _bin_dir, env = _build_scratch_tree(tmp_path)

    result = subprocess.run(
        ["/bin/sh", "-c", command],
        cwd=tree,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert marker.exists()


def test_full_mode_activates_no_guard_and_runs_full_suite(tmp_path: Path) -> None:
    tree, marker, bin_dir, _guarded_env = _build_scratch_tree(tmp_path)
    full_env = _child_base_env(bin_dir, marker)
    assert GUARD_VARIABLE not in full_env

    result = subprocess.run(
        ["/bin/sh", "-c", "uv run task test"],
        cwd=tree,
        env=full_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert marker.exists()


def test_executor_activates_targeted_guard_only_in_targeted_mode_and_keeps_run_all_tests_plan_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(review_scoped_guard, "GUARD_PLUGIN_DIR", str(PLUGIN_SOURCE))
    repo = tmp_path / "repo"
    (repo / "holon-config" / "prompts").mkdir(parents=True)
    (repo / "holon-config" / "prompts" / "executor.template.md").write_text(EXECUTOR_TEMPLATE, encoding="utf-8")
    plan_text = "# Plan\n\n## Step 1\n\nRun all tests\n"

    captured: list[tuple[str, dict[str, str] | None]] = []

    class _StopTurn(Exception):
        pass

    def fake_supervise(_build_cmd: Any, full_prompt: str, **kwargs: Any) -> Any:
        captured.append((full_prompt, kwargs.get("env")))
        raise _StopTurn()

    monkeypatch.setattr(executor_seams, "supervise_authoring_turn", fake_supervise)

    for targeted in (True, False):
        argv = ["executor.py", "I-1/P-1/_", "codex", "m"] + ([TARGETED_EXECUTE_TESTS_FLAG] if targeted else [])
        run = ExecutionRun(ExecutionArgs.from_argv(argv))
        run.repo_dir = str(repo)
        run.exec_id = "E-1"
        run.exec_seq = 1
        run.plan_data = {"plan_id": "P-1"}
        run.plan_content = plan_text
        run.intent_data = {"intent_id": "I-1"}
        run.runner = SimpleNamespace(uses_stdin=False)
        with pytest.raises(_StopTurn):
            run.run_turns()

    targeted_prompt, targeted_env = captured[0]
    full_prompt, full_env = captured[1]
    assert plan_text in targeted_prompt
    assert targeted_prompt.lower().count("full suite is not run") == 1
    assert targeted_env is not None
    payload = json.loads(targeted_env[GUARD_VARIABLE])
    assert payload == {"mode": TARGETED_MODE, "tree": str(repo), "command": DEFAULT_TARGETED_COMMAND}
    assert GUARD_PLUGIN in targeted_env["PYTEST_PLUGINS"]

    assert plan_text in full_prompt
    assert full_env is None


def test_conflict_resolver_activates_targeted_guard_only_in_targeted_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(review_scoped_guard, "GUARD_PLUGIN_DIR", str(PLUGIN_SOURCE))
    repo = tmp_path / "repo"
    (repo / "src" / "pkg").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src" / "pkg" / "alpha.py").write_text("X = 1\n", encoding="utf-8")
    (repo / "tests" / "test_alpha.py").write_text("from pkg.alpha import X\n", encoding="utf-8")

    recorded_envs: list[Any] = []

    class _FakeRunner:
        def build_command(self, _prompt: str, model: str) -> list[str]:
            return ["fake-agent", model]

    def fake_run_turn(_cmd: list[str], **kwargs: Any) -> Any:
        recorded_envs.append(kwargs.get("env"))
        return SimpleNamespace(returncode=0, stdout="", stderr="", breach=None)

    monkeypatch.setattr(conflict_resolver, "get_runner", lambda _name: _FakeRunner())
    monkeypatch.setattr(conflict_resolver, "run_turn", fake_run_turn)
    monkeypatch.setattr(conflict_resolver, "resolve_mechanical_paths", lambda _r, paths, _b: ((), paths))
    monkeypatch.setattr(
        conflict_resolver,
        "verify_resolution",
        lambda *_a: conflict_resolver_verify.Verdict(conflict_resolver_verify.RESOLVED),
    )

    for targeted in (True, False):
        req = ResolverInput(
            paths=("src/pkg/alpha.py",),
            merge_base="",
            ours_sha="HEAD",
            theirs_sha="MERGE_HEAD",
            target_ref="main",
            intent={"intent_id": "I-1"},
            plan_path="",
            tier="m",
            targeted_tests=targeted,
        )
        conflict_resolver.resolve(str(repo), req, "claude-agent", "m")

    targeted_env, full_env = recorded_envs
    assert targeted_env is not None
    payload = json.loads(targeted_env[GUARD_VARIABLE])
    assert payload["mode"] == TARGETED_MODE
    assert "tests/test_alpha.py" in payload["command"]
    assert full_env is None


def test_review_loop_resolver_turn_gets_targeted_guard_from_sys_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(review_scoped_guard, "GUARD_PLUGIN_DIR", str(PLUGIN_SOURCE))
    seen_envs: list[Any] = []

    def fake_spawn(request: turns.TurnRequest) -> Any:
        seen_envs.append(request.config.env)
        raise OSError("stop")

    monkeypatch.setattr(turns.turn_supervision, "_spawn_turn_process", fake_spawn)

    monkeypatch.setattr(sys, "argv", ["review_loop.py", "42", "codex", "m", "--targeted-review-tests"])
    turns.run_turn(["fake-agent"], cwd=str(tmp_path))

    monkeypatch.setattr(sys, "argv", ["executor.py", "I-1/P-1/_", "codex", "m", "--targeted-execute-tests"])
    turns.run_turn(["fake-agent"], cwd=str(tmp_path))

    monkeypatch.setattr(sys, "argv", ["review_loop.py", "42", "codex", "m"])
    turns.run_turn(["fake-agent"], cwd=str(tmp_path))

    assert seen_envs[0] is not None
    assert json.loads(seen_envs[0][GUARD_VARIABLE])["mode"] == TARGETED_MODE
    assert seen_envs[1] is not None
    assert json.loads(seen_envs[1][GUARD_VARIABLE])["mode"] == TARGETED_MODE
    assert seen_envs[2] is None


def test_executor_fix_turn_via_turns_run_turn_refuses_full_suite_pytest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree, marker, _bin_dir, _env = _build_scratch_tree(tmp_path)
    monkeypatch.setattr(review_scoped_guard, "GUARD_PLUGIN_DIR", str(PLUGIN_SOURCE))
    monkeypatch.setenv(MARKER_VARIABLE, str(marker))
    monkeypatch.setattr(sys, "argv", ["executor.py", "I-1/P-1/_", "codex", "m", "--targeted-execute-tests"])

    result = turns.run_turn([sys.executable, "-m", "pytest"], cwd=str(tree))

    assert result.returncode != 0
    assert DEFAULT_TARGETED_COMMAND in (result.stdout + result.stderr)
    assert not marker.exists()


def test_executor_turn_env_returns_none_in_full_mode_and_names_selected_tests_in_targeted_mode(
    tmp_path: Path,
) -> None:
    (tmp_path / "src" / "pkg").mkdir(parents=True)
    (tmp_path / "tests").mkdir(parents=True)
    (tmp_path / "src" / "pkg" / "alpha.py").write_text("X = 1\n", encoding="utf-8")
    (tmp_path / "tests" / "test_alpha.py").write_text("from pkg.alpha import X\n", encoding="utf-8")
    plan = "# Plan\n\n## Touch Set\n\n- `src/pkg/alpha.py`\n"

    assert executor_turn_env(str(tmp_path), plan, targeted_tests=False, base={}, plugin_dir=str(PLUGIN_SOURCE)) is None
    env = executor_turn_env(str(tmp_path), plan, targeted_tests=True, base={}, plugin_dir=str(PLUGIN_SOURCE))
    assert env is not None
    assert json.loads(env[GUARD_VARIABLE]) == {
        "mode": TARGETED_MODE,
        "tree": str(tmp_path),
        "command": "uv run pytest -m 'not integration_test and not stress' tests/test_alpha.py",
    }
