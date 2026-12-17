from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
from pathlib import Path

import pytest
from sandbox_executor import cli, flow_authorisation
from sandbox_executor.cli import build_parser, main
from sandbox_executor.flow import FlowContext
from sandbox_executor.launcher import container_env

pytestmark = pytest.mark.usefixtures("feature_worktree_cwd")

TOKEN = "maintainer-token-value-not-in-any-output"
LOGGER_NAME = "sandbox_executor.flow_authorisation"
AUTH_VAR = flow_authorisation.MAINTAINER_AUTH_ENV_VAR
AUTH_FILE_VAR = flow_authorisation.MAINTAINER_AUTH_FILE_ENV_VAR

GATED_AGENT = flow_authorisation.GATED_AGENT_OPTION
GATED_SKIP = flow_authorisation.GATED_SKIP_PREFLIGHT_OPTION
GATED_OVERLAP = flow_authorisation.GATED_ALLOW_OVERLAP_OPTION


def _args(agent: str | None = None, skip_preflight: bool = False, allow_overlap: bool = False) -> argparse.Namespace:
    return argparse.Namespace(agent=agent, skip_preflight=skip_preflight, allow_overlap=allow_overlap)


def _token_file(tmp_path: Path, content: str = f"{TOKEN}\n") -> Path:
    path = tmp_path / "maintainer_auth"
    path.write_text(content, encoding="utf-8")
    return path


def _decide(
    tmp_path: Path, args: argparse.Namespace, environ: dict[str, str], content: str = f"{TOKEN}\n"
) -> flow_authorisation.AuthorisationDecision:
    return flow_authorisation.authorise_flow_run(args, environ, _token_file(tmp_path, content))


def test_default_runner_needs_no_authorisation(tmp_path: Path) -> None:
    decision = flow_authorisation.authorise_flow_run(_args(), {}, tmp_path / "absent-token-file")
    assert decision.authorised
    assert decision.allowed_options == () and decision.refused_options == ()


def test_flag_equal_to_resolved_default_is_not_gated(tmp_path: Path) -> None:
    decision = flow_authorisation.authorise_flow_run(
        _args(agent="antigravity"), {"HOLON_AGENT": "antigravity-agent"}, tmp_path / "absent-token-file"
    )
    assert decision.authorised and decision.allowed_options == ()


def test_flag_alias_case_normalises_against_the_default(tmp_path: Path) -> None:
    decision = flow_authorisation.authorise_flow_run(
        _args(agent="ANTIGRAVITY-AGENT"), {"HOLON_AGENT": "antigravity"}, tmp_path / "absent-token-file"
    )
    assert decision.authorised and decision.allowed_options == ()


def test_non_default_runner_is_refused_without_a_token(tmp_path: Path) -> None:
    decision = flow_authorisation.authorise_flow_run(
        _args(agent="claude-agent"), {"HOLON_AGENT": "antigravity-agent"}, tmp_path / "absent-token-file"
    )
    assert not decision.authorised and decision.refused_options == (GATED_AGENT,)


def test_non_default_runner_is_allowed_with_a_matching_token(tmp_path: Path) -> None:
    decision = _decide(tmp_path, _args(agent="claude-agent"), {"HOLON_AGENT": "antigravity-agent", AUTH_VAR: TOKEN})
    assert decision.authorised and decision.allowed_options == (GATED_AGENT,)


def test_unresolvable_default_makes_the_flag_the_only_source(tmp_path: Path) -> None:
    decision = flow_authorisation.authorise_flow_run(_args(agent="claude-agent"), {}, tmp_path / "absent-token-file")
    assert decision.authorised and decision.allowed_options == ()


def test_unmapped_default_env_treated_as_no_default(tmp_path: Path) -> None:
    decision = flow_authorisation.authorise_flow_run(
        _args(agent="claude-agent"), {"HOLON_AGENT": "no-such-runner"}, tmp_path / "absent-token-file"
    )
    assert decision.authorised


@pytest.mark.parametrize("flag", [GATED_SKIP, GATED_OVERLAP])
def test_each_flag_is_refused_without_a_token(tmp_path: Path, flag: str) -> None:
    args = _args(skip_preflight=flag == GATED_SKIP, allow_overlap=flag == GATED_OVERLAP)
    decision = flow_authorisation.authorise_flow_run(args, {}, tmp_path / "absent-token-file")
    assert not decision.authorised and decision.refused_options == (flag,)


@pytest.mark.parametrize("flag", [GATED_SKIP, GATED_OVERLAP])
def test_each_flag_is_allowed_with_a_matching_token(tmp_path: Path, flag: str) -> None:
    args = _args(skip_preflight=flag == GATED_SKIP, allow_overlap=flag == GATED_OVERLAP)
    decision = _decide(tmp_path, args, {AUTH_VAR: TOKEN})
    assert decision.authorised and decision.allowed_options == (flag,)


def test_empty_environment_token_refuses(tmp_path: Path) -> None:
    decision = _decide(tmp_path, _args(allow_overlap=True), {AUTH_VAR: "  "})
    assert not decision.authorised


def test_empty_first_line_of_the_token_file_refuses(tmp_path: Path) -> None:
    decision = _decide(tmp_path, _args(allow_overlap=True), {AUTH_VAR: TOKEN}, content=f"\n{TOKEN}\n")
    assert not decision.authorised


def test_missing_token_file_refuses(tmp_path: Path) -> None:
    decision = flow_authorisation.authorise_flow_run(
        _args(allow_overlap=True), {AUTH_VAR: TOKEN}, tmp_path / "absent-token-file"
    )
    assert not decision.authorised


def test_unreadable_token_file_refuses(tmp_path: Path) -> None:
    decision = flow_authorisation.authorise_flow_run(_args(allow_overlap=True), {AUTH_VAR: TOKEN}, tmp_path)
    assert not decision.authorised


def test_mismatched_token_refuses(tmp_path: Path) -> None:
    decision = _decide(tmp_path, _args(allow_overlap=True), {AUTH_VAR: "a-different-token"})
    assert not decision.authorised


def test_only_the_first_line_of_the_token_file_counts(tmp_path: Path) -> None:
    allowed = _decide(tmp_path, _args(allow_overlap=True), {AUTH_VAR: TOKEN}, content=f"{TOKEN}\nsecond line\n")
    refused = _decide(tmp_path, _args(allow_overlap=True), {AUTH_VAR: "second line"})
    assert allowed.authorised and not refused.authorised


def test_token_path_prefers_the_env_override_and_the_user_config_dir(tmp_path: Path) -> None:
    override = flow_authorisation.maintainer_auth_token_path({AUTH_FILE_VAR: "~/my-token-file"})
    assert override == Path.home() / "my-token-file"
    default = flow_authorisation.maintainer_auth_token_path({"XDG_CONFIG_HOME": str(tmp_path)})
    assert default == tmp_path / "holon/maintainer_auth"


def test_decision_is_logged_and_the_token_never_appears(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    allowed = _decide(tmp_path, _args(agent="claude-agent"), {"HOLON_AGENT": "antigravity-agent", AUTH_VAR: TOKEN})
    assert allowed.authorised
    refused = flow_authorisation.authorise_flow_run(
        _args(agent="claude-agent"), {"HOLON_AGENT": "antigravity-agent"}, tmp_path / "absent-token-file"
    )
    assert not refused.authorised
    assert TOKEN not in caplog.text and GATED_AGENT in caplog.text
    captured = capsys.readouterr()
    assert TOKEN not in captured.out and TOKEN not in captured.err


def _write_intent(tmp_path: Path) -> str:
    intent_file = tmp_path / "intent.json"
    intent_file.write_text(json.dumps({"slug": "auth-gate", "goal": "gate test"}), encoding="utf-8")
    return str(intent_file)


def test_cli_refuses_allow_overlap_without_a_token(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    pipeline_calls: list[object] = []
    monkeypatch.setattr(cli, "run_flow_pipeline", lambda *a, **k: pipeline_calls.append((a, k)))
    monkeypatch.setenv(AUTH_FILE_VAR, str(tmp_path / "absent-token-file"))
    monkeypatch.delenv(AUTH_VAR, raising=False)
    monkeypatch.setattr(sys, "argv", ["holon", "flow", _write_intent(tmp_path), "--allow-overlap"])
    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert GATED_OVERLAP in err and AUTH_VAR in err and "maintainer authorisation" in err
    assert not pipeline_calls


def test_cli_refuses_a_non_default_agent_without_a_token(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    pipeline_calls: list[object] = []
    monkeypatch.setattr(cli, "run_flow_pipeline", lambda *a, **k: pipeline_calls.append((a, k)))
    monkeypatch.setenv("HOLON_AGENT", "antigravity-agent")
    monkeypatch.setenv(AUTH_FILE_VAR, str(tmp_path / "absent-token-file"))
    monkeypatch.delenv(AUTH_VAR, raising=False)
    monkeypatch.setattr(sys, "argv", ["holon", "flow", _write_intent(tmp_path), "--agent", "claude-agent"])
    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 1
    assert GATED_AGENT in capsys.readouterr().err
    assert not pipeline_calls


def test_cli_allows_a_gated_run_with_the_token_and_records_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    contexts: list[FlowContext] = []

    def fake_pipeline(*, context: FlowContext, **_kwargs: object) -> dict[str, str]:
        contexts.append(context)
        return {"status": "ok"}

    monkeypatch.setattr(cli, "run_flow_pipeline", fake_pipeline)
    monkeypatch.setenv("HOLON_AGENT", "antigravity-agent")
    monkeypatch.setenv("HOLON_MODEL", "gemini-3.8-flash-medium")
    monkeypatch.setenv(AUTH_FILE_VAR, str(_token_file(tmp_path)))
    monkeypatch.setenv(AUTH_VAR, TOKEN)
    monkeypatch.setattr(sys, "argv", ["holon", "flow", _write_intent(tmp_path), "--allow-overlap"])
    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0
    assert len(contexts) == 1 and contexts[0].allow_overlap is True
    captured = capsys.readouterr()
    assert f"Maintainer authorisation granted for: {GATED_OVERLAP}" in captured.err
    assert TOKEN not in captured.err and TOKEN not in captured.out
    for checkpoint in Path.cwd().glob("**/checkpoint-*.json"):
        assert TOKEN not in checkpoint.read_text(encoding="utf-8")


def test_ungated_run_never_reads_the_token_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    real_read_text = Path.read_text
    read_paths: list[Path] = []

    def recording_read_text(path: Path, *args: object, **kwargs: object) -> str:
        read_paths.append(path)
        return real_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", recording_read_text)
    monkeypatch.setenv("HOLON_AGENT", "antigravity-agent")
    monkeypatch.setenv("HOLON_MODEL", "gemini-3.8-flash-medium")
    monkeypatch.setenv(AUTH_FILE_VAR, str(tmp_path / "absent-token-file"))
    monkeypatch.delenv(AUTH_VAR, raising=False)
    monkeypatch.setattr(cli, "run_flow_pipeline", lambda **_kwargs: {"status": "ok"})
    monkeypatch.setattr(sys, "argv", ["holon", "flow", _write_intent(tmp_path), "--dry-run", "--json"])
    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0
    assert tmp_path / "absent-token-file" not in read_paths


def test_skip_review_stays_refused_by_the_parser(tmp_path: Path) -> None:
    parser = build_parser()
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["flow", _write_intent(tmp_path), "--skip-review"])
    assert exc_info.value.code == 2


def test_forwarded_container_environment_carries_no_maintainer_auth(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(AUTH_VAR, TOKEN)
    monkeypatch.setenv(AUTH_FILE_VAR, str(_token_file(tmp_path)))
    forwarded = container_env.forwarded_env("planner", "antigravity-agent", pin_workspace=False)
    assert AUTH_VAR not in forwarded and AUTH_FILE_VAR not in forwarded
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os,sys;"
            "sys.exit(0 if os.environ.get('HOLON_MAINTAINER_AUTH') is None and "
            "os.environ.get('HOLON_MAINTAINER_AUTH_FILE') is None else 1)",
        ],
        env=forwarded,
        capture_output=True,
        text=True,
    )
    assert probe.returncode == 0
