import ipaddress
import logging
import os
import re
import urllib.error
import urllib.request
from collections.abc import Iterable, Mapping
from functools import partial
from typing import Any, NoReturn, NotRequired, TypedDict
from urllib.parse import urlsplit, urlunsplit

from sandbox_executor.env_resolve import env_flag, env_value
from sandbox_executor.local_llm_json import MalformedJSONError, is_utf8_text, parse_bounded_json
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
_PROVIDER_STRING_FIELDS = ("baseUrl", "apiKey", "api")
_MODEL_TOKEN_FIELDS = ("contextWindow", "maxTokens")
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


_SELECT_PROVIDER_REMEDY = "Please set HOLON_AGENT_PROVIDER or HOLON_LOCAL_PROVIDER to select one."


def listed_model_ids(config: Mapping[str, Any] | None) -> dict[str, list[str]]:
    providers = _providers(config, "generated models.json")
    return {
        name: [entry["id"].strip() for entry in provider.get("models") or []] for name, provider in providers.items()
    }


def providers_listing_model(config: Mapping[str, Any] | None, model: str) -> list[str]:
    wanted = model.strip()
    return sorted(name for name, ids in listed_model_ids(config).items() if wanted in ids)


def _explicit_local_provider() -> str:
    for name in (ENV_AGENT_PROVIDER, ENV_LOCAL_PROVIDER):
        chosen = env_value(name, "").strip()
        if chosen:
            return chosen
    return ""


def _provider_without_model(providers: Mapping[str, Any]) -> str:
    if len(providers) == 1:
        return next(iter(providers))
    if "local" in providers:
        return "local"
    raise LocalLLMConfigError(
        f"Multiple host-local providers found ({', '.join(sorted(providers))}). {_SELECT_PROVIDER_REMEDY}"
    )


def model_ids(config: Mapping[str, Any] | None) -> list[str]:
    return list(dict.fromkeys(model_id for ids in listed_model_ids(config).values() for model_id in ids))


def host_local_pi_requested(agent_id: str) -> bool:
    return normalize_agent_id(agent_id) == "pi" and local_llm_requested()


def select_local_provider(config: Mapping[str, Any] | None, model: str | None) -> str:
    explicit = _explicit_local_provider()
    if explicit:
        return explicit
    if not (model and model.strip()):
        # why: callers without a model, such as holon review's container, keep the single-or-local rule.
        return _provider_without_model(_providers(config, "generated models.json"))
    candidates = providers_listing_model(config, model)
    if len(candidates) == 1:
        return candidates[0]
    if candidates:
        raise LocalLLMConfigError(
            f"Model {model.strip()!r} is listed by several host-local providers ({', '.join(candidates)}). "
            f"{_SELECT_PROVIDER_REMEDY}"
        )
    known = ", ".join(sorted(_providers(config, "generated models.json")))
    raise LocalLLMConfigError(
        f"Model {model.strip()!r} is not listed by any host-local provider ({known}). {_SELECT_PROVIDER_REMEDY}"
    )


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
