from __future__ import annotations

import json
import logging
import subprocess
from typing import Any

import pytest
from sandbox_executor.flow.github.rest_client import RestClient, RestClientConfig, RestClientError, RestResponse

SENTINEL_TOKEN = "ghp_TESTSENTINEL999999"
AUTH_HEADER = f"Authorization: Bearer {SENTINEL_TOKEN}"
RAW_BODY_MARKER = "RAW_SECRET_PAYLOAD_BODY_MARKER_8472"


def _http_response(
    status: int,
    body: Any = "",
    headers: dict[str, str] | None = None,
    sep: str = "\r\n",
) -> str:
    header_lines = [f"HTTP/2 {status}"]
    for name, value in (headers or {}).items():
        header_lines.append(f"{name}: {value}")
    payload = body if isinstance(body, str) else json.dumps(body)
    return f"{sep.join(header_lines)}{sep}{sep}{payload}"


def _make_client(
    responses: list[subprocess.CompletedProcess[str] | BaseException], *, which_gh: str | None = "/usr/bin/gh"
) -> tuple[RestClient, list[list[str]]]:
    calls: list[list[str]] = []
    queue = list(responses)

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        item = queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    config = RestClientConfig(which=lambda _name: which_gh, env={"PATH": "/usr/bin"}, cwd="/tmp", timeout=15.0)
    return RestClient("octo", "demo", run=fake_run, config=config), calls


def test_get_pr_200_and_304_etag_caching_preserves_etag_and_payload():
    pr_payload = {"number": 42, "state": "open", "title": "Fix bug"}
    responses = [
        subprocess.CompletedProcess([], 0, _http_response(200, pr_payload, {"ETag": 'W/"abc123"'}, sep="\r\n"), ""),
        subprocess.CompletedProcess([], 0, _http_response(304, "", {}, sep="\n"), ""),
        subprocess.CompletedProcess([], 0, _http_response(304, "", {}, sep="\r\n"), ""),
    ]
    client, calls = _make_client(responses)

    first = client.get("pulls/42")
    second = client.get("pulls/42")
    third = client.get("pulls/42")

    assert first == RestResponse(status=200, data=pr_payload, etag='W/"abc123"', not_modified=False)
    assert second == RestResponse(status=304, data=pr_payload, etag='W/"abc123"', not_modified=True)
    assert third == RestResponse(status=304, data=pr_payload, etag='W/"abc123"', not_modified=True)
    assert calls[0] == ["gh", "api", "--include", "repos/octo/demo/pulls/42"]
    assert calls[1] == ["gh", "api", "--include", "repos/octo/demo/pulls/42", "-H", 'If-None-Match: W/"abc123"']
    assert calls[2] == ["gh", "api", "--include", "repos/octo/demo/pulls/42", "-H", 'If-None-Match: W/"abc123"']


def test_lf_separator_and_lowercase_etag_header_supported():
    responses = [
        subprocess.CompletedProcess([], 0, _http_response(200, {"id": 7}, {"etag": '"lower-1"'}, sep="\n"), ""),
        subprocess.CompletedProcess([], 0, "HTTP/1.1 304 Not Modified", ""),
    ]
    client, calls = _make_client(responses)

    first = client.get("issues/7")
    second = client.get("issues/7")

    assert first.etag == '"lower-1"'
    assert second.not_modified is True
    assert second.data == {"id": 7}
    assert "-H" in calls[1] and 'If-None-Match: "lower-1"' in calls[1]


def test_reads_target_rest_endpoints_of_the_client_repo_with_zero_graphql():
    responses = [subprocess.CompletedProcess([], 0, _http_response(200, {"ok": idx}), "") for idx in range(6)]
    client, calls = _make_client(responses)

    client.get("pulls/12")
    client.get("pulls?state=open&per_page=50")
    client.get("pulls/12/files?per_page=25")
    client.get("commits/deadbeef/check-runs?per_page=30")
    client.get("pulls/12/reviews?per_page=40")
    client.get("issues/99")

    expected_endpoints = [
        "repos/octo/demo/pulls/12",
        "repos/octo/demo/pulls?state=open&per_page=50",
        "repos/octo/demo/pulls/12/files?per_page=25",
        "repos/octo/demo/commits/deadbeef/check-runs?per_page=30",
        "repos/octo/demo/pulls/12/reviews?per_page=40",
        "repos/octo/demo/issues/99",
    ]
    assert [argv[3] for argv in calls] == expected_endpoints
    assert all(argv[:3] == ["gh", "api", "--include"] for argv in calls)
    assert all("graphql" not in " ".join(argv).lower() for argv in calls)


def test_missing_gh_raises_rest_client_error():
    client, calls = _make_client([], which_gh=None)
    with pytest.raises(RestClientError) as exc_info:
        client.get("pulls/5")
    assert exc_info.value.endpoint == "repos/octo/demo/pulls/5"
    assert exc_info.value.status is None
    assert "gh CLI not found" in exc_info.value.message
    assert calls == []


def test_timeout_and_os_error_raise_rest_client_error():
    client_timeout, _ = _make_client([subprocess.TimeoutExpired(["gh"], 15.0)])
    with pytest.raises(RestClientError) as timeout_exc:
        client_timeout.get("pulls/1")
    assert timeout_exc.value.status is None
    assert "timed out" in timeout_exc.value.message

    client_os, _ = _make_client([OSError(f"boom {SENTINEL_TOKEN}")])
    with pytest.raises(RestClientError) as os_exc:
        client_os.get("pulls/2")
    assert os_exc.value.status is None
    assert SENTINEL_TOKEN not in os_exc.value.message


@pytest.mark.parametrize("http_status", [404, 500])
def test_nonzero_exit_with_http_error_extracts_status_and_redacts_secrets(
    http_status: int, caplog: pytest.LogCaptureFixture
):
    caplog.set_level(logging.DEBUG)
    stdout = _http_response(http_status, {"message": RAW_BODY_MARKER, "token": SENTINEL_TOKEN})
    stderr = f"gh: HTTP {http_status} {AUTH_HEADER} {SENTINEL_TOKEN}"
    client, _ = _make_client([subprocess.CompletedProcess([], 1, stdout, stderr)])

    with pytest.raises(RestClientError) as exc_info:
        client.get("pulls/10")

    err = exc_info.value
    assert err.endpoint == "repos/octo/demo/pulls/10"
    assert err.status == http_status
    for text in (err.message, str(err), caplog.text):
        assert SENTINEL_TOKEN not in text
        assert AUTH_HEADER not in text
        assert RAW_BODY_MARKER not in text


def test_304_without_cache_and_malformed_json_raise_without_leaking_body(caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.DEBUG)
    client_304, _ = _make_client([subprocess.CompletedProcess([], 0, _http_response(304, ""), "")])
    with pytest.raises(RestClientError) as exc_304:
        client_304.get("pulls/3")
    assert exc_304.value.status == 304

    bad_body = f"not-json {RAW_BODY_MARKER} {SENTINEL_TOKEN}"
    client_json, _ = _make_client([subprocess.CompletedProcess([], 0, _http_response(200, bad_body), "")])
    with pytest.raises(RestClientError) as exc_json:
        client_json.get("pulls/4")
    assert exc_json.value.status == 200
    for text in (exc_json.value.message, caplog.text):
        assert RAW_BODY_MARKER not in text
        assert SENTINEL_TOKEN not in text


def test_successful_response_never_logs_raw_payload_or_tokens(caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.DEBUG)
    payload = {"number": 8, "body": f"{RAW_BODY_MARKER} {AUTH_HEADER} {SENTINEL_TOKEN}"}
    client, _ = _make_client([subprocess.CompletedProcess([], 0, _http_response(200, payload, {"ETag": '"e1"'}), "")])

    response = client.get("pulls/8")

    assert response.data == payload
    assert RAW_BODY_MARKER not in caplog.text
    assert SENTINEL_TOKEN not in caplog.text
    assert AUTH_HEADER not in caplog.text


def test_nonzero_exit_with_leading_blank_stderr_line_extracts_first_non_empty_line():
    client, _ = _make_client([subprocess.CompletedProcess([], 1, "", "\n\nreal error detail\nignored")])
    with pytest.raises(RestClientError) as exc_info:
        client.get("pulls/11")
    assert "real error detail" in exc_info.value.message
