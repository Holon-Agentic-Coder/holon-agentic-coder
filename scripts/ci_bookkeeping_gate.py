#!/usr/bin/env python3
# why: standard library only and Python 3.9 syntax, so the gate runs on the runner's own python3.
from __future__ import annotations

import argparse
import contextlib
import os
import posixpath
import sys
import urllib.error
from collections.abc import Mapping, Sequence

from scripts.ci_bookkeeping_api import GateClient, GateContext, Opener, compare, context_from, load_event
from scripts.ci_bookkeeping_chain import (
    CHAIN_RULES,
    RULE_PREVIOUS_RUN_MISSING,
    RULE_PREVIOUS_RUN_NOT_SUCCESSFUL,
    RULE_PREVIOUS_RUN_SUCCEEDED,
    ChainResult,
    Decision,
    JobQuery,
    find_real_success,
)
from scripts.ci_main_push_gate import decide_main_push, is_main_push
from scripts.ci_merge_push_gate import GateRules, decide_merge_push
from scripts.ci_timing_gate import OVERRIDE_LABEL, default_opener, write_step_summary

# why: the flow pushes plans, execution reports and ledger rows several times, and they cannot change a test result.
BOOKKEEPING_ROOTS = ("plans", "executions", "holon-knowledge")
# why: a skipped hygiene job still checks these types (make lint-md, make lint-json); any other type runs in full.
BOOKKEEPING_SUFFIXES = (".md", ".json", ".jsonl")
# why: every label a workflow reads belongs here, because adding or removing one can change a job's result.
# why: ci-macos is FORCE_LABEL in scripts/macos_relevance.py and forces the macOS unit leg to run.
RESULT_AFFECTING_LABELS = frozenset({OVERRIDE_LABEL, "module-budget-change", "ci-macos"})
ELIGIBLE_ACTIONS = ("synchronize", "labeled", "unlabeled")
LABEL_ACTIONS = ("labeled", "unlabeled")

RULE_EVENT_NOT_PULL_REQUEST = "event-not-pull-request"
RULE_RERUN_ATTEMPT = "rerun-attempt"
RULE_ACTION_NOT_ELIGIBLE = "action-not-eligible"
RULE_RESULT_AFFECTING_LABEL = "result-affecting-label"
RULE_MISSING_PREVIOUS_HEAD = "missing-previous-head"
RULE_INCOMPLETE_EVENT = "incomplete-event"
RULE_FORCE_PUSH_OR_DIVERGED = "force-push-or-diverged"
RULE_DIFF_TOO_LARGE = "diff-too-large"
RULE_NON_BOOKKEEPING_CHANGE = "non-bookkeeping-change"
RULE_API_ERROR = "api-error"
RULE_BOOKKEEPING_ONLY = "bookkeeping-only"
RULE_LABEL_NOT_RESULT_AFFECTING = "label-not-result-affecting"
RUN_RULES = (
    RULE_EVENT_NOT_PULL_REQUEST,
    RULE_RERUN_ATTEMPT,
    RULE_ACTION_NOT_ELIGIBLE,
    RULE_RESULT_AFFECTING_LABEL,
    RULE_MISSING_PREVIOUS_HEAD,
    RULE_INCOMPLETE_EVENT,
    RULE_FORCE_PUSH_OR_DIVERGED,
    RULE_DIFF_TOO_LARGE,
    RULE_NON_BOOKKEEPING_CHANGE,
    *(rule for rule in CHAIN_RULES if rule != RULE_PREVIOUS_RUN_SUCCEEDED),
    RULE_API_ERROR,
)
SKIP_RULES = (RULE_BOOKKEEPING_ONLY, RULE_LABEL_NOT_RESULT_AFFECTING)


def is_bookkeeping_path(path: str) -> bool:
    root, _, rest = path.partition("/")
    return root in BOOKKEEPING_ROOTS and posixpath.splitext(rest)[1] in BOOKKEEPING_SUFFIXES


def event_rule(context: GateContext) -> Decision | None:
    label_event = context.action in LABEL_ACTIONS
    named = (
        context.head_sha,
        context.branch,
        context.workflow_file,
        context.job_name,
        context.label or not label_event,
    )
    complete = all(named) and context.run_number > 0 and context.run_attempt > 0
    # why: GitHub compares label names without case.
    result_affecting = label_event and context.label.lower() in RESULT_AFFECTING_LABELS
    checks = (
        (context.event_name != "pull_request", RULE_EVENT_NOT_PULL_REQUEST, context.event_name),
        (context.run_attempt > 1, RULE_RERUN_ATTEMPT, f"attempt {context.run_attempt}"),
        (context.action not in ELIGIBLE_ACTIONS, RULE_ACTION_NOT_ELIGIBLE, context.action),
        (result_affecting, RULE_RESULT_AFFECTING_LABEL, context.label),
        (not label_event and not context.before.strip("0"), RULE_MISSING_PREVIOUS_HEAD, context.before),
        (not complete, RULE_INCOMPLETE_EVENT, ""),
    )
    return next((Decision(False, rule, detail) for failed, rule, detail in checks if failed), None)


def diff_rule(client: GateClient, base: str, head: str) -> tuple[Decision | None, int]:
    comparison = compare(client, base, head)
    if comparison.status != "ahead":
        return Decision(False, RULE_FORCE_PUSH_OR_DIVERGED, f"compare status {comparison.status}"), 0
    if comparison.truncated:
        return Decision(False, RULE_DIFF_TOO_LARGE, f"{len(comparison.paths)} paths or more"), 0
    outside = next((path for path in comparison.paths if not is_bookkeeping_path(path)), None)
    if outside is not None:
        return Decision(False, RULE_NON_BOOKKEEPING_CHANGE, outside), 0
    return None, len(comparison.paths)


def merge_push_or(blocked: Decision, context: GateContext, client: GateClient) -> Decision:
    if blocked.rule not in (RULE_NON_BOOKKEEPING_CHANGE, RULE_DIFF_TOO_LARGE):
        return blocked
    merged = decide_merge_push(context, client, GateRules(diff_rule, is_bookkeeping_path))
    return blocked if merged is None else merged


def _blocked_or_merge(blocked: Decision, context: GateContext, client: GateClient, allow_merge: bool) -> Decision:
    return merge_push_or(blocked, context, client) if allow_merge else blocked


def _chain_failure_or_merge(
    synchronize: bool, chain: ChainResult, context: GateContext, client: GateClient, shards: int = 1
) -> Decision:
    decision = Decision(False, chain.rule, chain.detail)
    if shards != 1 or not _can_try_merge_chain(synchronize, chain):
        return decision
    merged = decide_merge_push(context, client, GateRules(diff_rule, is_bookkeeping_path))
    return decision if merged is None else merged


def _can_try_merge_chain(synchronize: bool, chain: ChainResult) -> bool:
    if not synchronize:
        return False
    cancelled = chain.rule == RULE_PREVIOUS_RUN_NOT_SUCCESSFUL and chain.detail.startswith("cancelled ")
    return chain.rule == RULE_PREVIOUS_RUN_MISSING or cancelled


# why: only positive evidence skips, so every early return runs the job and only the last statement returns skip.
def decide(context: GateContext, client: GateClient, shards: int = 1) -> Decision:
    if shards < 1:
        raise ValueError(f"shards must be at least 1, got {shards}")
    if is_main_push(context):
        return decide_main_push(context, client, GateRules(diff_rule, is_bookkeeping_path), shards=shards)
    blocked = event_rule(context)
    if blocked is not None:
        return blocked
    synchronize = context.action == "synchronize"
    target = context.before if synchronize else context.head_sha
    changed = 0
    if synchronize:
        blocked, changed = diff_rule(client, target, context.head_sha)
        if blocked is not None:
            return _blocked_or_merge(blocked, context, client, shards == 1)
    query = JobQuery(
        context.workflow_file, context.branch, context.job_name, context.os_name, context.run_number, target, shards
    )
    chain = find_real_success(client, query, walk_cancelled=synchronize, diff_rule=diff_rule if synchronize else None)
    if chain.real_sha is None:
        return _chain_failure_or_merge(synchronize, chain, context, client, shards=shards)
    if chain.real_sha not in (target, context.head_sha):
        blocked, changed = diff_rule(client, chain.real_sha, context.head_sha)
        if blocked is not None:
            return _blocked_or_merge(blocked, context, client, synchronize and shards == 1)
    rule = RULE_BOOKKEEPING_ONLY if synchronize else RULE_LABEL_NOT_RESULT_AFFECTING
    return Decision(True, rule, f"{changed} changed paths since the real success on {chain.real_sha[:12]}")


def safe_decide(context: GateContext, client: GateClient, shards: int = 1) -> Decision:
    try:
        return decide(context, client, shards=shards)
    except Exception as error:
        # why: an error's text may quote an API answer, so only its class name and HTTP status reach the log.
        status = f" {error.code}" if isinstance(error, urllib.error.HTTPError) else ""
        return Decision(False, RULE_API_ERROR, f"{type(error).__name__}{status}")


def write_output(environ: Mapping[str, str], skip: bool) -> None:
    path = environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"skip={'true' if skip else 'false'}\n")


def main(
    argv: Sequence[str] | None = None, environ: Mapping[str, str] | None = None, opener: Opener = default_opener
) -> int:
    env = os.environ if environ is None else environ
    try:
        parser = argparse.ArgumentParser(description="Decide whether this CI job may skip its expensive steps.")
        parser.add_argument("--job-name", required=True, help="the job's base name, without the matrix part")
        parser.add_argument("--os", dest="os_name", default="", help="the runner label of a matrix job")
        parser.add_argument("--shards", type=int, default=1, help="number of shards for a sharded job")
        args = parser.parse_args(argv)
        context = context_from(env, load_event(env.get("GITHUB_EVENT_PATH", "")), args.job_name, args.os_name)
        decision = safe_decide(
            context,
            GateClient(env.get("GITHUB_REPOSITORY", ""), env.get("GITHUB_TOKEN", ""), opener),
            shards=args.shards,
        )
        print(decision.line())
        write_step_summary([decision.line()])
        write_output(env, decision.skip)
    except (Exception, SystemExit) as error:
        # why: the gate must never fail its job; whatever goes wrong ends in api-error and skip=false.
        print(Decision(False, RULE_API_ERROR, type(error).__name__).line())
        with contextlib.suppress(OSError):
            write_output(env, False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
