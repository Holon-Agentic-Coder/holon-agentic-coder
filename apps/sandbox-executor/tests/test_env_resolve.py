import logging

import pytest
from sandbox_executor import env_resolve
from sandbox_executor.env_resolve import UnregisteredEnvironmentVariable, env_flag, env_value, is_truthy

REGISTERED = "HOLON_LOCAL_BASE_URL"
FLAG = "HOLON_LOCAL_LLM"
EXTERNAL = "PI_CODING_AGENT_DIR"
UNREGISTERED = "HOLON_" + "NOT_A_REGISTERED_VARIABLE"
MARKER = "plain-marker-value-for-log-check"


def test_registered_name_reads_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(REGISTERED, "http://127.0.0.1:11434")

    assert env_value(REGISTERED) == "http://127.0.0.1:11434"
    assert env_value(REGISTERED, "fallback") == "http://127.0.0.1:11434"


def test_unset_name_returns_default_or_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(REGISTERED, raising=False)

    assert env_value(REGISTERED, "fallback") == "fallback"
    assert env_value(REGISTERED) is None


def test_empty_value_counts_as_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(REGISTERED, "")

    assert env_value(REGISTERED, "fallback") == ""


def test_unregistered_name_raises_key_error() -> None:
    with pytest.raises(UnregisteredEnvironmentVariable) as raised:
        env_value(UNREGISTERED)

    assert isinstance(raised.value, KeyError)
    assert not isinstance(raised.value, ValueError)


def test_unregistered_name_raises_even_with_mapping() -> None:
    with pytest.raises(UnregisteredEnvironmentVariable):
        env_value(UNREGISTERED, "fallback", env={UNREGISTERED: "1"})


def test_runner_owned_external_name_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(EXTERNAL, "/opt/pi-agent")

    assert EXTERNAL in env_resolve.RUNNER_OWNED_EXTERNAL_NAMES
    assert env_value(EXTERNAL) == "/opt/pi-agent"


def test_passed_mapping_replaces_process_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(REGISTERED, "from-process")

    assert env_value(REGISTERED, env={REGISTERED: "from-mapping"}) == "from-mapping"
    assert env_value(REGISTERED, "fallback", env={}) == "fallback"


def test_value_is_read_at_call_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(REGISTERED, raising=False)
    assert env_value(REGISTERED) is None

    monkeypatch.setenv(REGISTERED, "set-after-import")

    assert env_value(REGISTERED) == "set-after-import"


@pytest.mark.parametrize("raw", ["1", "true", "TRUE", " Yes ", "oN", "\ton\n"])
def test_truthy_values_are_on(raw: str) -> None:
    assert is_truthy(raw) is True


@pytest.mark.parametrize("raw", ["0", "false", "off", "no", "", "  ", "enabled", None])
def test_other_values_are_off(raw: str | None) -> None:
    assert is_truthy(raw) is False


def test_env_flag_reads_through_shared_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(FLAG, " True ")
    assert env_flag(FLAG) is True

    monkeypatch.setenv(FLAG, "0")
    assert env_flag(FLAG) is False

    monkeypatch.delenv(FLAG)
    assert env_flag(FLAG) is False
    assert env_flag(FLAG, env={FLAG: "yes"}) is True


def test_log_names_variable_and_source_but_never_value(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="sandbox_executor.env_resolve")
    monkeypatch.setenv(REGISTERED, MARKER)
    monkeypatch.delenv(EXTERNAL, raising=False)

    env_value(REGISTERED)
    env_value(EXTERNAL, "default-path")

    assert f"{REGISTERED} resolved from environment" in caplog.messages
    assert f"{EXTERNAL} resolved from default" in caplog.messages
    assert MARKER not in caplog.text
    assert "default-path" not in caplog.text
