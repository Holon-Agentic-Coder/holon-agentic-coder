from __future__ import annotations

import argparse
import json
import os
import sys

from sandbox_executor.cli.commands._flow_launch_admission import draft_touch_set
from sandbox_executor.cli.commands.intent_check import _repository_root_of
from sandbox_executor.cli.options import add_target_worktree_option
from sandbox_executor.flow.admission import format_blocker_provenance, format_refusal
from sandbox_executor.flow.admission_decision import AdmissionDecision, decide_admission
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.intent_scope_check import load_intent

ORDER = 12
_INVALID_INPUT_EXIT_CODE = 2
_ADMITTED_LINE = "admitted: no overlap with open pull requests, flows in flight or whole-tree ratchet paths"
_HELP = (
    "Run the Stage 3 admission decision for a draft intent's scope without launching a flow and name the blocker. "
    "Fetches origin and changes nothing else. Mark a file the intent creates with a trailing ' (new)' or a leading "
    "'new:'. The plan may widen the touch set, so an admitted draft can still be refused at Stage 3. Exits 0 when "
    "admitted, 1 when refused, 2 when the intent file is unreadable, the scope is empty or a scope entry is a "
    "directory or glob."
)


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser("admission-check", help=_HELP, description=_HELP)
    parser.add_argument("intent_file", help="Path to the draft intent JSON file (e.g. intents/my-task.json)")
    add_target_worktree_option(parser, default=None)
    parser.add_argument("--json", action="store_true", help="Print the admission decision payload as JSON.")
    parser.set_defaults(_run=run)


def _rendered(decision: AdmissionDecision) -> list[str]:
    if decision.admitted:
        return [_ADMITTED_LINE, *(f"  {line}" for line in decision.deferred_overlap_lines())]
    return [format_refusal(decision), *format_blocker_provenance(decision)]


def run(args: argparse.Namespace) -> int:
    try:
        root = _repository_root_of(args.target_worktree or os.getcwd())
        draft = load_intent(args.intent_file)
        own = draft_touch_set(draft, args.intent_file, root)
    except (ValueError, OSError, TimeoutError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return _INVALID_INPUT_EXIT_CODE
    # why: token_reduce=False keeps the context from resolving the proxy choice, which a read-only check never uses.
    context = FlowContext(target_worktree=root, intent_data=draft.payload, dry_run=True, token_reduce=False)
    decision = decide_admission(context, None, None, own=own)
    print(json.dumps(decision.to_payload(), indent=2) if args.json else "\n".join(_rendered(decision)))
    return 0 if decision.admitted else 1
