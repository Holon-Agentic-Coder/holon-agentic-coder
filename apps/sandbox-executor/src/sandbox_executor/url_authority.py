import ipaddress
import re
from urllib.parse import urlsplit

_URL_DELIMITERS = "/?#"

_URL_AUTHORITY_START_RE = re.compile(r"(?<![A-Za-z0-9+.-])(?:([A-Za-z][A-Za-z0-9+.-]*):)?//")


# why: anchored on the start, so a `//` later in a path or password never makes a schemeless value an authority.
def starts_with_url_authority(value: str) -> bool:
    return _URL_AUTHORITY_START_RE.match(value) is not None


def _first_delimiter(text: str, start: int = 0) -> int:
    hits = [i for i in (text.find(c, start) for c in _URL_DELIMITERS) if i >= 0]
    return min(hits, default=len(text))


# why: a password may hold a raw `/`, `?` or `#`, which ends the authority early for urlsplit.
def url_userinfo_end(rest: str) -> int | None:
    authority = rest[: _first_delimiter(rest)]
    if "@" in authority:
        return authority.rindex("@")
    _, colon, tail = authority.partition(":")
    if not colon or not tail or tail.isdigit() or authority.startswith("["):
        return None
    at = rest.find("@", len(authority))
    if at < 0:
        return None
    while (nxt := rest.find("@", at + 1, _first_delimiter(rest, at + 1))) >= 0:
        at = nxt
    if _first_delimiter(rest, at + 1) == at + 1:
        return None
    return at


_HOST_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_HOST_NAME_RE = re.compile(rf"{_HOST_LABEL}(?:\.{_HOST_LABEL})*\.?")


def _bracketed_host_port(authority: str) -> tuple[str, str] | None:
    host, bracket, port = authority[1:].partition("]")
    if not bracket or (port and not port.startswith(":")):
        return None
    try:
        ipaddress.IPv6Address(host)
    except ValueError:
        return None
    return host, port[1:]


def _named_host_port(authority: str) -> tuple[str, str] | None:
    host, _, port = authority.partition(":")
    if not host or len(host) > 253 or not _HOST_NAME_RE.fullmatch(host):
        return None
    return host, port


def _urlsplit_agrees(spliced_url: str, url: str, host: str, port: str) -> bool:
    try:
        readings = {(parts.hostname, parts.port) for parts in (urlsplit(spliced_url), urlsplit(url))}
    except ValueError:
        return False
    return readings == {(host, int(port) if port else None)}


# why: a message may show the authority only when no `@` is left and urlsplit agrees, so no credential boundary is
# why: ambiguous; otherwise the caller names the variable only.
def trusted_url_authority(value: str) -> str | None:
    url = value.strip()
    url = url if starts_with_url_authority(url) else f"//{url}"
    head, sep, rest = url.partition("//")
    at = url_userinfo_end(rest)
    tail = rest[at + 1 :] if at is not None else rest
    if "@" in tail:
        return None
    authority = tail[: _first_delimiter(tail)].lower()
    host_port = _bracketed_host_port(authority) if authority.startswith("[") else _named_host_port(authority)
    if host_port is None:
        return None
    host, port = host_port
    if port and not (port.isdigit() and 0 < int(port) <= 65535):
        return None
    if not _urlsplit_agrees(head + sep + tail, url, host, port):
        return None
    return authority
