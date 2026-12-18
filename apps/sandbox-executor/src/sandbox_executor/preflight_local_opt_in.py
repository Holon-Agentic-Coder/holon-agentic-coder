from __future__ import annotations

import socket
from collections.abc import Callable, Mapping
from typing import Any, cast
from urllib.parse import urlsplit

from sandbox_executor import agent_capabilities, local_llm, local_llm_health
from sandbox_executor.agent_id import normalise_agent_id
from sandbox_executor.env_resolve import env_value

LOCAL_OPT_IN_HINT_PREFIX = "Host-local model mode requires an explicit opt-in: "
LOCAL_ENDPOINT_UNREACHABLE_HINT_PREFIX = "Host-local model endpoint could not be reached: "
_HTTPS_DEFAULT_PORT = 443
_HTTP_DEFAULT_PORT = 80


def _listed_in_env_models(model: str) -> bool:
    return any(entry.strip() == model.strip() for entry in env_value(local_llm.ENV_LOCAL_MODELS, "").split(","))


def missing_local_opt_in_hint(agent_id: str, model: str) -> str | None:
    if normalise_agent_id(agent_id) != "pi":
        return None
    if local_llm.local_llm_requested():
        return None
    if agent_capabilities.is_valid_model_for_runner("pi", model):
        return None
    try:
        config = local_llm.host_models_json()
    except local_llm.LocalLLMConfigError:
        # why: a broken host config keeps the legacy probe behaviour instead of failing the launch on a hint
        return None
    if model.strip() not in local_llm.model_ids(config) and not _listed_in_env_models(model):
        return None
    return (
        f"{LOCAL_OPT_IN_HINT_PREFIX}model '{model}' is host-local and no provider quota can be checked; "
        f"set HOLON_LOCAL_LLM=1 for this launch."
    )


def _endpoint_address(url: str) -> tuple[str, int] | None:
    stripped = url.strip()
    authority = local_llm._authority(stripped)
    if authority is None:
        return None
    host, port = authority
    if port is not None:
        return host, port
    secure = urlsplit(stripped).scheme.lower() == "https"
    return host, _HTTPS_DEFAULT_PORT if secure else _HTTP_DEFAULT_PORT


def _connectivity_phrase(exc: Exception) -> str:
    # why: the outage wait only recognises connectivity text, so a restarting local server must read as one
    if isinstance(exc, ConnectionRefusedError):
        return "connection refused"
    if isinstance(exc, TimeoutError):
        return "connection timed out"
    if isinstance(exc, (socket.gaierror, ValueError)):
        return "could not resolve host"
    if isinstance(exc, ConnectionResetError):
        return "connection reset"
    return f"network is unreachable: {exc}"


def _first_unreachable(urls: list[str], connect: Callable[..., Any]) -> tuple[str, Exception] | None:
    for url in urls:
        address = _endpoint_address(url)
        if address is None:
            continue
        try:
            connect(address, timeout=local_llm_health.HEALTH_TIMEOUT_SECONDS).close()
        except (OSError, ValueError) as exc:
            return url, exc
    return None


def _endpoints_serving(host_config: Mapping[str, Any] | None, model: str) -> list[str]:
    override = local_llm_health.host_base_urls(None)
    if override:
        return override
    serving = local_llm.providers_listing_model(host_config, model)
    if not serving:
        return []
    providers = local_llm.validate_models_config(host_config).get("providers") or {}
    base_urls = (providers[name].get("baseUrl") for name in serving)
    return list(dict.fromkeys(url for url in base_urls if url))


def unreachable_local_endpoint_hint(agent_id: str, model: str, connect: Callable[..., Any] | None = None) -> str | None:
    if normalise_agent_id(agent_id) != "pi" or not local_llm.local_llm_requested():
        return None
    try:
        host_config = cast("dict | None", local_llm.host_models_json())
    except local_llm.LocalLLMConfigError:
        return None
    # why: resolved per call so a patched socket.create_connection reaches the check; a default binds at import
    unreachable = _first_unreachable(_endpoints_serving(host_config, model), connect or socket.create_connection)
    if unreachable is None:
        return None
    url, exc = unreachable
    return (
        f"{LOCAL_ENDPOINT_UNREACHABLE_HINT_PREFIX}model {model!r} is served at {local_llm.redact_url(url)} "
        f"({_connectivity_phrase(exc)}, {type(exc).__name__}); "
        "start the local model server or correct HOLON_LOCAL_BASE_URL."
    )
