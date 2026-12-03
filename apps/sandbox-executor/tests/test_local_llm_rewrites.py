import logging
import os
import secrets

import pytest
from sandbox_executor import local_llm

from tests.leak_assertions import assert_no_fragment, make_probe


def _replace_environ(monkeypatch: pytest.MonkeyPatch, values: dict[str, str]) -> None:
    for key in list(os.environ):
        monkeypatch.delenv(key, raising=False)
    for key, value in values.items():
        monkeypatch.setenv(key, value)


def _url(probe: str, authority: str) -> str:
    return f"http://alice:{probe}@{authority}/v1"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://localhost:11434/v1", "http://host.docker.internal:11434/v1"),
        ("http://127.0.0.1:8081/v1", "http://host.docker.internal:8081/v1"),
        ("http://127.0.0.2:8081/v1", "http://host.docker.internal:8081/v1"),
        ("http://127.1.2.3:8081/v1", "http://host.docker.internal:8081/v1"),
        ("http://0.0.0.0:8081/v1", "http://host.docker.internal:8081/v1"),
        ("http://[::1]:8081/v1", "http://host.docker.internal:8081/v1"),
    ],
)
def test_loopback_hosts_are_rewritten(url: str, expected: str) -> None:
    assert local_llm.rewrite_authority(url) == expected


def test_port_path_and_scheme_are_preserved() -> None:
    assert (
        local_llm.rewrite_authority("https://localhost:11434/v1?stream=1")
        == "https://host.docker.internal:11434/v1?stream=1"
    )


def test_declared_host_local_authority_is_rewritten() -> None:
    assert (
        local_llm.rewrite_authority("http://192.168.2.13:8081/v1", {"192.168.2.13"})
        == "http://host.docker.internal:8081/v1"
    )


def test_undeclared_lan_authority_is_untouched() -> None:
    # why: safety invariant from the server-connect rewrite: never blanket-rewrite RFC1918 ranges
    assert local_llm.rewrite_authority("http://192.168.2.13:8081/v1") == "http://192.168.2.13:8081/v1"
    assert (
        local_llm.rewrite_authority("http://192.168.2.99:8081/v1", {"192.168.2.13"})
        == "http://192.168.2.99:8081/v1"
    )


def test_public_authority_is_untouched() -> None:
    assert (
        local_llm.rewrite_authority("https://api.openai.com/v1", {"192.168.2.13"}) == "https://api.openai.com/v1"
    )


def test_gateway_authority_is_idempotent() -> None:
    assert (
        local_llm.rewrite_authority("http://host.docker.internal:8081/v1") == "http://host.docker.internal:8081/v1"
    )


def test_malformed_authority_is_untouched() -> None:
    assert local_llm.rewrite_authority("not a url") == "not a url"
    assert local_llm.rewrite_authority("") == ""


def test_allow_list_is_case_insensitive() -> None:
    assert (
        local_llm.rewrite_authority("http://MyBox.lan:8081/v1", {"mybox.lan"})
        == "http://host.docker.internal:8081/v1"
    )


def test_port_qualified_authority_in_allow_list() -> None:
    assert (
        local_llm.rewrite_authority("http://192.168.2.13:8081/v1", {"192.168.2.13:8081"})
        == "http://host.docker.internal:8081/v1"
    )
    assert (
        local_llm.rewrite_authority("http://192.168.2.13:9999/v1", {"192.168.2.13:8081"})
        == "http://192.168.2.13:9999/v1"
    )


def test_rewrite_authority_preserves_fragment() -> None:
    assert (
        local_llm.rewrite_authority("http://127.0.0.1:8080/v1#section")
        == "http://host.docker.internal:8080/v1#section"
    )


def test_off_by_default_and_never_inferred(monkeypatch: pytest.MonkeyPatch) -> None:
    _replace_environ(monkeypatch, {})
    assert not local_llm.local_llm_requested()


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on"])
def test_truthy_values(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    _replace_environ(monkeypatch, {"HOLON_LOCAL_LLM": value})
    assert local_llm.local_llm_requested()


@pytest.mark.parametrize("value", ["0", "false", "off", ""])
def test_falsy_values(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    _replace_environ(monkeypatch, {"HOLON_LOCAL_LLM": value})
    assert not local_llm.local_llm_requested()


def test_allow_list_parsing_drops_blanks_and_lowercases(monkeypatch: pytest.MonkeyPatch) -> None:
    _replace_environ(monkeypatch, {"HOLON_HOST_LOCAL_HOSTS": " MyBox.lan, ,192.168.2.13,"})
    assert local_llm.host_local_allow_list() == {"mybox.lan", "192.168.2.13"}


def test_allow_list_parsing_strips_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    _replace_environ(monkeypatch, {"HOLON_HOST_LOCAL_HOSTS": " 192.168.1.50:8081/v1, 10.0.0.1/ "})
    assert local_llm.host_local_allow_list() == {"192.168.1.50:8081", "10.0.0.1"}


def test_rewrite_log_masks_userinfo(caplog: pytest.LogCaptureFixture) -> None:
    probe = make_probe()
    host_config = {"providers": {"vmlx": {"baseUrl": _url(probe, "localhost:8081"), "models": [{"id": "m"}]}}}
    with caplog.at_level(logging.INFO, logger=local_llm.logger.name):
        local_llm.build_container_config(host_config)
    assert any(r.name == local_llm.logger.name for r in caplog.records)
    text = caplog.text
    assert "Rewrote provider" in text
    assert "localhost:8081" in text
    assert_no_fragment(text, probe)


def test_unparseable_url_warnings_mask_userinfo(caplog: pytest.LogCaptureFixture) -> None:
    probe = make_probe()
    with caplog.at_level(logging.WARNING, logger=local_llm.logger.name):
        assert local_llm.rewrite_authority(_url(probe, "localhost:notaport")) == _url(probe, "localhost:notaport")
    assert any(r.name == local_llm.logger.name for r in caplog.records)
    text = caplog.text
    assert "invalid port or host" in text
    assert "unparseable base URL" in text
    assert "value withheld" in text
    assert_no_fragment(text, probe)


def test_unparseable_endpoint_error_withholds_value(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    head = str(secrets.randbelow(900000) + 100000)
    value = f"http://alice:{head}?{make_probe()}@localhost:8081/v1"
    _replace_environ(monkeypatch, {"HOLON_LOCAL_BASE_URL": value, "HOLON_LOCAL_MODELS": "m1"})
    with (
        caplog.at_level(logging.WARNING, logger=local_llm.logger.name),
        pytest.raises(local_llm.LocalLLMConfigError) as exc_info,
    ):
        local_llm.build_container_config(None)
    assert any(r.name == local_llm.logger.name for r in caplog.records)
    text = caplog.text + "\n" + str(exc_info.value)
    assert "HOLON_LOCAL_BASE_URL is not a valid URL" in text
    assert head not in text
    assert_no_fragment(text, value)


def test_unrewritable_endpoint_error_masks_userinfo(monkeypatch: pytest.MonkeyPatch) -> None:
    probe = make_probe()
    _replace_environ(
        monkeypatch, {"HOLON_LOCAL_BASE_URL": _url(probe, "192.168.2.13:8081"), "HOLON_LOCAL_MODELS": "m1"}
    )
    with pytest.raises(local_llm.LocalLLMConfigError) as exc_info:
        local_llm.build_container_config(None)
    assert "192.168.2.13:8081" in str(exc_info.value)
    assert_no_fragment(str(exc_info.value), probe)
