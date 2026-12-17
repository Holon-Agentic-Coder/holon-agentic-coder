from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

import pytest
from sandbox_executor import flow_authorisation
from sandbox_executor.cli import main
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow_authorisation import decide_gated_options, token_file_path

from tests.leak_assertions import assert_no_fragment

pytestmark = pytest.mark.usefixtures("feature_worktree_cwd")

MAINTAINER_TOKEN = "b7f0c419-92ad-4e6f-8c31-5a2d0e7b9f48"


@pytest.fixture(autouse=True)
def _default_holon_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOLON_AGENT", "antigravity-agent")
    monkeypatch.setenv("HOLON_MODEL", "gemini-3.8-flash-medium")


def _args(**overrides: object) -> argparse.Namespace:
    namespace = argparse.Namespace(agent=None, skip_preflight=False, allow_overlap=False)
    for name, value in overrides.items():
        setattr(namespace, name, value)
    return namespace


def _token_file(tmp_path: Path, token: str | None = MAINTAINER_TOKEN) -> Path:
    path = tmp_path / "maintainer_auth"
    if token is not None:
        path.write_text(token + "\n", encoding="utf-8")
    return path


def _stub_pipeline(monkeypatch: pytest.MonkeyPatch, captured: list[FlowContext]) -> None:
    def fake_pipeline(*, context: FlowContext, **_kwargs: object) -> dict[str, str]:
        captured.append(context)
        return {"status": "ok"}

    monkeypatch.setattr("sandbox_executor.cli.run_flow_pipeline", fake_pipeline)


def test_default_runner_needs_no_authorisation(tmp_path: Path) -> None:
    decision = decide_gated_options(_args(), {"HOLON_AGENT": "antigravity-agent"}, tmp_path / "absent")
    assert decision.allowed == () and decision.refused == ()


def test_agent_equal_to_the_resolved_default_is_not_gated(tmp_path: Path) -> None:
    decision = decide_gated_options(
        _args(agent="antigravity"), {"HOLON_AGENT": "antigravity-agent"}, tmp_path / "absent"
    )
    assert decision.allowed == () and decision.refused == ()


def test_agent_naming_a_different_runner_is_refused_without_a_token(tmp_path: Path) -> None:
    decision = decide_gated_options(_args(agent="claude"), {"HOLON_AGENT": "antigravity-agent"}, tmp_path / "absent")
    assert decision.refused == ("--agent",) and decision.allowed == ()


def test_agent_naming_a_different_runner_is_allowed_with_a_matching_token(tmp_path: Path) -> None:
    decision = decide_gated_options(
        _args(agent="claude"),
        {"HOLON_AGENT": "antigravity-agent", "HOLON_MAINTAINER_AUTH": MAINTAINER_TOKEN},
        _token_file(tmp_path),
    )
    assert decision.allowed == ("--agent",) and decision.refused == ()


def test_explicit_agent_is_allowed_when_no_default_resolves(tmp_path: Path) -> None:
    decision = decide_gated_options(_args(agent="claude"), {}, _token_file(tmp_path, token=None))
    assert decision.allowed == () and decision.refused == ()


def test_a_resolution_error_refuses_every_present_gated_option(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def raise_unexpected(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("detection broke")

    monkeypatch.setattr(flow_authorisation, "resolve_agent_runner", raise_unexpected)
    decision = decide_gated_options(
        _args(agent="claude", skip_preflight=True, allow_overlap=True),
        {"HOLON_MAINTAINER_AUTH": MAINTAINER_TOKEN},
        _token_file(tmp_path),
    )
    assert decision.allowed == ()
    assert decision.refused == ("--agent", "--skip-preflight", "--allow-overlap")


@pytest.mark.parametrize("flag", ["skip_preflight", "allow_overlap"])
def test_each_flag_is_refused_without_a_token_and_allowed_with_one(flag: str, tmp_path: Path) -> None:
    option = {"skip_preflight": "--skip-preflight", "allow_overlap": "--allow-overlap"}[flag]
    environ_without_token = {"HOLON_AGENT": "antigravity-agent"}
    refused = decide_gated_options(_args(**{flag: True}), environ_without_token, tmp_path / "absent")
    assert refused.refused == (option,) and refused.allowed == ()
    authorised = decide_gated_options(
        _args(**{flag: True}),
        {**environ_without_token, "HOLON_MAINTAINER_AUTH": MAINTAINER_TOKEN},
        _token_file(tmp_path),
    )
    assert authorised.allowed == (option,) and authorised.refused == ()


@pytest.mark.parametrize("token_in_file", ["", None])
def test_an_empty_or_missing_token_file_refuses(token_in_file: str | None, tmp_path: Path) -> None:
    decision = decide_gated_options(
        _args(skip_preflight=True),
        {"HOLON_AGENT": "antigravity-agent", "HOLON_MAINTAINER_AUTH": MAINTAINER_TOKEN},
        _token_file(tmp_path, token=token_in_file),
    )
    assert decision.refused == ("--skip-preflight",)


def test_an_unreadable_token_file_refuses(tmp_path: Path) -> None:
    as_directory = tmp_path / "unreadable"
    as_directory.mkdir()
    decision = decide_gated_options(
        _args(allow_overlap=True),
        {"HOLON_AGENT": "antigravity-agent", "HOLON_MAINTAINER_AUTH": MAINTAINER_TOKEN},
        as_directory,
    )
    assert decision.refused == ("--allow-overlap",)


def test_an_empty_environment_token_refuses(tmp_path: Path) -> None:
    decision = decide_gated_options(
        _args(skip_preflight=True),
        {"HOLON_AGENT": "antigravity-agent", "HOLON_MAINTAINER_AUTH": ""},
        _token_file(tmp_path),
    )
    assert decision.refused == ("--skip-preflight",)


def test_a_mismatched_token_refuses(tmp_path: Path) -> None:
    decision = decide_gated_options(
        _args(skip_preflight=True),
        {"HOLON_AGENT": "antigravity-agent", "HOLON_MAINTAINER_AUTH": "not-the-maintainer-token"},
        _token_file(tmp_path),
    )
    assert decision.refused == ("--skip-preflight",)


def test_the_decision_is_logged_without_the_token(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="sandbox_executor.flow_authorisation"):
        decide_gated_options(
            _args(skip_preflight=True),
            {"HOLON_AGENT": "antigravity-agent", "HOLON_MAINTAINER_AUTH": MAINTAINER_TOKEN},
            _token_file(tmp_path),
        )
    assert "--skip-preflight" in caplog.text and "allowed" in caplog.text
    assert_no_fragment(caplog.text, MAINTAINER_TOKEN)


def test_the_token_file_defaults_under_the_user_config_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert token_file_path({}) == tmp_path / ".holon" / "maintainer_auth"


def test_the_token_file_follows_the_environment_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert token_file_path({"HOLON_MAINTAINER_AUTH_FILE": "~/auth/token.txt"}) == tmp_path / "auth" / "token.txt"


def _run_flow(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> int:
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exc_info:
        main()
    return exc_info.value.code


def test_a_gated_option_refuses_before_any_stage_and_names_the_authorisation(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    intent_file = tmp_path / "intent.json"
    intent_file.write_text('{"slug": "gate-refuse", "goal": "g"}', encoding="utf-8")
    captured: list[FlowContext] = []
    _stub_pipeline(monkeypatch, captured)
    monkeypatch.setenv("HOLON_MAINTAINER_AUTH_FILE", str(_token_file(tmp_path, token=None)))

    code = _run_flow(monkeypatch, ["holon", "flow", str(intent_file), "--skip-preflight", "--allow-overlap"])

    assert code == 1
    assert not captured
    err = capsys.readouterr().err
    assert "--skip-preflight" in err and "--allow-overlap" in err
    assert "HOLON_MAINTAINER_AUTH" in err
    assert str(tmp_path / "maintainer_auth") in err


def test_a_gated_option_proceeds_with_a_matching_token(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    intent_file = tmp_path / "intent.json"
    intent_file.write_text('{"slug": "gate-allow", "goal": "g"}', encoding="utf-8")
    captured: list[FlowContext] = []
    _stub_pipeline(monkeypatch, captured)
    token_file = _token_file(tmp_path)
    monkeypatch.setenv("HOLON_MAINTAINER_AUTH_FILE", str(token_file))
    monkeypatch.setenv("HOLON_MAINTAINER_AUTH", MAINTAINER_TOKEN)

    code = _run_flow(monkeypatch, ["holon", "flow", str(intent_file), "--skip-preflight"])

    assert code == 0
    assert len(captured) == 1
    err = capsys.readouterr().err
    assert "Maintainer authorisation allows --skip-preflight." in err
    assert_no_fragment(err, MAINTAINER_TOKEN)
    assert_no_fragment(caplog.text, MAINTAINER_TOKEN)


def test_a_non_default_agent_is_refused_without_a_token_and_allowed_with_one(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    intent_file = tmp_path / "intent.json"
    intent_file.write_text('{"slug": "gate-agent", "goal": "g"}', encoding="utf-8")
    captured: list[FlowContext] = []
    _stub_pipeline(monkeypatch, captured)
    token_file = _token_file(tmp_path)
    monkeypatch.setenv("HOLON_MAINTAINER_AUTH_FILE", str(token_file))

    refused_code = _run_flow(monkeypatch, ["holon", "flow", str(intent_file), "--agent", "claude-agent"])
    assert refused_code == 1
    assert not captured
    assert "--agent" in capsys.readouterr().err

    monkeypatch.setenv("HOLON_MAINTAINER_AUTH", MAINTAINER_TOKEN)
    allowed_code = _run_flow(monkeypatch, ["holon", "flow", str(intent_file), "--agent", "claude-agent"])
    assert allowed_code == 0
    assert captured[0].agent == "claude-agent"
    assert_no_fragment(capsys.readouterr().err, MAINTAINER_TOKEN)


def test_an_agent_equal_to_the_default_proceeds_without_a_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    intent_file = tmp_path / "intent.json"
    intent_file.write_text('{"slug": "gate-default-agent", "goal": "g"}', encoding="utf-8")
    captured: list[FlowContext] = []
    _stub_pipeline(monkeypatch, captured)

    assert _run_flow(monkeypatch, ["holon", "flow", str(intent_file), "--agent", "antigravity-agent"]) == 0
    assert len(captured) == 1


def test_an_ungated_run_proceeds_without_authorisation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    intent_file = tmp_path / "intent.json"
    intent_file.write_text('{"slug": "gate-ungated", "goal": "g"}', encoding="utf-8")
    captured: list[FlowContext] = []
    _stub_pipeline(monkeypatch, captured)

    assert _run_flow(monkeypatch, ["holon", "flow", str(intent_file)]) == 0
    assert len(captured) == 1


def test_the_parser_still_refuses_the_removed_skip_review_flag(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    intent_file = tmp_path / "intent.json"
    intent_file.write_text('{"slug": "gate-skip-review", "goal": "g"}', encoding="utf-8")
    captured: list[FlowContext] = []
    _stub_pipeline(monkeypatch, captured)

    assert _run_flow(monkeypatch, ["holon", "flow", str(intent_file), "--skip-review"]) == 2
    assert "unrecognized arguments: --skip-review" in capsys.readouterr().err
    assert not captured
