from __future__ import annotations

import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.ci_timing_shards import UBUNTU_SHARDS
from tests import serial_order_isolation
from tests.hermetic_fixtures import UNIT_MARKER_EXPRESSION
from tests.test_ci_bookkeeping_wiring import GUARD, steps_of

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = PACKAGE_ROOT.parents[1]
TEST_UNIT_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "test-unit.yml"
_COLLECTED_TEST_RE = re.compile(r"test_order\.py::(test_[a-z])\s+PASSED")


def _child_pytest_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key != serial_order_isolation.RANDOM_SEED_ENV_VAR}
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{PACKAGE_ROOT}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else str(PACKAGE_ROOT)
    if extra:
        env.update(extra)
    return env


def _run_child_pytest(
    tmp_path: Path, test_file: str, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-v", "-o", "addopts=", "-p", "no:cacheprovider", test_file],
        cwd=tmp_path,
        env=_child_pytest_env(extra_env),
        capture_output=True,
        text=True,
        check=False,
    )


def _write_child_conftest(tmp_path: Path) -> None:
    (tmp_path / "conftest.py").write_text(
        "\n".join(
            [
                "from collections.abc import Iterator",
                "import pytest",
                "from tests import serial_order_isolation",
                "",
                "def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:",
                "    serial_order_isolation.shuffle_collected_items(config, items)",
                "",
                "@pytest.fixture(autouse=True)",
                "def _00_serial_state_isolation() -> Iterator[None]:",
                "    yield from serial_order_isolation.isolate_serial_state()",
                "",
            ]
        ),
        encoding="utf-8",
    )


def test_parse_random_seed_handles_unset_blank_integer_and_string() -> None:
    assert serial_order_isolation.parse_random_seed(None) is None
    assert serial_order_isolation.parse_random_seed("") is None
    assert serial_order_isolation.parse_random_seed("   ") is None
    assert serial_order_isolation.parse_random_seed("42") == 42
    assert serial_order_isolation.parse_random_seed("seed-alpha") == "seed-alpha"


def test_restore_shared_state_reverts_env_cwd_git_config_and_attributes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_config = tmp_path / "gitconfig"
    git_config.write_text("[user]\n\tname = Original\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(git_config))
    sub_dir = tmp_path / "nested"
    sub_dir.mkdir()
    holder = SimpleNamespace(value="initial")
    tracked = ((holder, "value"), (holder, "added"))

    before = serial_order_isolation.capture_shared_state(tracked)
    try:
        os.environ["SERIAL_ORDER_TEST_LEAK"] = "leaked"
        os.chdir(sub_dir)
        git_config.write_text("[user]\n\tname = Mutated\n", encoding="utf-8")
        holder.value = "mutated"
        holder.added = "extra"

        after = serial_order_isolation.capture_shared_state(tracked)
        leaks = serial_order_isolation.find_state_leaks(before, after)
        assert any("cwd changed" in item for item in leaks)
        assert "env added: SERIAL_ORDER_TEST_LEAK" in leaks
        assert any("git config modified" in item for item in leaks)
        assert "attribute modified: SimpleNamespace.value" in leaks
        assert "attribute modified: SimpleNamespace.added" in leaks
    finally:
        serial_order_isolation.restore_shared_state(before)

    restored = serial_order_isolation.capture_shared_state(tracked)
    assert serial_order_isolation.find_state_leaks(before, restored) == []
    assert "SERIAL_ORDER_TEST_LEAK" not in os.environ
    assert os.getcwd() == before.cwd
    assert git_config.read_text(encoding="utf-8") == "[user]\n\tname = Original\n"
    assert holder.value == "initial"
    assert not hasattr(holder, "added")


def test_monkeypatch_mutations_do_not_trigger_state_leak_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SERIAL_ORDER_MONKEYPATCHED", "clean")
    monkeypatch.chdir(tmp_path)
    assert os.environ["SERIAL_ORDER_MONKEYPATCHED"] == "clean"
    assert Path(os.getcwd()) == tmp_path


def test_isolate_serial_state_restores_deleted_cwd_and_env(tmp_path: Path) -> None:
    original_cwd = os.getcwd()
    ephemeral_dir = tmp_path / "ephemeral_cwd"
    ephemeral_dir.mkdir()

    gen = serial_order_isolation.isolate_serial_state()
    next(gen)
    os.chdir(ephemeral_dir)
    ephemeral_dir.rmdir()
    os.environ["SERIAL_ORDER_DELETED_CWD_LEAK"] = "leaked"

    with pytest.raises(pytest.fail.Exception, match=r"cwd changed.*SERIAL_ORDER_DELETED_CWD_LEAK"):
        next(gen)

    assert os.getcwd() == original_cwd
    assert "SERIAL_ORDER_DELETED_CWD_LEAK" not in os.environ


def test_child_pytest_respects_random_seed_and_detects_state_leak(tmp_path: Path) -> None:
    _write_child_conftest(tmp_path)
    (tmp_path / "test_leak.py").write_text(
        "\n".join(
            [
                "import os",
                "",
                "def test_01_leaks_env() -> None:",
                "    os.environ['LEAKED_BY_TEST_01'] = 'yes'",
                "",
                "def test_02_sees_clean_env() -> None:",
                "    assert 'LEAKED_BY_TEST_01' not in os.environ",
                "",
            ]
        ),
        encoding="utf-8",
    )
    leak_result = _run_child_pytest(tmp_path, "test_leak.py")
    assert leak_result.returncode != 0
    assert "Test leaked shared state: env added: LEAKED_BY_TEST_01" in leak_result.stdout
    assert "test_leak.py::test_02_sees_clean_env PASSED" in leak_result.stdout

    test_names = [f"test_{letter}" for letter in "abcdefgh"]
    (tmp_path / "test_order.py").write_text(
        "\n".join(f"def {name}() -> None:\n    assert True\n" for name in test_names),
        encoding="utf-8",
    )
    default_run = _run_child_pytest(tmp_path, "test_order.py")
    assert default_run.returncode == 0
    default_order = _COLLECTED_TEST_RE.findall(default_run.stdout)
    assert default_order == test_names

    seed_a_first = _run_child_pytest(tmp_path, "test_order.py", {serial_order_isolation.RANDOM_SEED_ENV_VAR: "12345"})
    seed_a_second = _run_child_pytest(tmp_path, "test_order.py", {serial_order_isolation.RANDOM_SEED_ENV_VAR: "12345"})
    seed_b = _run_child_pytest(tmp_path, "test_order.py", {serial_order_isolation.RANDOM_SEED_ENV_VAR: "99999"})
    assert seed_a_first.returncode == 0
    assert seed_a_second.returncode == 0
    assert seed_b.returncode == 0

    order_a_first = _COLLECTED_TEST_RE.findall(seed_a_first.stdout)
    order_a_second = _COLLECTED_TEST_RE.findall(seed_a_second.stdout)
    order_b = _COLLECTED_TEST_RE.findall(seed_b.stdout)
    assert order_a_first == order_a_second
    assert sorted(order_a_first) == test_names
    assert order_a_first != default_order
    assert order_b != order_a_first


def test_unit_workflow_wires_scheduled_serial_random_order_step() -> None:
    step_name = "Run serial random-order unit tests (schedule)"
    step = {step.name: step for step in steps_of(TEST_UNIT_WORKFLOW.name, "unit-shard")}[step_name]
    commands = [line for line in step.text.splitlines() if "uv run pytest" in line]

    assert TEST_UNIT_WORKFLOW.read_text(encoding="utf-8").count(f"- name: {step_name}\n") == 1
    assert step.condition == GUARD
    assert "          SHARD: ${{ matrix.shard }}\n" in step.text
    assert len(commands) == 1
    assert commands[0].strip().startswith('HOLON_PYTEST_RANDOM_SEED="$RANDOM_SEED" uv run pytest ')
    assert commands[0].endswith(f' -m "{UNIT_MARKER_EXPRESSION}"')
    assert "unit-shard-files" not in step.text
    assert " -n " not in step.text


@pytest.mark.parametrize(("event_name", "shards"), [("schedule", [1]), ("pull_request", []), ("push", [])])
def test_only_one_scheduled_shard_runs_the_serial_random_order_suite(
    tmp_path: Path, event_name: str, shards: list[int]
) -> None:
    step = next(s for s in steps_of(TEST_UNIT_WORKFLOW.name, "unit-shard") if "serial random-order" in s.name)
    script = textwrap.dedent(step.text.partition("        run: |\n")[2])
    fake_uv = tmp_path / "uv"
    fake_uv.write_text('#!/bin/sh\necho "uv $HOLON_PYTEST_RANDOM_SEED"\n', encoding="utf-8")
    fake_uv.chmod(0o755)
    started = []
    for shard in range(1, UBUNTU_SHARDS + 1):
        env = {
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "EVENT_NAME": event_name,
            "SHARD": str(shard),
            "RANDOM_SEED": "42",
        }
        result = subprocess.run(["bash", "-e", "-c", script], env=env, capture_output=True, text=True, check=True)
        started += [shard] * result.stdout.splitlines().count("uv 42")

    assert started == shards
