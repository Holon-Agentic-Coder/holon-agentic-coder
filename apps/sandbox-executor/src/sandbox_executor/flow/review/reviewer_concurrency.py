from __future__ import annotations

from sandbox_executor import agent_capabilities, local_llm
from sandbox_executor.agent_id import normalise_agent_id
from sandbox_executor.env_resolve import env_flag
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.review_ensemble_isolation import has_private_agent_state
from sandbox_executor.review_ensemble_parallel import DEFAULT_REVIEWER_CONCURRENCY, validate_reviewer_concurrency
from sandbox_executor.runners import RUNNER_SPECS

INTENT_FIELD = "reviewer_concurrency"


def resolve_reviewer_concurrency(context: FlowContext) -> int:
    if INTENT_FIELD in context.intent_data:
        try:
            return validate_reviewer_concurrency(context.intent_data[INTENT_FIELD])
        except ValueError as error:
            raise ValueError(f"intent field '{INTENT_FIELD}' is invalid: {error}") from error
    # why: reviewers that share one agent state directory can read each other's transcripts, so they run one by one.
    if runs_on_hosted_model(context.agent) and has_private_agent_state(context.agent):
        return max(DEFAULT_REVIEWER_CONCURRENCY, context.review_ensemble_size)
    return DEFAULT_REVIEWER_CONCURRENCY


# why: an unknown runner counts as local, because one local model serves concurrent reviewers slower than one by one.
def runs_on_hosted_model(agent: str) -> bool:
    if normalise_agent_id(agent) not in RUNNER_SPECS:
        return False
    if agent_capabilities.supports_local_llm(agent) and local_llm.local_llm_requested():
        return False
    return not (agent_capabilities.supports_oss_mode(agent) and env_flag("HOLON_AGENT_OSS_MODE"))
