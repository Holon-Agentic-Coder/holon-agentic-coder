from collections.abc import Mapping

ROLE_MODEL_ENV = "HOLON_MODEL"


def env_with_role_model(env: Mapping[str, str], model: str | None) -> dict[str, str]:
    env_copy = dict(env)
    role_model = (model or "").strip()
    if role_model:
        env_copy[ROLE_MODEL_ENV] = role_model
    return env_copy
