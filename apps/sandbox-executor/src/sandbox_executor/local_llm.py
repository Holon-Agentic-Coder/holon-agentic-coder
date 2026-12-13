import copy
import ipaddress
import json
import logging
import os
import re
import urllib.error
import urllib.request
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import partial
from typing import Any, NoReturn, NotRequired, TypedDict
from urllib.parse import urlsplit, urlunsplit

from sandbox_executor.env_resolve import env_flag, env_value
from sandbox_executor.local_llm_json import (
    MAX_JSON_INT_DIGITS,
    MalformedJSONError,
    is_utf8_text,
    parse_bounded_json,
)
from sandbox_executor.url_authority import starts_with_url_authority, trusted_url_authority, url_userinfo_end

logger = logging.getLogger(__name__)

ENV_LOCAL_MODE = "HOLON_LOCAL_LLM"  # why: opt-in only; never inferred from a base URL in a config file
ENV_LOCAL_BASE_URL = "HOLON_LOCAL_BASE_URL"
ENV_LOCAL_PROVIDER = "HOLON_LOCAL_PROVIDER"
ENV_LOCAL_MODELS = "HOLON_LOCAL_MODELS"
ENV_AGENT_PROVIDER = "HOLON_AGENT_PROVIDER"
ENV_HOST_LOCAL_HOSTS = "HOLON_HOST_LOCAL_HOSTS"
ENV_PI_AGENT_DIR = "PI_CODING_AGENT_DIR"
ENV_REASONING_MODE = "HOLON_REASONING_MODE"
ENV_CONTEXT_RESERVE_TOKENS = "HOLON_CONTEXT_RESERVE_TOKENS"
ENV_LOCAL_CONTEXT_WINDOW = "HOLON_LOCAL_CONTEXT_WINDOW"  # why: synthesis never guesses a missing contextWindow
DEFAULT_CONTEXT_RESERVE_TOKENS = 4096
MAX_SYNTHESISED_OUTPUT_TOKENS = 16384
REASONING_MODES = ("off", "minimal", "low", "medium", "high")
DEFAULT_REASONING_MODE = "off"
TEXT_SETTINGS = (  # why: each setting must be encodable as UTF-8
    ENV_LOCAL_BASE_URL,
    ENV_LOCAL_PROVIDER,
    ENV_AGENT_PROVIDER,
    ENV_LOCAL_MODELS,
    ENV_HOST_LOCAL_HOSTS,
    ENV_REASONING_MODE,
    ENV_CONTEXT_RESERVE_TOKENS,
    ENV_LOCAL_CONTEXT_WINDOW,
)

GATEWAY_HOST = "host.docker.internal"
CONTAINER_AGENT_DIR = "/home/holon/.holon-pi-agent"

_LOCAL_HOST_NAMES = frozenset({"localhost", "localhost.", "localhost.localdomain"})
_PI_AGENT_DIR_CANDIDATES = (".pi/agent", ".config/pi")
_SYNTHESISED_API_PROTOCOL = "openai-completions"
_SYNTHESISED_API_KEY = "holon-local"
_SYNTHESISED_OUTPUT_WINDOW_DIVISOR = 4
_AGENT_DIR_MODE = 0o777
_SHARED_JSON_MODE = 0o644
_PROVIDER_STRING_FIELDS = ("baseUrl", "apiKey", "api")
_MODEL_TOKEN_FIELDS = ("contextWindow", "maxTokens")
_MEMORY_KEY_TOKENS = ("mem", "bytes", "mb", "gb")
_HTTP_SCHEME_PREFIX_RE = re.compile(r"^https?://")
_QUERY_OR_FRAGMENT_RE = re.compile(r"[?#]")


class LocalLLMConfigError(ValueError):
    pass


def check_text_settings(env: Mapping[str, str] | None = None) -> None:
    env = os.environ if env is None else env
    for name in TEXT_SETTINGS:
        if not is_utf8_text(env.get(name, "")):
            raise LocalLLMConfigError(  # why: name the variable only, never the value
                f"{name} is not valid UTF-8 text (a lone surrogate or a non-UTF-8 byte); value withheld."
            )


def normalize_agent_id(agent_id: str) -> str:
    from sandbox_executor.agent_id import normalise_agent_id

    return normalise_agent_id(agent_id)


local_llm_requested = partial(env_flag, ENV_LOCAL_MODE)


def host_local_allow_list() -> set[str]:
    raw = env_value(ENV_HOST_LOCAL_HOSTS, "")
    if not is_utf8_text(raw):
        raise LocalLLMConfigError(  # why: name the variable only, never the value
            f"{ENV_HOST_LOCAL_HOSTS} is not valid UTF-8 text (a lone surrogate or a non-UTF-8 byte); value withheld."
        )
    allow = set()
    for entry in raw.split(","):
        cleaned = entry.strip().lower()
        if not cleaned:
            continue
        cleaned = _HTTP_SCHEME_PREFIX_RE.sub("", cleaned)
        cleaned = cleaned.split("/")[0].strip()
        if cleaned:
            allow.add(cleaned)
    return allow


def _is_local_host(host: str) -> bool:
    if host in _LOCAL_HOST_NAMES:
        return True
    try:
        address = ipaddress.ip_address(host)  # why: all of 127.0.0.0/8 and ::1 count, not just 127.0.0.1
    except ValueError:
        return False
    return address.is_loopback or address.is_unspecified


_USERINFO_MARKER = "***@"
_WITHHELD_HOST = "***"
_URL_DELIMITERS_RE = re.compile(r"[/?#]")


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


def pi_agent_dirs() -> list[str]:
    candidates = []
    env_dir = env_value(ENV_PI_AGENT_DIR, "").strip()
    if env_dir:
        candidates.append(os.path.expanduser(env_dir))
    home = os.path.expanduser("~")
    for rel in _PI_AGENT_DIR_CANDIDATES:
        path = os.path.join(home, *rel.split("/"))
        if path not in candidates:
            candidates.append(path)
    return candidates


MODELS_JSON_MAX_BYTES = 1 << 20  # why: a corrupt or hostile document is rejected cleanly, never uncaught
MAX_TOKEN_COUNT = 2**31 - 1


class ModelEntry(TypedDict):
    id: str
    contextWindow: NotRequired[int]
    maxTokens: NotRequired[int]
    reasoning: NotRequired[bool | str]


class ProviderEntry(TypedDict, total=False):
    baseUrl: str
    apiKey: str
    api: str
    models: list[ModelEntry]


class ModelsConfig(TypedDict, total=False):
    providers: dict[str, ProviderEntry]


def _validate_model_entry(provider_location: str, index: int, entry: Any) -> None:
    location = f"{provider_location} models[{index}]"
    if not isinstance(entry, dict):
        raise LocalLLMConfigError(f"{location} must be an object.")
    model_id = entry.get("id")
    if not isinstance(model_id, str) or not model_id.strip():
        raise LocalLLMConfigError(f"{location} field 'id' must be a non-empty string.")
    if not is_utf8_text(model_id):
        raise LocalLLMConfigError(f"{location} field 'id' is not valid UTF-8 text.")
    model_location = f"{provider_location} model {model_id!r}"
    for key in _MODEL_TOKEN_FIELDS:
        if key in entry and (
            isinstance((value := entry[key]), bool) or not isinstance(value, int) or not 0 < value <= MAX_TOKEN_COUNT
        ):
            raise LocalLLMConfigError(
                f"{model_location} field {key!r} must be a positive integer of at most {MAX_TOKEN_COUNT}."
            )
    if "reasoning" in entry and not isinstance(entry["reasoning"], bool | str):
        raise LocalLLMConfigError(f"{model_location} field 'reasoning' must be a boolean or a string.")
    if isinstance(entry.get("reasoning"), str) and not is_utf8_text(entry["reasoning"]):
        raise LocalLLMConfigError(f"{model_location} field 'reasoning' is not valid UTF-8 text.")


def _validate_provider_entry(source: str, name: str, provider: Any) -> None:
    if not is_utf8_text(name):
        raise LocalLLMConfigError(f"{source}: a provider name is not valid UTF-8 text.")
    provider_location = f"{source}: provider {name!r}"
    if not isinstance(provider, dict):
        raise LocalLLMConfigError(f"{provider_location} must be an object.")
    for key in _PROVIDER_STRING_FIELDS:
        if key in provider and not isinstance(provider[key], str):
            raise LocalLLMConfigError(f"{provider_location} field {key!r} must be a string.")
        if key in provider and not is_utf8_text(provider[key]):
            raise LocalLLMConfigError(f"{provider_location} field {key!r} is not valid UTF-8 text.")
    models = provider.get("models")
    if models is None:
        return
    if not isinstance(models, list):
        raise LocalLLMConfigError(f"{provider_location} field 'models' must be a list.")
    for index, entry in enumerate(models):
        _validate_model_entry(provider_location, index, entry)


def validate_models_config(data: Any, source: str = "models.json") -> ModelsConfig:
    if not isinstance(data, dict):
        raise LocalLLMConfigError(f"{source}: the top level must be a JSON object.")
    providers = data.get("providers")
    if providers is None:
        return data  # type: ignore[return-value]
    if not isinstance(providers, dict):
        raise LocalLLMConfigError(f"{source}: 'providers' must be an object of provider entries.")
    for name, provider in providers.items():
        _validate_provider_entry(source, name, provider)
    return data  # type: ignore[return-value]


def load_models_json(path: str) -> ModelsConfig:
    shown = path.encode("utf-8", "backslashreplace").decode("utf-8")
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MODELS_JSON_MAX_BYTES + 1)
    except OSError as exc:
        raise LocalLLMConfigError(f"Could not read {shown} ({type(exc).__name__}).") from None
    if len(raw) > MODELS_JSON_MAX_BYTES:
        raise LocalLLMConfigError(f"{shown} exceeds {MODELS_JSON_MAX_BYTES} bytes.")
    try:
        data = parse_bounded_json(raw)
    except MalformedJSONError as exc:
        raise LocalLLMConfigError(f"{shown} is not valid JSON: {exc}.") from None
    return validate_models_config(data, shown)


def host_models_json() -> ModelsConfig | None:
    for agent_dir in pi_agent_dirs():
        path = os.path.join(agent_dir, "models.json")
        if os.path.isfile(path):
            return load_models_json(path)
    return None


def _providers(config: Mapping[str, Any] | None, source: str = "models.json") -> dict[str, ProviderEntry]:
    if not config:
        return {}
    return validate_models_config(config, source).get("providers") or {}


def _synthesized_config(allow_list: Iterable[str]) -> dict:
    base_url = env_value(ENV_LOCAL_BASE_URL, "").strip()
    if not base_url:
        raise LocalLLMConfigError(
            f"{ENV_LOCAL_MODE} is enabled but no endpoint is known. Either keep a models.json in the host pi agent "
            f"directory (~/.pi/agent/models.json), or set {ENV_LOCAL_BASE_URL} (for example "
            f"http://localhost:11434/v1) together with {ENV_LOCAL_MODELS} (comma-separated model ids)."
        )
    model_ids = [entry.strip() for entry in env_value(ENV_LOCAL_MODELS, "").split(",") if entry.strip()]
    if not model_ids:
        raise LocalLLMConfigError(
            f"{ENV_LOCAL_BASE_URL} is set but no model ids were declared; set {ENV_LOCAL_MODELS} with at least one "
            "model id served by that endpoint."
        )
    provider = env_value(ENV_LOCAL_PROVIDER, "").strip() or env_value(ENV_AGENT_PROVIDER, "").strip() or "local"
    rewritten = rewrite_authority(base_url, allow_list)
    auth = _authority(rewritten)
    if auth is None:  # why: an unparseable value has no userinfo boundary to mask, so never echo it
        raise LocalLLMConfigError(f"The configured {ENV_LOCAL_BASE_URL} is not a valid URL; ignoring it.")
    if auth[0] != GATEWAY_HOST:
        shown = shown_authority(base_url)
        target = f"host {shown}" if shown else "host withheld: no unambiguous userinfo boundary"
        raise LocalLLMConfigError(
            f"The configured {ENV_LOCAL_BASE_URL} ({target}) is neither a loopback address nor in "
            f"{ENV_HOST_LOCAL_HOSTS}."
        )
    return {
        "providers": {
            provider: {
                "baseUrl": rewritten,
                "api": _SYNTHESISED_API_PROTOCOL,
                "apiKey": _SYNTHESISED_API_KEY,
                "models": [{"id": model_id} for model_id in model_ids],
            },
        },
    }


def build_container_config(host_config: dict | None, allow_list: Iterable[str] = ()) -> dict:
    if host_config is None or not _providers(host_config):
        return _synthesized_config(allow_list)

    config = copy.deepcopy(host_config)
    providers = _providers(config)

    kept: dict[str, ProviderEntry] = {}
    dropped: list[str] = []
    for name, provider in providers.items():
        base_url = provider.get("baseUrl")
        if not base_url:
            dropped.append(name)
            continue
        rewritten = rewrite_authority(base_url, allow_list)
        authority = _authority(rewritten)
        is_gateway_reachable = authority is not None and authority[0] == GATEWAY_HOST
        if not is_gateway_reachable:
            dropped.append(name)
            continue
        if rewritten != base_url:
            logger.info(
                "Rewrote provider %r baseUrl host for sandbox reachability: %s -> %s",
                name,
                shown_authority(base_url) or "<withheld>",
                shown_authority(rewritten) or "<withheld>",
            )
        provider["baseUrl"] = rewritten
        if not provider.get("apiKey"):
            provider["apiKey"] = _SYNTHESISED_API_KEY
        kept[name] = provider

    if not kept:
        logger.warning(
            "No host-local provider found among %s; falling back to the synthesized endpoint",
            ", ".join(sorted(providers)) or "<none>",
        )
        return _synthesized_config(allow_list)

    if dropped:
        logger.info("Excluded non-local provider(s) from the sandbox config: %s", ", ".join(sorted(dropped)))
    config["providers"] = kept
    return config


@dataclass(frozen=True)
class ModelEnvelope:
    provider: str
    model_id: str
    context_window: int
    max_tokens: int
    max_tokens_source: str
    reasoning: str
    reasoning_source: str

    def envelope_line(self) -> str:
        return (
            f"model={self.model_id} context={self.context_window} max_tokens={self.max_tokens} "
            f"source={self.max_tokens_source}"
        )

    def reasoning_line(self) -> str:
        return f"reasoning={self.reasoning} source={self.reasoning_source}"


def _env_int(env: Mapping[str, str], name: str) -> int | None:
    raw = env.get(name, "").strip()
    if not raw:
        return None
    if len(raw.lstrip("+-")) > MAX_JSON_INT_DIGITS:
        raise LocalLLMConfigError(f"{name} must be a positive integer of at most {MAX_TOKEN_COUNT}.")
    try:
        value = int(raw)
    except ValueError:  # why: name the variable only so a misplaced credential reaches no message
        raise LocalLLMConfigError(f"{name} is not an integer; it must be a positive integer.") from None
    if not 0 < value <= MAX_TOKEN_COUNT:
        raise LocalLLMConfigError(f"{name} must be a positive integer of at most {MAX_TOKEN_COUNT}.")
    return value


def _resolve_reasoning(env: Mapping[str, str], entry: ModelEntry) -> tuple[str, str]:
    raw_env = env.get(ENV_REASONING_MODE, "").strip().lower()
    if raw_env and raw_env not in REASONING_MODES:
        raise LocalLLMConfigError(
            f"{ENV_REASONING_MODE} is not a supported reasoning mode; use one of {', '.join(REASONING_MODES)}."
        )
    host = entry.get("reasoning")
    if host is False:  # why: a model that never thinks may not get a thinking level
        if raw_env and raw_env != "off":
            logger.warning(
                "Ignoring %s=%s for model %r: its host entry declares reasoning: false; keeping reasoning off.",
                ENV_REASONING_MODE,
                raw_env,
                entry.get("id"),
            )
        return "off", "host"
    if raw_env:
        return raw_env, "env"
    if isinstance(host, str) and host.strip():
        mode = host.strip().lower()
        if mode not in REASONING_MODES:
            raise LocalLLMConfigError(
                f"Model {entry.get('id')!r} declares an unsupported reasoning mode; use one of "
                f"{', '.join(REASONING_MODES)} or set {ENV_REASONING_MODE}."
            )
        return mode, "host"
    return DEFAULT_REASONING_MODE, "default"


def _resolve_context_window(entry: ModelEntry, fallback_window: int | None) -> int:
    if "contextWindow" in entry:
        return entry["contextWindow"]
    if fallback_window is not None:
        entry["contextWindow"] = fallback_window
        return fallback_window
    raise LocalLLMConfigError(
        f"Model {entry['id']!r} declares no contextWindow, so maxTokens cannot be checked or synthesised. "
        f"Add contextWindow to the model entry or set {ENV_LOCAL_CONTEXT_WINDOW}."
    )


def _resolve_max_tokens(entry: ModelEntry, context_window: int, reserve: int) -> tuple[int, str]:
    model_id = entry["id"]
    ceiling = context_window - reserve
    if "maxTokens" in entry:
        max_tokens = entry["maxTokens"]
        source = "host"
    else:
        max_tokens = min(MAX_SYNTHESISED_OUTPUT_TOKENS, context_window // _SYNTHESISED_OUTPUT_WINDOW_DIVISOR)
        source = "synthesised"
    if max_tokens > ceiling:
        raise LocalLLMConfigError(
            f"Model {model_id!r} maxTokens={max_tokens} ({source}) exceeds contextWindow {context_window} minus the "
            f"{reserve}-token reserve ({ENV_CONTEXT_RESERVE_TOKENS}); lower maxTokens or the reserve."
        )
    if source == "synthesised":
        entry["maxTokens"] = max_tokens
        logger.info(
            "Model %r: maxTokens=%d synthesised as min(%d, contextWindow %d // 4): absent in host config",
            model_id,
            max_tokens,
            MAX_SYNTHESISED_OUTPUT_TOKENS,
            context_window,
        )
    return max_tokens, source


def apply_model_envelope(config: dict, env: Mapping[str, str] | None = None) -> list[ModelEnvelope]:
    env = os.environ if env is None else env
    providers = _providers(config, "generated models.json")
    configured_reserve = _env_int(env, ENV_CONTEXT_RESERVE_TOKENS)
    reserve = DEFAULT_CONTEXT_RESERVE_TOKENS if configured_reserve is None else configured_reserve
    fallback_window = _env_int(env, ENV_LOCAL_CONTEXT_WINDOW)
    envelopes: list[ModelEnvelope] = []
    for provider_name, provider in providers.items():
        for entry in provider.get("models") or []:
            model_id = entry["id"]
            window = _resolve_context_window(entry, fallback_window)
            max_tokens, source = _resolve_max_tokens(entry, window, reserve)
            mode, mode_source = _resolve_reasoning(env, entry)
            entry["reasoning"] = mode != "off"
            logger.info("Model %r: reasoning=%s source=%s", model_id, mode, mode_source)
            envelopes.append(
                ModelEnvelope(
                    provider=provider_name,
                    model_id=model_id,
                    context_window=window,
                    max_tokens=max_tokens,
                    max_tokens_source=source,
                    reasoning=mode,
                    reasoning_source=mode_source,
                )
            )
    return envelopes


def build_envelope_config(
    host_config: dict | None, allow_list: Iterable[str] = (), env: Mapping[str, str] | None = None
) -> tuple[dict, list[ModelEnvelope]]:
    check_text_settings(env)
    config = build_container_config(host_config, allow_list)
    return config, apply_model_envelope(config, env)


def _thinking_level(envelopes: list[ModelEnvelope]) -> str:
    if not envelopes:
        return DEFAULT_REASONING_MODE
    return min((envelope.reasoning for envelope in envelopes), key=REASONING_MODES.index)


def prepare_agent_dir(dest_dir: str, host_config: dict | None = None, allow_list: Iterable[str] = ()) -> dict:
    config, envelopes = build_envelope_config(host_config, allow_list)
    os.makedirs(dest_dir, mode=_AGENT_DIR_MODE, exist_ok=True)
    os.chmod(dest_dir, _AGENT_DIR_MODE)
    _write_shared_json(os.path.join(dest_dir, "models.json"), config)
    _write_shared_json(os.path.join(dest_dir, "settings.json"), {"defaultThinkingLevel": _thinking_level(envelopes)})
    return config


def _write_shared_json(path: str, data: dict) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, _SHARED_JSON_MODE)
    try:
        os.fchmod(fd, _SHARED_JSON_MODE)
    except OSError:
        os.chmod(path, _SHARED_JSON_MODE)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)


def rewritten_local_hosts(config: dict) -> list[str]:
    hosts = []
    for provider in _providers(config, "generated models.json").values():
        base_url = provider.get("baseUrl")
        if not base_url:
            continue
        authority = _authority(base_url)
        if authority is None or authority[0] != GATEWAY_HOST:
            continue
        hosts.append(f"{GATEWAY_HOST}:{authority[1]}" if authority[1] else GATEWAY_HOST)
    return sorted(set(hosts))


def container_mount_args(dest_dir: str) -> list[str]:
    return ["-v", f"{dest_dir}:{CONTAINER_AGENT_DIR}:rw"]


def container_env(dest_dir: str) -> dict[str, str]:
    return {ENV_PI_AGENT_DIR: CONTAINER_AGENT_DIR}


HEALTH_SCHEMES = ("http", "https")
HEALTH_MAX_BYTES = 1 << 20


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl) -> NoReturn:  # noqa: PLR0913
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused by health probe", headers, fp)


def _default_fetch(url: str, timeout: float) -> bytes:  # why: no proxy or redirect may carry the probe off loopback
    if urlsplit(url).scheme.lower() not in HEALTH_SCHEMES:
        raise ValueError(f"health probe only supports http and https, not {redact_url(url)!r}")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _RefuseRedirects())
    with opener.open(url, timeout=timeout) as response:
        body = response.read(HEALTH_MAX_BYTES + 1)
    if len(body) > HEALTH_MAX_BYTES:
        raise ValueError(f"health response exceeds {HEALTH_MAX_BYTES} bytes")
    return body
