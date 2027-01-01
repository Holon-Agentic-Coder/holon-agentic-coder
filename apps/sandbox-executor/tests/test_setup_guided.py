from __future__ import annotations

import logging
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from sandbox_executor import claude_keychain, config_env, github_token
from sandbox_executor.agent_defaults import DEFAULT_MODELS, HARNESS_MARKERS
from sandbox_executor.config_env_parse import parse_env_text
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.runners import RUNNER_SPECS
from sandbox_executor.setup_guided import SetupIO, run_guided_setup

GENERIC_RUNNER = "codex"
GENERIC_MODEL = DEFAULT_MODELS[GENERIC_RUNNER]
OAUTH_RUNNER = next(runner for runner, spec in RUNNER_SPECS.items() if not spec.accepts_generic_agent_key)
OAUTH_MODEL = DEFAULT_MODELS[OAUTH_RUNNER]


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(work)
    monkeypatch.setattr(config_env, "user_env_path", lambda: home / ".holon" / ".env")

    def _project_env_in_tmp(start: str | os.PathLike[str]) -> Path | None:
        resolved = Path(start).resolve()
        for directory in (resolved, *resolved.parents):
            if directory == tmp_path.parent:
                break
            if (directory / ".git").exists():
                return directory / ".env"
        return None

    monkeypatch.setattr(config_env, "project_env_path", _project_env_in_tmp)
    monkeypatch.setattr(
        claude_keychain,
        "lookup_token",
        lambda: claude_keychain.KeychainLookup(claude_keychain.LookupStatus.MISSING),
    )
    for name in (
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "HOLON_AGENT",
        "HOLON_MODEL",
        "HOLON_AGENT_KEY",
        "HOLON_AGENT_OAUTH_TOKEN",
        "HOLON_LOCAL_LLM",
        "HOLON_CODEX_OSS",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    for _runner, marker, kind in HARNESS_MARKERS:
        if kind == "exact":
            monkeypatch.delenv(marker, raising=False)
    return home


def _no_gh(argv: list[str]) -> subprocess.CompletedProcess[str]:
    result = subprocess.CompletedProcess(argv, 1, stdout="", stderr="")
    return result


def _install_stand_in_gh(tmp_path: Path, token: str) -> Path:
    bin_dir = tmp_path / "gh-bin"
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / "gh"
    script.write_text(
        f"#!{sys.executable} -IS\n"
        "import sys\n"
        "if sys.argv[1:] == ['auth', 'token']:\n"
        f"    print({token!r})\n"
        "    sys.exit(0)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return bin_dir


def test_non_interactive_lists_every_missing_item_when_runner_missing(isolated_home: Path) -> None:
    io = SetupIO(is_interactive=lambda: False, run_gh_lookup=_no_gh, which=lambda _name: None)

    with pytest.raises(CliRefusal) as exc_info:
        run_guided_setup(environ={}, io=io, cwd=str(isolated_home))

    msg = exc_info.value.message
    assert "gh auth login -h github.com -s workflow" in msg
    assert "GITHUB_TOKEN" in msg
    assert "--agent" in msg
    assert "HOLON_AGENT" in msg
    assert "--all" in msg
    assert not (isolated_home / ".holon" / ".env").exists()


def test_non_interactive_lists_all_missing_items_for_generic_runner(isolated_home: Path) -> None:
    io = SetupIO(is_interactive=lambda: False, run_gh_lookup=_no_gh, which=lambda _name: None)

    with pytest.raises(CliRefusal) as exc_info:
        run_guided_setup(explicit_agent=GENERIC_RUNNER, environ={}, io=io, cwd=str(isolated_home))

    msg = exc_info.value.message
    assert "gh auth login -h github.com -s workflow" in msg
    assert "GITHUB_TOKEN" in msg
    assert "HOLON_MODEL" in msg
    assert f"holon models --agent {GENERIC_RUNNER}" in msg
    assert "HOLON_AGENT_KEY" in msg
    assert not (isolated_home / ".holon" / ".env").exists()


def test_non_interactive_lists_keychain_and_oauth_for_non_generic_runner(isolated_home: Path) -> None:
    io = SetupIO(is_interactive=lambda: False, run_gh_lookup=_no_gh, which=lambda _name: None)

    with pytest.raises(CliRefusal) as exc_info:
        run_guided_setup(explicit_agent=OAUTH_RUNNER, environ={}, io=io, cwd=str(isolated_home))

    msg = exc_info.value.message
    assert claude_keychain.secret_store().store_command in msg
    assert "HOLON_AGENT_OAUTH_TOKEN" in msg
    assert "HOLON_AGENT_KEY" not in msg
    assert not (isolated_home / ".holon" / ".env").exists()


def test_interactive_prompts_only_for_missing_items_and_uses_read_secret_for_secrets(
    isolated_home: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    gh_secret = "ghp_super_secret_token_123"
    agent_secret = "sk_super_secret_agent_456"
    line_prompts: list[str] = []
    secret_prompts: list[str] = []
    line_answers = iter([GENERIC_RUNNER, ""])
    secret_answers = iter([gh_secret, agent_secret])

    def fake_line(prompt: str) -> str:
        line_prompts.append(prompt)
        return next(line_answers)

    def fake_secret(prompt: str) -> str:
        secret_prompts.append(prompt)
        return next(secret_answers)

    env: dict[str, str] = {}
    io = SetupIO(
        is_interactive=lambda: True,
        read_line=fake_line,
        read_secret=fake_secret,
        run_gh_lookup=_no_gh,
        which=lambda _name: None,
    )

    written = run_guided_setup(environ=env, io=io, cwd=str(isolated_home))

    env_file = isolated_home / ".holon" / ".env"
    assert written == env_file
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert all("TOKEN" not in p and "KEY" not in p for p in line_prompts)
    assert len(secret_prompts) == 2
    parsed = parse_env_text(env_file.read_text(encoding="utf-8"), str(env_file))
    assert parsed.values == {
        "GITHUB_TOKEN": gh_secret,
        "HOLON_AGENT": GENERIC_RUNNER,
        "HOLON_MODEL": GENERIC_MODEL,
        "HOLON_AGENT_KEY": agent_secret,
    }
    assert env["HOLON_AGENT"] == GENERIC_RUNNER
    captured = capsys.readouterr()
    for secret in (gh_secret, agent_secret):
        assert secret not in captured.out
        assert secret not in captured.err
        assert secret not in caplog.text


def test_interactive_offers_gh_auth_login_and_skips_github_token_when_gh_succeeds(isolated_home: Path) -> None:
    logged_in = False

    def fake_gh_lookup(argv: list[str]) -> subprocess.CompletedProcess[str]:
        if logged_in:
            return subprocess.CompletedProcess(argv, 0, stdout="gho_from_cli\n", stderr="")
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="")

    def fake_gh_login() -> subprocess.CompletedProcess[str]:
        nonlocal logged_in
        logged_in = True
        return subprocess.CompletedProcess(["gh"], 0, stdout="", stderr="")

    io = SetupIO(
        is_interactive=lambda: True,
        read_line=lambda _prompt: "y",
        read_secret=lambda _prompt: pytest.fail("read_secret must not be called when gh login succeeds"),
        run_gh_lookup=fake_gh_lookup,
        run_gh_login=fake_gh_login,
        which=lambda name: "/usr/bin/gh" if name == "gh" else None,
    )
    env = {"HOLON_AGENT": GENERIC_RUNNER, "HOLON_MODEL": GENERIC_MODEL, "HOLON_AGENT_KEY": "already-set"}

    written = run_guided_setup(environ=env, io=io, cwd=str(isolated_home))

    assert logged_in is True
    assert written is None
    assert not (isolated_home / ".holon" / ".env").exists()


def test_stand_in_gh_binary_satisfies_github_auth_without_prompting(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = _install_stand_in_gh(tmp_path, "gho_stand_in_token")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(github_token, "_run_gh", github_token.GhCli(10.0))
    io = SetupIO(
        is_interactive=lambda: True,
        read_line=lambda _prompt: pytest.fail("should not prompt"),
        read_secret=lambda _prompt: pytest.fail("should not prompt"),
    )
    env = {"HOLON_AGENT": GENERIC_RUNNER, "HOLON_MODEL": GENERIC_MODEL, "HOLON_AGENT_KEY": "already-set"}

    written = run_guided_setup(environ=env, io=io, cwd=str(isolated_home))

    assert written is None
    assert not (isolated_home / ".holon" / ".env").exists()


def test_oauth_runner_stores_in_keychain_when_available_without_writing_env(isolated_home: Path) -> None:
    stored_tokens: list[str] = []
    oauth_secret = "oauth-secret-for-keychain"
    io = SetupIO(
        is_interactive=lambda: True,
        read_line=lambda _prompt: pytest.fail("should not call read_line"),
        read_secret=lambda _prompt: oauth_secret,
        run_gh_lookup=_no_gh,
        which=lambda _name: None,
        store_keychain_token=lambda tok: stored_tokens.append(tok) or True,
    )
    env = {"GITHUB_TOKEN": "ghp_existing", "HOLON_AGENT": OAUTH_RUNNER, "HOLON_MODEL": OAUTH_MODEL}

    written = run_guided_setup(environ=env, io=io, cwd=str(isolated_home))

    assert stored_tokens == [oauth_secret]
    assert written is None
    assert not (isolated_home / ".holon" / ".env").exists()


def test_oauth_runner_falls_back_to_holon_agent_oauth_token_when_keychain_unavailable(
    isolated_home: Path,
) -> None:
    oauth_secret = "oauth-secret-for-env-file"
    io = SetupIO(
        is_interactive=lambda: True,
        read_line=lambda _prompt: pytest.fail("should not call read_line"),
        read_secret=lambda _prompt: oauth_secret,
        run_gh_lookup=_no_gh,
        which=lambda _name: None,
        store_keychain_token=lambda _tok: False,
    )
    env = {"GITHUB_TOKEN": "ghp_existing", "HOLON_AGENT": OAUTH_RUNNER, "HOLON_MODEL": OAUTH_MODEL}

    written = run_guided_setup(environ=env, io=io, cwd=str(isolated_home))

    env_file = isolated_home / ".holon" / ".env"
    assert written == env_file
    parsed = parse_env_text(env_file.read_text(encoding="utf-8"), str(env_file))
    assert parsed.values == {"HOLON_AGENT_OAUTH_TOKEN": oauth_secret}
    assert "ANTHROPIC_API_KEY" not in parsed.values
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in parsed.values


def test_multi_layer_user_and_project_env_are_detected_and_not_reprompted(tmp_path: Path, isolated_home: Path) -> None:
    user_env = isolated_home / ".holon" / ".env"
    user_env.parent.mkdir(mode=0o700)
    user_env.write_text("GITHUB_TOKEN=ghp_user\nHOLON_AGENT_KEY=sk_user\n", encoding="utf-8")
    os.chmod(user_env, 0o600)
    before_bytes = user_env.read_bytes()
    before_mtime_ns = user_env.stat().st_mtime_ns

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".env").write_text(f"HOLON_AGENT={GENERIC_RUNNER}\nHOLON_MODEL={GENERIC_MODEL}\n", encoding="utf-8")

    io = SetupIO(
        is_interactive=lambda: True,
        read_line=lambda _prompt: pytest.fail("should not prompt"),
        read_secret=lambda _prompt: pytest.fail("should not prompt"),
        run_gh_lookup=_no_gh,
        which=lambda _name: None,
    )

    written = run_guided_setup(environ={}, io=io, cwd=str(repo))

    assert written is None
    assert user_env.read_bytes() == before_bytes
    assert user_env.stat().st_mtime_ns == before_mtime_ns


def test_keychain_and_session_and_oss_mode_satisfy_runner_credential(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    io = SetupIO(
        is_interactive=lambda: False,
        run_gh_lookup=_no_gh,
        which=lambda _name: None,
    )
    monkeypatch.setattr(
        claude_keychain,
        "lookup_token",
        lambda: claude_keychain.KeychainLookup(claude_keychain.LookupStatus.FOUND, "keychain-tok"),
    )
    assert (
        run_guided_setup(
            environ={"GITHUB_TOKEN": "ghp_x", "HOLON_AGENT": OAUTH_RUNNER, "HOLON_MODEL": OAUTH_MODEL},
            io=io,
            cwd=str(isolated_home),
        )
        is None
    )

    monkeypatch.setenv("HOLON_AGENT_OSS_MODE", "1")
    assert (
        run_guided_setup(
            environ={"GITHUB_TOKEN": "ghp_x", "HOLON_AGENT": GENERIC_RUNNER, "HOLON_MODEL": GENERIC_MODEL},
            io=io,
            cwd=str(isolated_home),
        )
        is None
    )
    monkeypatch.delenv("HOLON_AGENT_OSS_MODE")

    (isolated_home / ".codex").mkdir()
    assert (
        run_guided_setup(
            environ={"GITHUB_TOKEN": "ghp_x", "HOLON_AGENT": GENERIC_RUNNER, "HOLON_MODEL": GENERIC_MODEL},
            io=io,
            cwd=str(isolated_home),
        )
        is None
    )


def test_bare_harness_marker_is_not_treated_as_runner_credential(isolated_home: Path) -> None:
    marker_runner, marker_name, _kind = next(
        (r, m, k) for r, m, k in HARNESS_MARKERS if k == "exact" and r in RUNNER_SPECS
    )
    io = SetupIO(is_interactive=lambda: False, run_gh_lookup=_no_gh, which=lambda _name: None)
    env = {
        "GITHUB_TOKEN": "ghp_ok",
        "HOLON_MODEL": DEFAULT_MODELS[marker_runner],
        marker_name: "1",
    }

    with pytest.raises(CliRefusal) as exc_info:
        run_guided_setup(environ=env, io=io, cwd=str(isolated_home))

    assert f"Runner credential for {marker_runner}" in exc_info.value.message


@pytest.mark.parametrize("interrupt", [EOFError(), KeyboardInterrupt()])
def test_cancel_during_secret_prompt_aborts_without_writing_or_leaking(
    isolated_home: Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    interrupt: BaseException,
) -> None:
    caplog.set_level(logging.DEBUG)
    first_secret = "ghp_partial_secret_must_not_persist"
    calls = 0

    def secret_prompt(_prompt: str) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            return first_secret
        raise interrupt

    io = SetupIO(
        is_interactive=lambda: True,
        read_line=lambda _prompt: GENERIC_MODEL,
        read_secret=secret_prompt,
        run_gh_lookup=_no_gh,
        which=lambda _name: None,
    )
    env: dict[str, str] = {}

    with pytest.raises(CliRefusal) as exc_info:
        run_guided_setup(explicit_agent=GENERIC_RUNNER, environ=env, io=io, cwd=str(isolated_home))

    assert "cancelled" in exc_info.value.message.lower()
    assert not (isolated_home / ".holon" / ".env").exists()
    assert env == {}
    captured = capsys.readouterr()
    assert first_secret not in captured.out
    assert first_secret not in captured.err
    assert first_secret not in exc_info.value.message
    assert first_secret not in caplog.text


def test_rejected_secret_value_does_not_leak_or_write(
    isolated_home: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    bad_secret = """bad 'single' and "double" secret"""
    io = SetupIO(
        is_interactive=lambda: True,
        read_line=lambda _prompt: pytest.fail("should not call read_line"),
        read_secret=lambda _prompt: bad_secret,
        run_gh_lookup=_no_gh,
        which=lambda _name: None,
    )
    env = {"GITHUB_TOKEN": "ghp_ok", "HOLON_AGENT": GENERIC_RUNNER, "HOLON_MODEL": GENERIC_MODEL}

    with pytest.raises(CliRefusal) as exc_info:
        run_guided_setup(environ=env, io=io, cwd=str(isolated_home))

    assert not (isolated_home / ".holon" / ".env").exists()
    assert "HOLON_AGENT_KEY" not in env
    captured = capsys.readouterr()
    assert bad_secret not in captured.out
    assert bad_secret not in captured.err
    assert bad_secret not in exc_info.value.message
    assert bad_secret not in caplog.text
