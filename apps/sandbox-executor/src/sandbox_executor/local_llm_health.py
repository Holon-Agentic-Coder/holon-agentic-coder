import http.client
import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from sandbox_executor.local_llm import (
    ENV_LOCAL_BASE_URL,
    GATEWAY_HOST,
    HEALTH_SCHEMES,
    _authority,
    _default_fetch,
    _providers,
    rewrite_authority,
    shown_authority,
)
from sandbox_executor.local_llm_json import MalformedJSONError, parse_bounded_json

HEALTH_PATH = "/health"
HEALTH_TIMEOUT_SECONDS = 2.0
_CACHE_SECTION_KEYS = ("prefill_cache", "prefix_cache", "prompt_cache", "cache")
_CACHE_COUNT_KEYS = ("entries", "num_entries", "cached_entries", "cached_tokens", "tokens", "size")
_MEMORY_KEY_TOKENS = ("mem", "bytes", "mb", "gb")

Fetcher = Callable[[str, float], bytes | str]


@dataclass(frozen=True)
class GatewayHealth:
    url: str
    prefill_cache: str
    memory: dict[str, Any]
    max_output_tokens: int | None
    error: str | None = None
    max_prompt_tokens: int | None = None

    def cache_line(self) -> str:
        figures = " ".join(f"{key}={value}" for key, value in sorted(self.memory.items()))
        suffix = f" ({self.error})" if self.error else ""
        return f"prefill_cache={self.prefill_cache}{' ' + figures if figures else ''}{suffix}"


def _strict_int(value: Any) -> int | None:
    return None if isinstance(value, bool) or not isinstance(value, int) else value


def health_url(base_url: str, allow_list: Iterable[str] = ()) -> str | None:
    try:
        scheme = urlsplit(base_url).scheme.lower()
    except ValueError:  # why: unparseable is not probeable; the doctor names its source, never the value
        return None
    if scheme not in HEALTH_SCHEMES:
        return None
    authority = _authority(base_url)
    if authority is None or shown_authority(base_url) is None:
        return None
    if authority[0] == GATEWAY_HOST or rewrite_authority(base_url, allow_list) == base_url:
        return None
    parsed = urlsplit(base_url)
    host, port = authority  # why: rebuilt from host and port so userinfo never reaches the probe URL
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    return urlunsplit((parsed.scheme.lower(), netloc, HEALTH_PATH, "", ""))


def _numeric_figures(section: Any, prefix: str = "") -> dict[str, Any]:
    figures: dict[str, Any] = {}
    if not isinstance(section, dict):
        return figures
    for key, value in section.items():
        if isinstance(value, bool) or not isinstance(value, int | float):
            continue
        lowered = key.lower()
        if any(token in lowered for token in _MEMORY_KEY_TOKENS):
            figures[f"{prefix}{key}"] = value
    return figures


def _classify_cache_state(cache: dict[str, Any]) -> str:
    enabled = cache.get("enabled")
    counts = [
        cache[key]
        for key in _CACHE_COUNT_KEYS
        if isinstance(cache.get(key), int | float) and not isinstance(cache[key], bool)
    ]
    if enabled is False:
        return "off"
    if enabled is True or counts:
        return "warm" if any(count > 0 for count in counts) else "cold"
    return "unknown"


def parse_gateway_health(url: str, payload: Any) -> GatewayHealth:
    if not isinstance(payload, dict):
        return GatewayHealth(url, "unknown", {}, None, "unrecognised health response")
    cache = next((payload[key] for key in _CACHE_SECTION_KEYS if isinstance(payload.get(key), dict)), None)
    state = "unknown"
    memory = _numeric_figures(payload.get("memory"), "memory_")
    if cache is not None:
        memory.update(_numeric_figures(cache, "cache_"))
        state = _classify_cache_state(cache)
    defaults = payload.get("effective_defaults")
    defaults = defaults if isinstance(defaults, dict) else {}
    max_output = defaults.get("max_output_tokens")
    max_prompt = defaults.get("max_prompt_tokens", payload.get("max_prompt_tokens"))
    return GatewayHealth(url, state, memory, _strict_int(max_output), max_prompt_tokens=_strict_int(max_prompt))


def probe_gateway_health(
    base_url: str,
    fetch: Fetcher | None = None,
    allow_list: Iterable[str] = (),
    timeout: float = HEALTH_TIMEOUT_SECONDS,
) -> GatewayHealth | None:
    url = health_url(base_url, allow_list)
    if url is None:
        return None
    fetcher = fetch or _default_fetch
    try:
        raw = fetcher(url, timeout)
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    except (OSError, ValueError, http.client.HTTPException) as exc:
        return GatewayHealth(url, "unknown", {}, None, f"health probe failed: {exc}")
    try:
        payload = parse_bounded_json(text)  # why: deep nesting or a huge number is "unknown", never an exception
    except MalformedJSONError as exc:
        return GatewayHealth(url, "unknown", {}, None, f"health probe failed: {exc}")
    return parse_gateway_health(url, payload)


def host_base_urls(host_config: dict | None, env: Mapping[str, str] | None = None) -> list[str]:
    env = os.environ if env is None else env
    urls: list[str] = []
    for provider in _providers(host_config).values():
        base_url = provider.get("baseUrl")
        if base_url:
            urls.append(base_url)
    configured = env.get(ENV_LOCAL_BASE_URL, "").strip()
    if configured:
        urls.append(configured)
    return list(dict.fromkeys(urls))


def _unparseable_base_url(url: str) -> bool:
    stripped = url.strip()
    try:
        parsed = urlsplit(stripped)
        host = parsed.hostname
        _port = parsed.port
    except ValueError:
        return True
    if "://" not in stripped:
        return True
    return parsed.scheme.lower() in HEALTH_SCHEMES and not host


def unparseable_base_url_sources(host_config: dict | None, env: Mapping[str, str] | None = None) -> list[str]:
    env = os.environ if env is None else env
    sources: list[str] = []
    for name, provider in _providers(host_config).items():
        base_url = provider.get("baseUrl")
        if base_url and _unparseable_base_url(base_url):
            sources.append(f"host models.json provider {name!r} baseUrl")
    configured = env.get(ENV_LOCAL_BASE_URL, "").strip()
    if configured and _unparseable_base_url(configured):
        sources.append(ENV_LOCAL_BASE_URL)
    return sources


def host_gateways(
    host_config: dict | None,
    config: dict,
    env: Mapping[str, str] | None = None,
    allow_list: Iterable[str] = (),
) -> list[tuple[str, frozenset[str]]]:
    env = os.environ if env is None else env
    allow_list = tuple(allow_list)
    host_providers = _providers(host_config)
    configured = env.get(ENV_LOCAL_BASE_URL, "").strip()
    served_by: dict[str, set[str]] = {}
    for name, provider in _providers(config, "generated models.json").items():
        container_url = provider.get("baseUrl")
        host_provider = host_providers.get(name)
        host_url = host_provider.get("baseUrl") if host_provider else None
        if host_url and rewrite_authority(host_url, allow_list) == container_url:
            source = host_url
        elif configured:
            source = configured
        else:
            continue
        served_by.setdefault(source, set()).add(name)

    gateways: dict[str, tuple[str, set[str]]] = {}
    for base_url in host_base_urls(host_config, env):
        url = health_url(base_url, allow_list)
        if url is None:
            continue
        _first, names = gateways.setdefault(url, (base_url, set()))
        names.update(served_by.get(base_url, ()))
    return [(base_url, frozenset(names)) for base_url, names in gateways.values()]
