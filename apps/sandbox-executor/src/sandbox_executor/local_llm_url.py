import ipaddress
import logging
import re
from collections.abc import Iterable
from urllib.parse import urlsplit, urlunsplit

from sandbox_executor.url_authority import starts_with_url_authority, trusted_url_authority, url_userinfo_end

logger = logging.getLogger("sandbox_executor.local_llm")

GATEWAY_HOST = "host.docker.internal"

_LOCAL_HOST_NAMES = frozenset({"localhost", "localhost.", "localhost.localdomain"})
_USERINFO_MARKER = "***@"
_WITHHELD_HOST = "***"
_URL_DELIMITERS_RE = re.compile(r"[/?#]")
_QUERY_OR_FRAGMENT_RE = re.compile(r"[?#]")


def _is_local_host(host: str) -> bool:
    if host in _LOCAL_HOST_NAMES:
        return True
    try:
        address = ipaddress.ip_address(host)  # why: all of 127.0.0.0/8 and ::1 count, not just 127.0.0.1
    except ValueError:
        return False
    return address.is_loopback or address.is_unspecified


def shown_authority(url: str) -> str | None:
    shown = trusted_url_authority(url)
    if shown is None:
        return None
    stripped = url.strip()
    rest = stripped[len(_lead(stripped)) :]
    userinfo_end = url_userinfo_end(rest)
    if userinfo_end is not None and _URL_DELIMITERS_RE.search(rest[:userinfo_end]):
        return None
    return shown


def _lead(url: str) -> str:
    if not starts_with_url_authority(url):
        return ""
    return url[: url.index("//") + 2]


def redact_url(url: str) -> str:
    stripped = url.strip()
    lead = _lead(stripped)
    if shown_authority(stripped) is None:
        return lead + _WITHHELD_HOST
    rest = stripped[len(lead) :]
    userinfo_end = url_userinfo_end(rest)
    marker, tail = (_USERINFO_MARKER, rest[userinfo_end + 1 :]) if userinfo_end is not None else ("", rest)
    return lead + marker + _QUERY_OR_FRAGMENT_RE.split(tail, maxsplit=1)[0]


def _authority(url: str) -> tuple[str, int | None] | None:
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        if not parsed.scheme or not host:
            return None
        return host, parsed.port
    except ValueError:
        logger.warning("Ignoring a base URL with an invalid port or host (value withheld).")
        return None


def rewrite_authority(url: str, allow_list: Iterable[str] = ()) -> str:
    allowed = {entry.lower() for entry in allow_list}
    authority = _authority(url)
    if authority is None:
        logger.warning("Ignoring an unparseable base URL during host-local rewrite (value withheld).")
        return url

    host, port = authority
    if host == GATEWAY_HOST:
        return url
    if _is_local_host(host) or host in allowed or (port is not None and f"{host}:{port}" in allowed):
        netloc = GATEWAY_HOST if port is None else f"{GATEWAY_HOST}:{port}"
        try:
            parsed = urlsplit(url)
            return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))
        except ValueError:
            return url
    return url
