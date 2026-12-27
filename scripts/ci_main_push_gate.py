# why: standard library only and Python 3.9 syntax, so the gate runs on the runner's own python3.
from __future__ import annotations

import time
from collections.abc import Callable

from scripts.ci_bookkeeping_api import (
    GateClient,
    GateContext,
    PullRef,
    RunRef,
    commit_tree,
    list_head_runs,
    list_jobs,
    pulls_for_commit,
)
from scripts.ci_bookkeeping_chain import (
    FULL_RUN_STEP,
    GATE_SKIPPED,
    REAL_SUCCESS,
    UNVERIFIED,
    Decision,
    JobQuery,
    classify_job,
    find_real_success,
    match_job,
    match_rollup_job,
)
from scripts.ci_bookkeeping_gate_job import ROLLUP_TO_SHARD_JOB, has_shard_jobs, required_shard_labels
from scripts.ci_main_push_superseded import superseded_check
from scripts.ci_merge_push_gate import GateRules
from scripts.ci_timing_shards import UBUNTU_SHARDS

MAIN_REF = "refs/heads/main"
MAIN_BRANCH = "main"
# why: only these two workflows hold pull-requests: read, which the commit-to-pull-request read needs.
# why: any other workflow keeps the gate's event-not-pull-request on a push.
GATED_WORKFLOWS = ("test-unit.yml", "test-stress.yml")
MAX_HEAD_RUNS = 5
# why: the head unit job itself runs about 15 minutes, so waiting longer only delays a full run that must happen anyway.
HEAD_JOB_WAIT_SECONDS = 900
# why: the bound counts sleeps, not wall time, so slow API answers cannot cut the wait short and tests stay exact.
HEAD_JOB_POLL_SECONDS = 30

RULE_RERUN_ATTEMPT = "main-push-rerun-attempt"
RULE_INCOMPLETE_EVENT = "main-push-incomplete-event"
RULE_NO_PULL_REQUEST = "main-push-no-pull-request"
RULE_SEVERAL_PULL_REQUESTS = "main-push-several-pull-requests"
RULE_PULL_REQUEST_NOT_MERGED = "main-push-pull-request-not-merged"
RULE_TREE_MISMATCH = "main-push-tree-mismatch"
RULE_HEAD_JOB_MISSING = "main-push-head-job-missing"
RULE_HEAD_JOB_NOT_FINISHED = "main-push-head-job-not-finished"
RULE_HEAD_JOB_NOT_SUCCESSFUL = "main-push-head-job-not-successful"
RULE_HEAD_JOB_UNVERIFIED = "main-push-head-job-unverified"
RULE_HEAD_SKIP_UNPROVEN = "main-push-head-skip-unproven"
RULE_TESTED_TREE = "main-push-tested-tree"
MAIN_PUSH_RUN_RULES = (
    RULE_RERUN_ATTEMPT,
    RULE_INCOMPLETE_EVENT,
    RULE_NO_PULL_REQUEST,
    RULE_SEVERAL_PULL_REQUESTS,
    RULE_PULL_REQUEST_NOT_MERGED,
    RULE_TREE_MISMATCH,
    RULE_HEAD_JOB_MISSING,
    RULE_HEAD_JOB_NOT_FINISHED,
    RULE_HEAD_JOB_NOT_SUCCESSFUL,
    RULE_HEAD_JOB_UNVERIFIED,
    RULE_HEAD_SKIP_UNPROVEN,
)
# why: main-push-superseded skips too, but it lives in scripts.ci_main_push_superseded.SUPERSEDED_SKIP_RULES.
MAIN_PUSH_SKIP_RULES = (RULE_TESTED_TREE,)

Sleep = Callable[[float], None]


def is_main_push(context: GateContext) -> bool:
    return context.event_name == "push" and context.ref == MAIN_REF and context.workflow_file in GATED_WORKFLOWS


def _event_check(context: GateContext) -> Decision | None:
    if context.run_attempt > 1:
        return Decision(False, RULE_RERUN_ATTEMPT, f"attempt {context.run_attempt}")
    named = (context.sha, context.workflow_file, context.job_name)
    if not all(named) or context.run_number <= 0 or context.run_attempt <= 0:
        return Decision(False, RULE_INCOMPLETE_EVENT)
    return None


def _merged_pull_request(context: GateContext, client: GateClient) -> Decision | PullRef:
    pulls = pulls_for_commit(client, context.sha)
    if not pulls:
        return Decision(False, RULE_NO_PULL_REQUEST, context.sha[:12])
    if len(pulls) > 1:
        return Decision(False, RULE_SEVERAL_PULL_REQUESTS, f"{len(pulls)} pull requests")
    pull = pulls[0]
    where = f"#{pull.number}"
    if not pull.merged:
        return Decision(False, RULE_PULL_REQUEST_NOT_MERGED, f"{where} not merged")
    if pull.base_ref != MAIN_BRANCH:
        return Decision(False, RULE_PULL_REQUEST_NOT_MERGED, f"{where} base {pull.base_ref}")
    # why: a rebase merge's merge commit is the rebased tip, which skips only when its tree also matches the head's.
    if pull.merge_commit_sha != context.sha:
        return Decision(False, RULE_PULL_REQUEST_NOT_MERGED, f"{where} merge commit {pull.merge_commit_sha[:12]}")
    return pull


def _tree_check(context: GateContext, client: GateClient, pull: PullRef) -> Decision | None:
    # why: after a merge, main holds the tree the pull request's head held, and that head already ran the same jobs.
    pushed, head = commit_tree(client, context.sha), commit_tree(client, pull.head_sha)
    if pushed != head:
        return Decision(False, RULE_TREE_MISMATCH, f"pushed tree {pushed[:12]}, head tree {head[:12]}")
    return None


def _ran_for(run: RunRef, pull: PullRef) -> bool:
    # why: the API may answer an empty list for a merged pull request's run, and may leave out an entry's base.
    if not run.pull_requests:
        return True
    return any(number == pull.number and base in ("", MAIN_BRANCH) for number, base in run.pull_requests)


def _head_job(
    context: GateContext, client: GateClient, pull: PullRef
) -> tuple[int, dict[str, object] | None, list[dict[str, object]]]:
    for run in list_head_runs(client, context.workflow_file, pull.head_sha)[:MAX_HEAD_RUNS]:
        if not _ran_for(run, pull):
            continue
        run_jobs = list_jobs(client, run.run_id)
        job = match_job(run_jobs, context.job_name, context.os_name)
        if job is not None:
            return run.run_number, job, run_jobs
    return 0, None, []


def _skip_check(context: GateContext, client: GateClient, pull: PullRef, run_number: int, rules: GateRules) -> str:
    # why: a merge-push skip leaves a gate-skipped job on a tree no job ran, so the walk must reach a real success.
    if not pull.head_ref:
        return f"#{pull.number} names no head branch"
    # why: the head run itself is the first run of the walk.
    query = JobQuery(
        context.workflow_file, pull.head_ref, context.job_name, context.os_name, run_number + 1, pull.head_sha
    )
    chain = find_real_success(client, query)
    if chain.real_sha is None:
        return f"{chain.rule} {chain.detail}"
    blocked = rules.diff_rule(client, chain.real_sha, pull.head_sha)[0] if chain.real_sha != pull.head_sha else None
    return f"{blocked.rule} {blocked.detail} since {chain.real_sha[:12]}" if blocked else ""


def _shards_incomplete(context: GateContext, run_jobs: list[dict[str, object]]) -> bool:
    labels = required_shard_labels(context.job_name, context.os_name)
    if labels is None:
        return False
    matched = [match_job(run_jobs, context.job_name, label) for label in labels]
    matched.append(match_rollup_job(run_jobs, context.job_name))
    return any(entry is not None and entry.get("status") != "completed" for entry in matched)


def _settled_head_job(
    context: GateContext, client: GateClient, pull: PullRef, sleep: Sleep
) -> tuple[int, dict[str, object] | None, list[dict[str, object]], int]:
    run_number, job, run_jobs = _head_job(context, client, pull)
    waited = 0
    while (
        job is not None
        and (job.get("status") != "completed" or _shards_incomplete(context, run_jobs))
        and waited < HEAD_JOB_WAIT_SECONDS
    ):
        sleep(HEAD_JOB_POLL_SECONDS)
        waited += HEAD_JOB_POLL_SECONDS
        run_number, job, run_jobs = _head_job(context, client, pull)
    return run_number, job, run_jobs, waited


def _classify_shard_kinds(resolved: list[dict[str, object]], where: str) -> str | Decision:
    kinds = [classify_job(entry) for entry in resolved]
    if all(kind == REAL_SUCCESS for kind in kinds):
        return REAL_SUCCESS
    if all(kind == GATE_SKIPPED for kind in kinds):
        return GATE_SKIPPED
    if UNVERIFIED in kinds:
        return Decision(False, RULE_HEAD_JOB_UNVERIFIED, f"unverified shard in {where}")
    failed = next((entry for entry in resolved if classify_job(entry) not in (REAL_SUCCESS, GATE_SKIPPED)), None)
    if failed is not None:
        return Decision(False, RULE_HEAD_JOB_NOT_SUCCESSFUL, f"{failed.get('conclusion') or 'unknown'} in {where}")
    return Decision(False, RULE_HEAD_SKIP_UNPROVEN, f"mixed skipped and executed shards in {where}")


def _rollup_check(run_jobs: list[dict[str, object]], shard_job_name: str, where: str, waited: int) -> Decision | None:
    rollup = match_rollup_job(run_jobs, shard_job_name)
    if rollup is None:
        return Decision(False, RULE_HEAD_JOB_MISSING, f"no single roll-up job in {where}")
    if rollup.get("status") != "completed":
        status = rollup.get("status") or "unknown"
        return Decision(False, RULE_HEAD_JOB_NOT_FINISHED, f"{status} roll-up in {where} after {waited} s")
    if rollup.get("conclusion") != "success":
        return Decision(
            False, RULE_HEAD_JOB_NOT_SUCCESSFUL, f"{rollup.get('conclusion') or 'unknown'} roll-up in {where}"
        )
    return None


def _sharded_head_kind(
    run_jobs: list[dict[str, object]],
    shard_job_name: str,
    labels: tuple[str, ...],
    where: str,
    waited: int,
) -> str | Decision:
    matched = [match_job(run_jobs, shard_job_name, label) for label in labels]
    if not labels or any(entry is None for entry in matched):
        return Decision(False, RULE_HEAD_JOB_MISSING, f"missing shard job in {where}")
    resolved = [entry for entry in matched if entry is not None]
    unfinished = next((entry for entry in resolved if entry.get("status") != "completed"), None)
    if unfinished is not None:
        status = unfinished.get("status") or "unknown"
        return Decision(False, RULE_HEAD_JOB_NOT_FINISHED, f"{status} in {where} after {waited} s")
    kind = _classify_shard_kinds(resolved, where)
    blocked = _rollup_check(run_jobs, shard_job_name, where, waited) if kind == REAL_SUCCESS else None
    return blocked or kind


def _resolve_head_kind(
    context: GateContext,
    job: dict[str, object],
    run_jobs: list[dict[str, object]],
    where: str,
    waited: int,
) -> str | Decision:
    labels = required_shard_labels(context.job_name, context.os_name)
    if labels is not None:
        return _sharded_head_kind(run_jobs, context.job_name, labels, where, waited)
    rollup_shard = ROLLUP_TO_SHARD_JOB.get((context.job_name, context.os_name))
    if rollup_shard is not None and has_shard_jobs(run_jobs, rollup_shard):
        shard_labels = tuple(f"shard {index} of {UBUNTU_SHARDS}" for index in range(1, UBUNTU_SHARDS + 1))
        evaluated = _sharded_head_kind(run_jobs, rollup_shard, shard_labels, where, waited)
        if evaluated == GATE_SKIPPED:
            return Decision(False, RULE_HEAD_SKIP_UNPROVEN, f"shards were skipped in {where}")
        return evaluated
    kind = classify_job(job)
    if kind == UNVERIFIED:
        return Decision(False, RULE_HEAD_JOB_UNVERIFIED, f"no '{FULL_RUN_STEP}' step in {where}")
    if kind not in (REAL_SUCCESS, GATE_SKIPPED):
        return Decision(False, RULE_HEAD_JOB_NOT_SUCCESSFUL, f"{job.get('conclusion') or 'unknown'} in {where}")
    return kind


def _head_job_check(
    context: GateContext, client: GateClient, pull: PullRef, rules: GateRules, sleep: Sleep
) -> Decision:
    run_number, job, run_jobs, waited = _settled_head_job(context, client, pull, sleep)
    if job is None:
        return Decision(False, RULE_HEAD_JOB_MISSING, f"no single matching job on {pull.head_sha[:12]}")
    where = f"run {run_number}"
    if job.get("status") != "completed":
        status = job.get("status") or "unknown"
        return Decision(False, RULE_HEAD_JOB_NOT_FINISHED, f"{status} in {where} after {waited} s")
    resolved = _resolve_head_kind(context, job, run_jobs, where, waited)
    if isinstance(resolved, Decision):
        return resolved
    unproven = _skip_check(context, client, pull, run_number, rules) if resolved == GATE_SKIPPED else ""
    if unproven:
        # why: a merge-push skip proves the two parents, not the merged tree, so it never proves a push to main.
        return Decision(False, RULE_HEAD_SKIP_UNPROVEN, f"gate-skipped head in {where}: {unproven}")
    proof = "real success" if resolved == REAL_SUCCESS else "gate-skipped"
    after_wait = f" after {waited} s" if waited else ""
    return Decision(True, RULE_TESTED_TREE, f"#{pull.number} head {pull.head_sha[:12]} {where} {proof}{after_wait}")


def decide_main_push(context: GateContext, client: GateClient, rules: GateRules, sleep: Sleep = time.sleep) -> Decision:
    # why: no exception of the evidence chain is caught here; the gate turns it into api-error and a full run.
    blocked = _event_check(context)
    if blocked is not None:
        return blocked
    # why: main's tip can move between shard starts, so this skip could split one run's shards and fail its roll-up.
    is_shard = required_shard_labels(context.job_name, context.os_name) is not None
    superseded = None if is_shard else superseded_check(context, client)
    if superseded is not None:
        return superseded
    pull = _merged_pull_request(context, client)
    if isinstance(pull, Decision):
        return pull
    blocked = _tree_check(context, client, pull)
    if blocked is not None:
        return blocked
    return _head_job_check(context, client, pull, rules, sleep)
