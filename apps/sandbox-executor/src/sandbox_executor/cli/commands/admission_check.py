from __future__ import annotations

import argparse
import json
import os
import sys

from sandbox_executor.cli.options import add_target_worktree_option
from sandbox_executor.flow.admission import format_blocker_provenance, format_refusal
from sandbox_executor.flow.admission_decision import AdmissionDecision, decide_admission
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.git import run_git
from sandbox_executor.intent_payload_rules import scope_shape_violations
from sandbox_executor.intent_scope_check import DraftIntent, load_intent
from sandbox_executor.touch_set import TouchSet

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


def _repository_root_of(path: str) -> str:
    if not os.path.isdir(path):
        raise ValueError(f"target worktree is not a directory: {path}")
    result = run_git(["rev-parse", "--show-toplevel"], cwd=path, check=False)
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else path


def _draft_touch_set(draft: DraftIntent, intent_file: str, root: str) -> TouchSet:
    paths = [entry.path for entry in draft.scope]
    if not paths:
        raise ValueError(f"intent file {intent_file} has an empty scope")
    violations = scope_shape_violations(paths, root)
    if violations:
        raise ValueError("; ".join(violations))
    touch_set = TouchSet.from_row(paths)
    if touch_set is None:
        raise ValueError(f"the scope of intent file {intent_file} is not a list of file paths")
    rejected = [path for path, entry in zip(paths, touch_set.entries, strict=True) if not entry.path]
    if rejected:
        raise ValueError(f"scope entry '{rejected[0]}' is not a file path")
    return touch_set


def _rendered(decision: AdmissionDecision) -> list[str]:
    if decision.admitted:
        return [_ADMITTED_LINE]
    return [format_refusal(decision), *format_blocker_provenance(decision)]


def run(args: argparse.Namespace) -> int:
    try:
        root = _repository_root_of(args.target_worktree or os.getcwd())
        draft = load_intent(args.intent_file)
        own = _draft_touch_set(draft, args.intent_file, root)
    except (ValueError, OSError, TimeoutError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return _INVALID_INPUT_EXIT_CODE
    # why: token_reduce=False keeps the context from resolving the proxy choice, which a read-only check never uses.
    context = FlowContext(target_worktree=root, intent_data=draft.payload, dry_run=True, token_reduce=False)
    decision = decide_admission(context, None, None, own=own)
    print(json.dumps(decision.to_payload(), indent=2) if args.json else "\n".join(_rendered(decision)))
    return 0 if decision.admitted else 1
