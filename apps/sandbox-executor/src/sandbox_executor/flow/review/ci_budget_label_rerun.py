from __future__ import annotations

import logging
import subprocess
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.adapter import parse_gh_json
from sandbox_executor.flow.github.ci import resolve_ci_registration_timeout
from sandbox_executor.flow.github.ci_failure_detail import DetailLookup, short_sha
from sandbox_executor.flow.github.ci_head_checks import CANCELLED_CONCLUSIONS
from sandbox_executor.flow.github.ci_wait import CiWaitResult
from sandbox_executor.flow.review.ci_failure_routing import INFRA_CONCLUSIONS, FailedRun, _routing_state
from sandbox_executor.flow.review.ci_inspection import CiInspection, CiInspectionInputs, inspect_ci
from sandbox_executor.flow.review.ci_noise_registration import _rerun_registered
from sandbox_executor.review_accounting import count_accounting

logger = logging.getLogger(__name__)

_BUDGET_CHANGE_LABEL = "module-budget-change"
_MODULE_BUDGET_STEP = "Check module budgets"
_BUDGET_LABEL_RERUNS_KEY = "budget_label_reruns"
_REGISTRATION_POLL_SECONDS = 5.0
_REOPEN_ATTEMPTS = 2
_GH_ERRORS = (OSError, RuntimeError, ValueError, subprocess.SubprocessError)


def _gh_caller(inputs: CiInspectionInputs) -> Callable[[list[str]], Any] | None:
    if not getattr(inputs.github, "available", False):
        return None
    gh = getattr(inputs.github, "gh", None)
    return gh if callable(gh) else None


def _is_only_budget_step_failure(runs: Sequence[FailedRun], lookup: DetailLookup) -> FailedRun | None:
    if len(runs) != 1 or not runs[0].run_id:
        return None
    run = runs[0]
    if run.conclusion in CANCELLED_CONCLUSIONS or run.conclusion in INFRA_CONCLUSIONS:
        return None
    detail = lookup({"name": run.name, "link": f"/actions/runs/{run.run_id}"})
    if not detail:
        return None
    steps = [str(step) for step in detail.get("failed_steps") or []]
    return run if steps == [_MODULE_BUDGET_STEP] else None


def _budget_rerun_spent(context: FlowContext, head: str) -> bool:
    spent = _routing_state(context).get(_BUDGET_LABEL_RERUNS_KEY)
    count = spent.get(head) if isinstance(spent, Mapping) else None
    return isinstance(count, int) and count >= 1


def _note_budget_rerun(context: FlowContext, head: str) -> None:
    state = _routing_state(context)
    reruns = state.get(_BUDGET_LABEL_RERUNS_KEY)
    if not isinstance(reruns, dict):
        reruns = state[_BUDGET_LABEL_RERUNS_KEY] = {}
    prior = reruns.get(head)
    count = (prior if isinstance(prior, int) else 0) + 1
    reruns[head] = count
    count_accounting(context, "pipeline_reruns", event=f"budget-label-rerun:{head}:{count}")


def _pr_has_budget_label(inputs: CiInspectionInputs) -> bool:
    gh = _gh_caller(inputs)
    if not inputs.review_target or gh is None:
        return False
    try:
        result = gh(["pr", "view", inputs.review_target, "--json", "labels"])
    except _GH_ERRORS as exc:
        logger.warning("PR label lookup failed (%s)", type(exc).__name__)
        return False
    if getattr(result, "returncode", 1) != 0:
        return False
    data = parse_gh_json(getattr(result, "stdout", None))
    labels = data.get("labels") if isinstance(data, Mapping) else None
    if not isinstance(labels, list):
        return False
    return any(isinstance(item, Mapping) and item.get("name") == _BUDGET_CHANGE_LABEL for item in labels)


def _reopen_pr(gh: Callable[[list[str]], Any], target: str) -> bool:
    for attempt in range(1, _REOPEN_ATTEMPTS + 1):
        try:
            reopened = gh(["pr", "reopen", target])
        except _GH_ERRORS as exc:
            logger.warning("Fresh hygiene PR reopen attempt %d failed (%s)", attempt, type(exc).__name__)
            continue
        if getattr(reopened, "returncode", 1) == 0:
            return True
        logger.warning(
            "Fresh hygiene PR reopen attempt %d failed (exit %s)",
            attempt,
            getattr(reopened, "returncode", 1),
        )
    return False


def _dispatch_fresh_hygiene(inputs: CiInspectionInputs) -> bool:
    gh = _gh_caller(inputs)
    if not inputs.review_target or gh is None:
        return False
    # why: close+reopen fires pull_request.reopened with current labels without mutating the admin-applied label actor
    try:
        closed = gh(["pr", "close", inputs.review_target])
    except _GH_ERRORS as exc:
        logger.warning("Fresh hygiene PR close failed (%s)", type(exc).__name__)
        return False
    if getattr(closed, "returncode", 1) != 0:
        logger.warning("Fresh hygiene PR close failed (exit %s)", getattr(closed, "returncode", 1))
        return False
    return _reopen_pr(gh, inputs.review_target)


def _wait_for_hygiene_registration(inputs: CiInspectionInputs, names: set[str]) -> tuple[bool, dict[str, Any]]:
    start = inputs.clock()
    deadline = start + resolve_ci_registration_timeout(inputs.ci_registration_timeout)
    registered, status = False, inputs.probe_ci()
    while not (registered := _rerun_registered(status, names)):
        remaining = deadline - inputs.clock()
        if remaining <= 0:
            break
        inputs.sleep(max(0.0, min(_REGISTRATION_POLL_SECONDS, remaining)))
        status = inputs.probe_ci()
    if inputs.iteration_timer is not None:
        # why: the CI wait has its own budget, so it is not charged to the iteration
        inputs.iteration_timer.credit(max(0.0, inputs.clock() - start))
    return registered, status


def _rerun_budget_label_hygiene(
    context: FlowContext,
    inputs: CiInspectionInputs,
    head: str,
    runs: Sequence[FailedRun],
    lookup: DetailLookup,
) -> CiInspection | None:
    if inputs.reviewer_objected or not head or _budget_rerun_spent(context, head):
        return None
    run = _is_only_budget_step_failure(runs, lookup)
    if run is None or not _pr_has_budget_label(inputs):
        return None
    if not _dispatch_fresh_hygiene(inputs):
        context.log(
            f"[Review Loop] Fresh hygiene run on {short_sha(head)} for {_BUDGET_CHANGE_LABEL} "
            "could not be dispatched; routing normally."
        )
        return None
    _note_budget_rerun(context, head)
    context.log(
        f"[Review Loop] PR carries {_BUDGET_CHANGE_LABEL} on {short_sha(head)}: "
        "requested one fresh hygiene run and waiting for registration and settlement."
    )
    names = {run.name}
    registered, observed = _wait_for_hygiene_registration(inputs, names)
    after = inspect_ci(inputs, context, initial_status=observed if registered else None, reset_ci_wait=True)
    if not registered and after.ci_green is True and not _rerun_registered(after.ci_status, names):
        timeout = resolve_ci_registration_timeout(inputs.ci_registration_timeout)
        context.log(
            f"[Review Loop] Fresh hygiene run on {short_sha(head)} did not register within {timeout:g}s; "
            "not approving on pre-rerun checks."
        )
        return after._replace(
            ci_green=None,
            ci_finding=False,
            ci_wait=CiWaitResult(True, timeout, timeout, (run.name,)),
        )
    return after
