from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.head_test_evidence import TEST_SOURCE_REVIEW_LOCAL, _LocalTestOutcome
from sandbox_executor.flow.test_evidence import _TEST_MODES, _recorded_test_mode, _recorded_test_seconds

_TARGETED, _FULL = _TEST_MODES

_TargetedRequest = dict[str, tuple[list[str], list[str]]]
_ChangedPathsSince = Callable[[str, str], Iterable[str] | None]


def _review_test_request(
    context: FlowContext, repo_dir: str, named_paths: Iterable[str] = (), *, changed_paths_since: _ChangedPathsSince
) -> _TargetedRequest:
    if not context.targeted_review_tests:
        return {}
    # why: the reader of the branch's changed paths lives in the container entrypoints, so the caller that already
    # why: imports it hands it in; a new import from here would grow the flow -> entrypoint import-cycle edge.
    changed = changed_paths_since(repo_dir, str(context.intent_data.get("target_branch") or "main"))
    # why: only the plain pair crosses to the measurement seam, where the one selection rule lives.
    return {"targeted": (sorted(changed or ()), list(named_paths))}


def _attach_review_test_run(
    ci_status: dict[str, Any], context: FlowContext, source: str, measured: _LocalTestOutcome | None
) -> None:
    ran_here = source == TEST_SOURCE_REVIEW_LOCAL and measured is not None
    ci_status["test_mode"] = _TARGETED if context.targeted_review_tests else _FULL
    # why: evidence taken from CI, Stage 3 or the resolver started no test run in this stage, so it costs no seconds.
    ci_status["test_seconds"] = round(measured.measurement.seconds or 0.0, 3) if ran_here else 0.0


def _iteration_test_run(ci_status: Mapping[str, Any]) -> dict[str, Any]:
    # why: the key list of a full-suite iteration row is pinned to its historical shape, so only a targeted
    # why: iteration adds the two fields; a row without them reads as a full-suite iteration.
    if _recorded_test_mode(ci_status.get("test_mode")) != _TARGETED:
        return {}
    seconds = _recorded_test_seconds(ci_status.get("test_seconds"))
    return {"test_mode": _TARGETED, "test_seconds": 0.0 if seconds is None else seconds}


def _resolver_test_summary(
    context: FlowContext, iteration: int, test_run: Mapping[str, Any], test_summary: str | None
) -> str | None:
    mode = _recorded_test_mode(test_run.get("test_mode"))
    if mode != _TARGETED:
        return test_summary
    seconds = _recorded_test_seconds(test_run.get("test_seconds")) or 0.0
    reason = test_run.get("test_run_error")
    if not (isinstance(reason, str) and reason):
        context.log(f"[Review Loop] Resolver iteration {iteration} ran the targeted tests only ({seconds:.1f}s).")
        return test_summary
    context.log(f"[Review Loop] Resolver iteration {iteration} tests not measured: {reason}.")
    # why: reuse of a resolver-verified head needs a test summary, so an unmeasured targeted run never counts as a pass.
    return None
