import io
import os

import pytest
from sandbox_executor import cli, local_llm

from tests.test_local_llm import HEALTH_WARM, _fetcher


def _replace_env(monkeypatch: pytest.MonkeyPatch, values: dict[str, str]) -> None:
    for key in list(os.environ):
        monkeypatch.delenv(key, raising=False)
    for key, value in values.items():
        monkeypatch.setenv(key, value)


def _run_doctor(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> str:
    out = io.StringIO()
    _replace_env(monkeypatch, env)
    monkeypatch.setattr(local_llm, "host_models_json", lambda: None)
    cli.report_budgets_and_envelope(fetch=_fetcher(HEALTH_WARM), out=out)
    return out.getvalue()


def test_doctor_reports_code_mode_on_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    output = _run_doctor(monkeypatch, {})
    assert "claude_code_mode=on source=default" in output


def test_doctor_reports_code_mode_off_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    output = _run_doctor(monkeypatch, {"HOLON_CLAUDE_CODE_MODE": "0"})
    assert "claude_code_mode=off source=env" in output


def test_doctor_reports_code_mode_on_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    output = _run_doctor(monkeypatch, {"HOLON_CLAUDE_CODE_MODE": "1"})
    assert "claude_code_mode=on source=env" in output


def test_doctor_code_mode_line_never_echoes_the_raw_value(monkeypatch: pytest.MonkeyPatch) -> None:
    output = _run_doctor(monkeypatch, {"HOLON_CLAUDE_CODE_MODE": " Off "})
    assert "claude_code_mode=off source=env" in output
    assert " Off " not in output


def test_doctor_code_mode_line_is_not_a_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    output = _run_doctor(monkeypatch, {})
    warnings = [line for line in output.splitlines() if line.startswith("WARNING") and "claude_code_mode" in line]
    assert warnings == []
