from __future__ import annotations

from collections.abc import Callable

from sandbox_executor.agent_defaults import get_model_capabilities, normalise_agent_id, normalise_model_and_effort
from sandbox_executor.runners import RUNNER_SPECS

# why: canonical model names embed the family, so a substring match ranks every version of a family together.
_FAMILY_RANKS = ("haiku", "sonnet", "opus")


def _family_rank(model: str) -> int | None:
    name = model.lower()
    return next((rank for rank, family in enumerate(_FAMILY_RANKS) if family in name), None)


def _family_rungs(runner: str, configured: str) -> dict[int, str]:
    rungs: dict[int, str] = {}
    for cap in get_model_capabilities(runner):
        rank = _family_rank(cap.canonical_model)
        if rank is None:
            continue
        # why: the registry lists the newest family member first, so the first listed one is the family's rung.
        rungs.setdefault(rank, cap.canonical_model)
        # why: an explicitly configured older member keeps its family's rung so the ladder starts where the operator
        # why: pointed it.
        if cap.canonical_model == configured:
            rungs[rank] = configured
    return rungs


def tier_ladder(runner: str, configured_model: str) -> tuple[str, ...]:
    configured = normalise_model_and_effort(runner, configured_model)[0]
    ladder = tuple(model for _, model in sorted(_family_rungs(runner, configured).items()))
    # why: a runner with no ranked family still needs one tier, so an unranked configured model is the last rung.
    if _family_rank(configured) is None and configured not in ladder:
        ladder = (*ladder, configured)
    return ladder


def next_tier(ladder: tuple[str, ...], current: str | None) -> str | None:
    if current not in ladder:
        return None
    index = ladder.index(current) + 1
    return ladder[index] if index < len(ladder) else None


def start_tier(runner: str, configured_model: str, ladder: tuple[str, ...]) -> str | None:
    configured = normalise_model_and_effort(runner, configured_model)[0]
    return configured if configured in ladder else (ladder[0] if ladder else None)


def fallback_ladder(runner: str) -> tuple[str, ...]:
    spec = RUNNER_SPECS.get(normalise_agent_id(runner))
    return spec.quota_fallback_ladder if spec is not None else ()


def is_same_runner(runner: str, other: str) -> bool:
    return normalise_agent_id(runner) == normalise_agent_id(other)


def reported_model_bases(runner: str) -> frozenset[str]:
    spec = RUNNER_SPECS.get(normalise_agent_id(runner))
    return spec.reported_model_bases() if spec is not None else frozenset()


def next_fallback_model(
    runner: str, current_model: str, *, is_available: Callable[[str], bool] | None = None
) -> str | None:
    ladder = fallback_ladder(runner)
    current = normalise_model_and_effort(runner, current_model)[0]
    if current not in ladder:
        return None
    reported = reported_model_bases(runner)

    def _is_dispatchable(rung: str) -> bool:
        discovery_unavailable = not reported
        return (discovery_unavailable or rung in reported) and (is_available is None or is_available(rung))

    lower_rungs = ladder[ladder.index(current) + 1 :]
    return next((rung for rung in lower_rungs if _is_dispatchable(rung)), None)
