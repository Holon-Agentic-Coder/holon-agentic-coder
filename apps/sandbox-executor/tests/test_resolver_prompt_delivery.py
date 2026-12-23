from __future__ import annotations

import errno
import os
import stat
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.agent_runner import get_runner, runners
from sandbox_executor.entrypoint.resolver_prompt_delivery import ARGV_ENTRY_LIMIT_BYTES, delivered_prompt
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.turns import TurnResult, run_turn

ARGUMENT_LIST_TOO_LONG = os.strerror(errno.E2BIG)
OVERSIZED_PROMPT = "Resolve the conflict in `café.py`.\n" * 5000 + "END OF PROMPT"
STDIN_RUNNERS = {"pi", "claude", "codex", "opencode"}

every_runner = pytest.mark.parametrize("runner_name", sorted(runners))


@pytest.fixture
def prompt_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "system-tmp"
    directory.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(directory))
    return directory


@pytest.fixture
def worktree(tmp_path: Path) -> Path:
    directory = tmp_path / "worktree"
    directory.mkdir()
    return directory


@pytest.fixture
def stubbed_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOLON_SECRET_BUNDLE_PATH", "/nonexistent/holon_auth.json")
    monkeypatch.setenv("HOLON_AGENT_KEY", "dummy")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy")


def _prompt_files(prompt_dir: Path) -> list[Path]:
    return sorted(prompt_dir.glob("resolver_prompt-*"))


def _route_naming_runner() -> Any:
    return SimpleNamespace(
        uses_stdin=True,
        build_cmd=lambda model, prompt_file, _intent_file, _prompt: ["by-file", model, prompt_file],
        build_command=lambda prompt, model: ["by-argv", model, prompt],
    )


def _refuse_to_start(*_args: Any, **_kwargs: Any) -> None:
    raise OSError(errno.E2BIG, ARGUMENT_LIST_TOO_LONG, "agent")


def _refused_turn() -> TurnResult:
    return run_turn(["agent", "prompt"], popen_factory=_refuse_to_start)


def test_a_refused_start_records_the_operating_system_error() -> None:
    result = _refused_turn()

    assert result.returncode == 127
    assert result.stderr.startswith("Failed to start agent: ")
    assert result.start_error == ARGUMENT_LIST_TOO_LONG


def test_a_start_error_without_an_errno_keeps_the_exception_text() -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("no process slots")

    assert run_turn(["agent"], popen_factory=refuse).start_error == "no process slots"


def test_a_missing_command_records_a_start_error(tmp_path: Path) -> None:
    result = run_turn([str(tmp_path / "no-such-agent")])

    assert result.returncode == 127
    assert result.start_error == os.strerror(errno.ENOENT)


def test_a_started_process_that_fails_has_no_start_error() -> None:
    result = run_turn([sys.executable, "-c", "raise SystemExit(3)"], poll_interval=0.01)

    assert result.returncode == 3
    assert result.start_error is None


@every_runner
def test_an_oversized_prompt_stays_off_argv(runner_name: str, prompt_dir: Path, stubbed_credentials: None) -> None:
    with delivered_prompt(get_runner(runner_name), "model", OVERSIZED_PROMPT) as delivery:
        assert delivery is not None
        assert max(len(os.fsencode(entry)) + 1 for entry in delivery.cmd) < ARGV_ENTRY_LIMIT_BYTES


@every_runner
def test_the_prompt_file_is_private_and_lives_as_long_as_the_context(
    runner_name: str, prompt_dir: Path, worktree: Path, stubbed_credentials: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(worktree)
    with delivered_prompt(get_runner(runner_name), "model", OVERSIZED_PROMPT):
        (prompt_file,) = _prompt_files(prompt_dir)
        assert prompt_file.read_text(encoding="utf-8") == OVERSIZED_PROMPT
        assert stat.S_IMODE(prompt_file.stat().st_mode) == 0o600
        assert list(worktree.iterdir()) == []

    assert _prompt_files(prompt_dir) == []


@every_runner
def test_the_prompt_file_is_removed_when_the_turn_raises(
    runner_name: str, prompt_dir: Path, stubbed_credentials: None
) -> None:
    with (
        pytest.raises(RuntimeError, match="turn crashed"),
        delivered_prompt(get_runner(runner_name), "model", OVERSIZED_PROMPT),
    ):
        assert len(_prompt_files(prompt_dir)) == 1
        raise RuntimeError("turn crashed")

    assert _prompt_files(prompt_dir) == []


@every_runner
def test_the_prompt_file_reaches_the_agent_by_its_own_route(
    runner_name: str, prompt_dir: Path, stubbed_credentials: None
) -> None:
    with delivered_prompt(get_runner(runner_name), "model", OVERSIZED_PROMPT) as delivery:
        assert delivery is not None
        (prompt_file,) = _prompt_files(prompt_dir)
        file_references = [entry for entry in delivery.cmd if entry.startswith("@")]
        if runner_name in STDIN_RUNNERS:
            assert delivery.run_turn_kwargs == {"stdin_file": str(prompt_file)}
            assert file_references == []
        else:
            assert delivery.run_turn_kwargs == {}
            assert file_references == [f"@{prompt_file}"]


@pytest.mark.parametrize(
    ("prompt", "route"),
    [
        ("x" * (ARGV_ENTRY_LIMIT_BYTES - 1), "by-argv"),
        ("x" * ARGV_ENTRY_LIMIT_BYTES, "by-file"),
        ("é" * (ARGV_ENTRY_LIMIT_BYTES // 2), "by-file"),
    ],
    ids=["one-byte-under", "at-the-limit", "multi-byte"],
)
def test_the_route_depends_on_the_encoded_size(prompt: str, route: str, prompt_dir: Path) -> None:
    with delivered_prompt(_route_naming_runner(), "model", prompt) as delivery:
        assert delivery is not None
        assert delivery.cmd[0] == route


@every_runner
def test_a_small_prompt_keeps_the_command_of_the_runner(runner_name: str, prompt_dir: Path) -> None:
    runner = get_runner(runner_name)
    with delivered_prompt(runner, "model", "small prompt") as delivery:
        assert delivery is not None
        assert delivery.cmd == runner.build_command("small prompt", "model")
        assert delivery.run_turn_kwargs == {}
        assert _prompt_files(prompt_dir) == []


@pytest.mark.parametrize("prompt", ["small prompt", OVERSIZED_PROMPT], ids=["small", "oversized"])
def test_a_runner_with_only_compose_cmd_keeps_its_command(prompt: str, prompt_dir: Path) -> None:
    runner: Any = SimpleNamespace(compose_cmd=lambda model, text: ["composed", model, text])
    with delivered_prompt(runner, "model", prompt) as delivery:
        assert delivery is not None
        assert delivery.cmd == ["composed", "model", prompt]
        assert delivery.run_turn_kwargs == {}
        assert _prompt_files(prompt_dir) == []


@pytest.mark.parametrize("prompt", ["small prompt", OVERSIZED_PROMPT], ids=["small", "oversized"])
def test_a_runner_that_builds_no_command_yields_nothing(prompt: str) -> None:
    runner: Any = SimpleNamespace()
    with delivered_prompt(runner, "model", prompt) as delivery:
        assert delivery is None


def test_missing_credentials_refuse_an_oversized_prompt_and_leave_no_file(
    prompt_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOLON_SECRET_BUNDLE_PATH", "/nonexistent/holon_auth.json")
    with pytest.raises(CliRefusal), delivered_prompt(get_runner("codex"), "model", OVERSIZED_PROMPT):
        pytest.fail("the turn must not start without credentials")

    assert _prompt_files(prompt_dir) == []
