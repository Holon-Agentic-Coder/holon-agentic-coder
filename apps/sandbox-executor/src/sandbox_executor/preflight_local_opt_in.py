from __future__ import annotations

from sandbox_executor import agent_capabilities, local_llm
from sandbox_executor.agent_id import normalise_agent_id
from sandbox_executor.env_resolve import env_value

LOCAL_OPT_IN_HINT_PREFIX = "Host-local model mode requires an explicit opt-in: "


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
