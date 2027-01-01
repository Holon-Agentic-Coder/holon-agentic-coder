from collections.abc import Mapping, Sequence

from sandbox_executor.runner_dispatch_tables import LONG_THINKING_AGENT_IDS

UNLIMITED = "unlimited"
_SECONDS_PER_MINUTE = 60.0
_WHOLE_MINUTE_TOLERANCE = 1e-9

LONG_THINKING_STALL_SECONDS = 300.0
MODEL_STALL_SECONDS: tuple[tuple[str, float], ...] = (("claude-fable", 600.0),)
DIFF_STALL_FREE_PATHS = 10
DIFF_STALL_SECONDS_PER_PATH = 20.0
MAX_DEFAULT_STALL_SECONDS = 3600.0
_REASONING_OFF_VALUES = frozenset({"off", "false", "0", "no", "none", "disabled"})
_LONG_THINKING_EFFORTS = frozenset({"high", "xhigh", "max"})
_LONG_THINKING_MODEL_TOKENS = (
    "gemini-4-neon",
    "gemini-4-carbon",
    "claude-opus",
    "claude-fable",
    "claude-sonnet",
    "gpt-5",
    "deepseek-r1",
    "qwq",
    "qwen3",
    "thinking",
    "reasoner",
)
_LONG_THINKING_SHORT_PREFIXES = ("o1", "o3", "o4")
_LONG_THINKING_MODEL_SUFFIXES = ("-high", "-xhigh", "-max")


def _matches_long_thinking_model(model: str) -> bool:
    if not model:
        return False
    if any(token in model for token in _LONG_THINKING_MODEL_TOKENS):
        return True
    if model.endswith(_LONG_THINKING_MODEL_SUFFIXES):
        return True
    tail = model.rsplit("/", 1)[-1]
    return any(tail == prefix or tail.startswith(f"{prefix}-") for prefix in _LONG_THINKING_SHORT_PREFIXES)


def is_long_thinking_env(env: Mapping[str, str]) -> bool:
    reasoning_mode = str(env.get("HOLON_REASONING_MODE", "")).strip().casefold()
    if reasoning_mode and reasoning_mode not in _REASONING_OFF_VALUES:
        return True
    effort = str(env.get("HOLON_AGENT_EFFORT", "")).strip().casefold()
    if effort in _LONG_THINKING_EFFORTS:
        return True
    if any(
        str(env.get(key, "")).strip().casefold() in LONG_THINKING_AGENT_IDS for key in ("HOLON_AGENT", "HOLON_AGENT_ID")
    ):
        return True
    model = str(env.get("HOLON_MODEL", "")).strip().casefold()
    return _matches_long_thinking_model(model)


def _model_stall_seconds(env: Mapping[str, str]) -> float | None:
    model = str(env.get("HOLON_MODEL", "")).strip().casefold()
    return next((seconds for token, seconds in MODEL_STALL_SECONDS if token in model), None)


def resolve_default_stall_seconds(
    env: Mapping[str, str],
    turn_seconds: float | None,
    base_stall_seconds: float = 90.0,
    diff_paths: int = 0,
) -> float:
    base = float(base_stall_seconds)
    model_seconds = _model_stall_seconds(env)
    extra_paths = max(0, int(diff_paths) - DIFF_STALL_FREE_PATHS)
    if model_seconds is None and not is_long_thinking_env(env):
        if extra_paths == 0:
            return base
        model_default = base
    else:
        model_default = max(base, LONG_THINKING_STALL_SECONDS if model_seconds is None else model_seconds)
    candidate = min(model_default + extra_paths * DIFF_STALL_SECONDS_PER_PATH, MAX_DEFAULT_STALL_SECONDS)
    if turn_seconds is not None:
        return min(candidate, float(turn_seconds))
    return candidate


def is_unlimited(raw: object) -> bool:
    return raw is not None and str(raw).strip().casefold() == UNLIMITED


def minutes_text(seconds: float) -> str:
    minutes = seconds / _SECONDS_PER_MINUTE
    if abs(minutes - round(minutes)) < _WHOLE_MINUTE_TOLERANCE:
        return str(round(minutes))
    return f"{minutes:.1f}"


def format_budget_minutes(seconds: float | None) -> str:
    return UNLIMITED if seconds is None else f"{minutes_text(seconds)}min"


def unlimited_stage_warning(stage: str) -> str:
    return (
        f"Stage '{stage}' runs with no wall-clock ceiling (budget '{UNLIMITED}'); "
        "only the turn and stall limits can stop it."
    )


def unbounded_supervision_warning(
    turn_seconds: float | None, stall_seconds: float, unlimited_stages: Sequence[str]
) -> str | None:
    if turn_seconds is not None or stall_seconds > 0 or not unlimited_stages:
        return None
    return (
        f"Unbounded agent supervision: HOLON_TURN_TIMEOUT_SECONDS is '{UNLIMITED}', HOLON_TURN_STALL_SECONDS is 0 and "
        f"the stage budget is '{UNLIMITED}' for {', '.join(unlimited_stages)}; nothing will stop a hung agent in "
        "those stages."
    )
