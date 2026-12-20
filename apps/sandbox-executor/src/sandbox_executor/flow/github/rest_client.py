from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.redaction import redact_agent_secrets

logger = logging.getLogger(__name__)

_STATUS_LINE_RE = re.compile(r"^HTTP/\S+\s+(\d{3})(?:\s|$)")
_AUTH_HEADER_RE = re.compile(r"(?i)\bauthorization\s*:\s*[^\r\n]+")

RunCallable = Callable[..., subprocess.CompletedProcess[str]]


def _sanitize_error_text(text: str) -> str:
    masked = _AUTH_HEADER_RE.sub("Authorization: *******", text.strip())
    return redact_agent_secrets(masked)


class RestClientError(RuntimeError):
    def __init__(self, endpoint: str, status: int | None, message: str) -> None:
        self.endpoint = endpoint
        self.status = status
        self.message = _sanitize_error_text(message)
        super().__init__(self.message)


@dataclass(frozen=True)
class RestResponse:
    status: int
    data: Any
    etag: str | None
    not_modified: bool


@dataclass(frozen=True)
class RestClientConfig:
    which: Callable[[str], str | None] | None = shutil.which
    env: Mapping[str, str] | None = None
    cwd: str | None = None
    timeout: float = 30.0


@dataclass(frozen=True)
class _CacheEntry:
    data: Any
    etag: str | None


def _split_headers_and_body(raw_output: str) -> tuple[str, str] | None:
    crlf_index = raw_output.find("\r\n\r\n")
    lf_index = raw_output.find("\n\n")
    candidates = [(idx, length) for idx, length in ((crlf_index, 4), (lf_index, 2)) if idx != -1]
    if candidates:
        split_at, sep_len = min(candidates, key=lambda item: item[0])
        return raw_output[:split_at], raw_output[split_at + sep_len :]
    stripped = raw_output.lstrip()
    if stripped.startswith("HTTP/"):
        return stripped, ""
    return None


def _parse_status_and_headers(header_block: str) -> tuple[int, dict[str, str]] | None:
    lines = [line for line in header_block.splitlines() if line.strip()]
    if not lines:
        return None
    status_match = _STATUS_LINE_RE.match(lines[0].strip())
    if status_match is None:
        return None
    status = int(status_match.group(1))
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if sep:
            headers[name.strip().lower()] = value.strip()
    return status, headers


def _extract_status_or_none(raw_output: str) -> int | None:
    parts = _split_headers_and_body(raw_output)
    if parts is None:
        return None
    parsed = _parse_status_and_headers(parts[0])
    return parsed[0] if parsed is not None else None


class RestClient:
    def __init__(
        self,
        owner: str,
        repo: str,
        run: RunCallable = subprocess.run,
        config: RestClientConfig | None = None,
    ) -> None:
        self._owner = owner
        self._repo = repo
        self._run = run
        self._config = config or RestClientConfig()
        self._cache: dict[str, _CacheEntry] = {}

    def get_pr(self, number: int) -> RestResponse:
        return self._request(f"repos/{self._owner}/{self._repo}/pulls/{number}")

    def list_open_prs(self, per_page: int = 100) -> RestResponse:
        return self._request(f"repos/{self._owner}/{self._repo}/pulls?state=open&per_page={per_page}")

    def get_pr_files(self, number: int, per_page: int = 100) -> RestResponse:
        return self._request(f"repos/{self._owner}/{self._repo}/pulls/{number}/files?per_page={per_page}")

    def get_check_runs(self, ref: str, per_page: int = 100) -> RestResponse:
        return self._request(f"repos/{self._owner}/{self._repo}/commits/{ref}/check-runs?per_page={per_page}")

    def get_pr_reviews(self, number: int, per_page: int = 100) -> RestResponse:
        return self._request(f"repos/{self._owner}/{self._repo}/pulls/{number}/reviews?per_page={per_page}")

    def get_issue(self, number: int) -> RestResponse:
        return self._request(f"repos/{self._owner}/{self._repo}/issues/{number}")

    def _build_argv(self, endpoint: str) -> list[str]:
        argv = ["gh", "api", "--include", endpoint]
        cached = self._cache.get(endpoint)
        if cached is not None and cached.etag:
            argv.extend(["-H", f"If-None-Match: {cached.etag}"])
        return argv

    def _invoke_gh(self, endpoint: str, argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if self._config.which is not None and self._config.which("gh") is None:
            logger.warning("rest_request_error endpoint=%s category=gh_missing", endpoint)
            raise RestClientError(endpoint, None, "gh CLI not found")
        try:
            return self._run(
                list(argv),
                capture_output=True,
                text=True,
                check=False,
                timeout=self._config.timeout,
                cwd=self._config.cwd,
                env=self._config.env,
            )
        except subprocess.TimeoutExpired as exc:
            logger.warning("rest_request_error endpoint=%s category=timeout", endpoint)
            raise RestClientError(endpoint, None, f"gh api timed out after {self._config.timeout}s") from exc
        except OSError as exc:
            logger.warning("rest_request_error endpoint=%s category=os_error", endpoint)
            raise RestClientError(endpoint, None, f"gh api execution error: {exc}") from exc

    def _handle_not_modified(self, endpoint: str) -> RestResponse:
        cached = self._cache.get(endpoint)
        if cached is None:
            logger.warning("rest_request_error endpoint=%s status=304 category=cache_miss", endpoint)
            raise RestClientError(endpoint, 304, "received 304 Not Modified without cached payload")
        logger.debug("rest_request_ok endpoint=%s status=304 not_modified=True", endpoint)
        return RestResponse(status=304, data=cached.data, etag=cached.etag, not_modified=True)

    def _parse_json_body(self, endpoint: str, status: int, body: str) -> Any:
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            logger.warning("rest_request_error endpoint=%s status=%s category=invalid_json", endpoint, status)
            raise RestClientError(endpoint, status, "invalid JSON response body") from exc

    def _request(self, endpoint: str) -> RestResponse:
        result = self._invoke_gh(endpoint, self._build_argv(endpoint))
        if result.returncode != 0:
            status = _extract_status_or_none(result.stdout or "")
            category = "http_error" if status is not None else "command_error"
            logger.warning("rest_request_error endpoint=%s status=%s category=%s", endpoint, status, category)
            detail = (
                (result.stderr or "").splitlines()[0]
                if (result.stderr or "").strip()
                else f"exit code {result.returncode}"
            )
            prefix = f"gh api failed with HTTP {status}" if status is not None else "gh api failed"
            raise RestClientError(endpoint, status, f"{prefix}: {detail}")

        parts = _split_headers_and_body(result.stdout or "")
        if parts is None:
            logger.warning("rest_request_error endpoint=%s category=malformed_response", endpoint)
            raise RestClientError(endpoint, None, "malformed HTTP response")

        parsed = _parse_status_and_headers(parts[0])
        if parsed is None:
            logger.warning("rest_request_error endpoint=%s category=malformed_status", endpoint)
            raise RestClientError(endpoint, None, "malformed HTTP status line")

        status, headers = parsed
        if status == 304:
            return self._handle_not_modified(endpoint)
        if not (200 <= status < 300):
            logger.warning("rest_request_error endpoint=%s status=%s category=unexpected_status", endpoint, status)
            raise RestClientError(endpoint, status, f"unexpected HTTP status {status}")

        data = self._parse_json_body(endpoint, status, parts[1])
        etag = headers.get("etag")
        self._cache[endpoint] = _CacheEntry(data=data, etag=etag)
        logger.debug("rest_request_ok endpoint=%s status=%s not_modified=False", endpoint, status)
        return RestResponse(status=status, data=data, etag=etag, not_modified=False)
