from __future__ import annotations

from sandbox_executor.agent_id import normalise_agent_id
from sandbox_executor.runners import RUNNER_SPECS, ModelCapability

DEFAULT_MODELS: dict[str, str] = {agent_id: spec.default_model for agent_id, spec in RUNNER_SPECS.items()}

_LOCAL_MODEL_CAPABILITY = ModelCapability(
    runner="local-model",
    canonical_model="local-model",
    aliases=["local"],
    effort_levels=[],
    fallback_tier="Local Fallback",
)


class UnmappedAgentRunnerError(ValueError):
    pass


class MissingModelError(ValueError):
    pass


def _all_runner_capabilities() -> tuple[ModelCapability, ...]:
    return (
        *(capability for spec in RUNNER_SPECS.values() for capability in spec.discovered_models()),
        _LOCAL_MODEL_CAPABILITY,
    )


def _capability_matches_model(capability: ModelCapability, model_lower: str) -> bool:
    return model_lower == capability.canonical_model.lower() or model_lower in (
        alias.lower() for alias in capability.aliases
    )


def get_model_capabilities(agent: str | None = None) -> list[ModelCapability]:
    if agent is None:
        return list(_all_runner_capabilities())
    norm = normalise_agent_id(agent)
    if norm in ("local", "local-model"):
        return [_LOCAL_MODEL_CAPABILITY]
    spec = RUNNER_SPECS.get(norm)
    if spec is None:
        return []
    return list(spec.discovered_models())


def get_available_models_for_runner(agent: str) -> list[str]:
    seen: set[str] = set()
    models: list[str] = []
    for cap in get_model_capabilities(agent):
        if cap.canonical_model not in seen:
            seen.add(cap.canonical_model)
            models.append(cap.canonical_model)
    return models


def is_valid_model_for_runner(agent: str, model: str) -> bool:
    matching_caps = get_model_capabilities(agent)
    if not matching_caps:
        return True
    m_lower = model.strip().lower()
    for cap in matching_caps:
        if _capability_matches_model(cap, m_lower):
            return True
        if any(m_lower == f"{cap.canonical_model.lower()}-{eff}" for eff in cap.effort_levels):
            return True
    return False


def normalise_model_and_effort(agent: str, model: str | None, effort: str | None = None) -> tuple[str, str | None]:
    stripped = (model or "").strip()
    if not stripped:
        raise MissingModelError(f"Model is mandatory: no model was provided for {agent}.")
    raw_model = stripped
    raw_lower = raw_model.lower()
    canonical = raw_model
    for cap in get_model_capabilities(agent):
        if _capability_matches_model(cap, raw_lower):
            canonical = cap.canonical_model
            break

    spec = RUNNER_SPECS.get(normalise_agent_id(agent))
    if spec is None:
        return canonical, None
    return spec.normalize_model(canonical, effort)


def credential_kind(agent: str) -> str:
    spec = RUNNER_SPECS.get(normalise_agent_id(agent))
    return spec.credential_kind if spec is not None else "generic"


def accepts_generic_agent_key(agent: str) -> bool:
    spec = RUNNER_SPECS.get(normalise_agent_id(agent))
    return spec.accepts_generic_agent_key if spec is not None else True


def supports_local_llm(agent: str) -> bool:
    spec = RUNNER_SPECS.get(normalise_agent_id(agent))
    return spec.supports_local_gateway if spec is not None else False


def supports_oss_mode(agent: str) -> bool:
    spec = RUNNER_SPECS.get(normalise_agent_id(agent))
    return spec.supports_oss_mode if spec is not None else False


def migrate_legacy_token(agent: str) -> None:
    spec = RUNNER_SPECS.get(normalise_agent_id(agent))
    if spec is not None:
        spec.migrate_legacy_token()


def not_logged_in_hint(agent: str) -> str | None:
    spec = RUNNER_SPECS.get(normalise_agent_id(agent))
    return spec.not_logged_in_hint() if spec is not None else None
