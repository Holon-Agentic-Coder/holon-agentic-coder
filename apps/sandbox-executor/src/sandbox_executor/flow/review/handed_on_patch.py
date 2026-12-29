from __future__ import annotations

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.resolver import ResolverOutcome
from sandbox_executor.flow.review.resolver_partial_edits import _forget_saved_fix, _saved_fix_record
from sandbox_executor.saved_fix_handover import remove_handover, write_handover

_PASSED_PATCH_ATTR = "_passed_resolver_patch"


def _hand_on_patch(context: FlowContext, head_branch: str, patch_before: str, outcome: ResolverOutcome) -> None:
    patch = _saved_fix_record(context)
    if not patch or patch == patch_before:
        return
    # why: the loop goes on past these edits whether or not the next pass gets them, so a landed pass must drop them.
    setattr(context, _PASSED_PATCH_ATTR, True)
    if not write_handover(context.repo_dir, head_branch, patch, outcome.failed_tests, outcome.error or ""):
        context.log(f"[Review Loop] The saved resolver edits at {patch} could not be handed to the next resolver pass.")


def _forget_handed_on_patch(context: FlowContext) -> None:
    if getattr(context, _PASSED_PATCH_ATTR, False) is True:
        setattr(context, _PASSED_PATCH_ATTR, False)
        _forget_saved_fix(context)


def _take_back_handed_on_patch(context: FlowContext) -> None:
    if getattr(context, _PASSED_PATCH_ATTR, False) is True:
        setattr(context, _PASSED_PATCH_ATTR, False)
        remove_handover(context.repo_dir)
