import copy
import json
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import cast

from sandbox_executor import agent_capabilities, local_llm
from sandbox_executor.env_resolve import env_value
from sandbox_executor.local_llm import (
    CONTAINER_AGENT_DIR,
    ENV_AGENT_PROVIDER,
    ENV_CONTEXT_RESERVE_TOKENS,
    ENV_HOST_LOCAL_HOSTS,
    ENV_LOCAL_BASE_URL,
    ENV_LOCAL_CONTEXT_WINDOW,
    ENV_LOCAL_MODE,
    ENV_LOCAL_MODELS,
    ENV_LOCAL_PROVIDER,
    ENV_PI_AGENT_DIR,
    ENV_REASONING_MODE,
    GATEWAY_HOST,
    MAX_TOKEN_COUNT,
    LocalLLMConfigError,
    ModelEntry,
    ProviderEntry,
    _authority,
    _providers,
    check_text_settings,
    host_local_allow_list,
    listed_model_ids,
    local_llm_requested,
    logger,
    rewrite_authority,
    shown_authority,
)
from sandbox_executor.local_llm_json import MAX_JSON_INT_DIGITS

DEFAULT_CONTEXT_RESERVE_TOKENS = 4096
MAX_SYNTHESISED_OUTPUT_TOKENS = 16384
REASONING_MODES = ("off", "minimal", "low", "medium", "high")
DEFAULT_REASONING_MODE = "off"
_SYNTHESISED_API_PROTOCOL = "openai-completions"
_SYNTHESISED_API_KEY = "holon-local"
_SYNTHESISED_OUTPUT_WINDOW_DIVISOR = 4
# why: the container user (uid 1000) is not the host owner of the bind-mounted agent directory and must create
# why: session files in it, so the directory stays 0o777; the generated models.json and settings.json stay 0o644
# why: because the container only reads them and never needs write access.
_AGENT_DIR_MODE = 0o777
_SHARED_JSON_MODE = 0o644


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


def host_local_models() -> tuple[dict, list[str]]:
    host_config = cast("dict | None", local_llm.host_models_json())
    # why: doctor, flow and launcher must judge the providers the container will see, not the raw host file.
    config, _ = build_envelope_config(host_config, host_local_allow_list())
    listed = listed_model_ids(config)
    return config, list(dict.fromkeys(model_id for ids in listed.values() for model_id in ids))


def listable_host_local_model_ids(agent_id: str) -> list[str]:
    if not agent_capabilities.supports_local_llm(agent_id) or not local_llm_requested():
        return []
    # why: a broken host-local config is reported by model resolution; a supported-model hint lists what it can.
    try:
        return host_local_models()[1]
    except LocalLLMConfigError:
        return []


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
