import os
import secrets
import unittest
from unittest.mock import patch

from sandbox_executor import local_llm

from tests.leak_assertions import assert_no_fragment, make_probe


class TestRewriteAuthority(unittest.TestCase):
    def test_loopback_hosts_are_rewritten(self):
        cases = {
            "http://localhost:11434/v1": "http://host.docker.internal:11434/v1",
            "http://127.0.0.1:8081/v1": "http://host.docker.internal:8081/v1",
            "http://127.0.0.2:8081/v1": "http://host.docker.internal:8081/v1",
            "http://127.1.2.3:8081/v1": "http://host.docker.internal:8081/v1",
            "http://0.0.0.0:8081/v1": "http://host.docker.internal:8081/v1",
            "http://[::1]:8081/v1": "http://host.docker.internal:8081/v1",
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(local_llm.rewrite_authority(url), expected)

    def test_port_path_and_scheme_are_preserved(self):
        self.assertEqual(
            local_llm.rewrite_authority("https://localhost:11434/v1?stream=1"),
            "https://host.docker.internal:11434/v1?stream=1",
        )

    def test_declared_host_local_authority_is_rewritten(self):
        self.assertEqual(
            local_llm.rewrite_authority("http://192.168.2.13:8081/v1", {"192.168.2.13"}),
            "http://host.docker.internal:8081/v1",
        )

    def test_undeclared_lan_authority_is_untouched(self):
        # why: safety invariant from the server-connect rewrite: never blanket-rewrite RFC1918 ranges
        self.assertEqual(
            local_llm.rewrite_authority("http://192.168.2.13:8081/v1"),
            "http://192.168.2.13:8081/v1",
        )
        self.assertEqual(
            local_llm.rewrite_authority("http://192.168.2.99:8081/v1", {"192.168.2.13"}),
            "http://192.168.2.99:8081/v1",
        )

    def test_public_authority_is_untouched(self):
        self.assertEqual(
            local_llm.rewrite_authority("https://api.openai.com/v1", {"192.168.2.13"}),
            "https://api.openai.com/v1",
        )

    def test_gateway_authority_is_idempotent(self):
        self.assertEqual(
            local_llm.rewrite_authority("http://host.docker.internal:8081/v1"),
            "http://host.docker.internal:8081/v1",
        )

    def test_malformed_authority_is_untouched(self):
        self.assertEqual(local_llm.rewrite_authority("not a url"), "not a url")
        self.assertEqual(local_llm.rewrite_authority(""), "")

    def test_allow_list_is_case_insensitive(self):
        self.assertEqual(
            local_llm.rewrite_authority("http://MyBox.lan:8081/v1", {"mybox.lan"}),
            "http://host.docker.internal:8081/v1",
        )

    def test_port_qualified_authority_in_allow_list(self):
        self.assertEqual(
            local_llm.rewrite_authority("http://192.168.2.13:8081/v1", {"192.168.2.13:8081"}),
            "http://host.docker.internal:8081/v1",
        )
        self.assertEqual(
            local_llm.rewrite_authority("http://192.168.2.13:9999/v1", {"192.168.2.13:8081"}),
            "http://192.168.2.13:9999/v1",
        )

    def test_rewrite_authority_preserves_fragment(self):
        self.assertEqual(
            local_llm.rewrite_authority("http://127.0.0.1:8080/v1#section"),
            "http://host.docker.internal:8080/v1#section",
        )


class TestOptIn(unittest.TestCase):
    def test_off_by_default_and_never_inferred(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(local_llm.local_llm_requested())

    def test_truthy_values(self):
        for value in ("1", "true", "TRUE", "yes", "on"):
            with self.subTest(value=value), patch.dict(os.environ, {"HOLON_LOCAL_LLM": value}, clear=True):
                self.assertTrue(local_llm.local_llm_requested())

    def test_falsy_values(self):
        for value in ("0", "false", "off", ""):
            with self.subTest(value=value), patch.dict(os.environ, {"HOLON_LOCAL_LLM": value}, clear=True):
                self.assertFalse(local_llm.local_llm_requested())

    def test_allow_list_parsing_drops_blanks_and_lowercases(self):
        with patch.dict(os.environ, {"HOLON_HOST_LOCAL_HOSTS": " MyBox.lan, ,192.168.2.13,"}, clear=True):
            self.assertEqual(local_llm.host_local_allow_list(), {"mybox.lan", "192.168.2.13"})

    def test_allow_list_parsing_strips_paths(self):
        with patch.dict(os.environ, {"HOLON_HOST_LOCAL_HOSTS": " 192.168.1.50:8081/v1, 10.0.0.1/ "}, clear=True):
            self.assertEqual(local_llm.host_local_allow_list(), {"192.168.1.50:8081", "10.0.0.1"})


class TestBaseUrlEchoRedaction(unittest.TestCase):
    def _url(self, probe: str, authority: str) -> str:
        return f"http://alice:{probe}@{authority}/v1"

    def test_rewrite_log_masks_userinfo(self):
        probe = make_probe()
        host_config = {"providers": {"vmlx": {"baseUrl": self._url(probe, "localhost:8081"), "models": [{"id": "m"}]}}}
        with self.assertLogs(local_llm.logger, level="INFO") as logs:
            local_llm.build_container_config(host_config)
        text = "\n".join(logs.output)
        self.assertIn("Rewrote provider", text)
        self.assertIn("localhost:8081", text)
        assert_no_fragment(text, probe)

    def test_unparseable_url_warnings_mask_userinfo(self):
        probe = make_probe()
        with self.assertLogs(local_llm.logger, level="WARNING") as logs:
            self.assertEqual(
                local_llm.rewrite_authority(self._url(probe, "localhost:notaport")),
                self._url(probe, "localhost:notaport"),
            )
        text = "\n".join(logs.output)
        self.assertIn("invalid port or host", text)
        self.assertIn("unparseable base URL", text)
        self.assertIn("value withheld", text)
        assert_no_fragment(text, probe)

    def test_unparseable_endpoint_error_withholds_value(self):
        head = str(secrets.randbelow(900000) + 100000)
        value = f"http://alice:{head}?{make_probe()}@localhost:8081/v1"
        env = {"HOLON_LOCAL_BASE_URL": value, "HOLON_LOCAL_MODELS": "m1"}
        with (
            patch.dict(os.environ, env, clear=True),
            self.assertLogs(local_llm.logger, level="WARNING") as logs,
            self.assertRaises(local_llm.LocalLLMConfigError) as ctx,
        ):
            local_llm.build_container_config(None)
        text = "\n".join(logs.output) + "\n" + str(ctx.exception)
        self.assertIn("HOLON_LOCAL_BASE_URL is not a valid URL", text)
        self.assertNotIn(head, text)
        assert_no_fragment(text, value)

    def test_unrewritable_endpoint_error_masks_userinfo(self):
        probe = make_probe()
        env = {"HOLON_LOCAL_BASE_URL": self._url(probe, "192.168.2.13:8081"), "HOLON_LOCAL_MODELS": "m1"}
        with (
            patch.dict(os.environ, env, clear=True),
            self.assertRaises(local_llm.LocalLLMConfigError) as ctx,
        ):
            local_llm.build_container_config(None)
        self.assertIn("192.168.2.13:8081", str(ctx.exception))
        assert_no_fragment(str(ctx.exception), probe)
