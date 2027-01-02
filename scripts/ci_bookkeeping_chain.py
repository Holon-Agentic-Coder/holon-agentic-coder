from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass

from scripts.ci_bookkeeping_api import CommitRef, GateClient, RunRef, commit_ref, list_earlier_runs, list_jobs
from scripts.ci_bookkeeping_gate_job import ROLLUP_TO_SHARD_JOB, SKIPPED_BY_GATE_JOB, required_shard_labels

# why: a gate-skipped job also concludes success, so only this last step, run after every earlier one passed, proves it.
# why: a job without this step ran before the gate existed.
FULL_RUN_STEP = "Full run completed"
MAX_CHAIN_HOPS = 20
SHARD_JOB_TO_ROLLUP = {shard_job: rollup for rollup, shard_job in ROLLUP_TO_SHARD_JOB.items()}
ACTIVE_RUN_STATUSES = frozenset({"in_progress", "queued", "waiting", "pending", "requested"})

REAL_SUCCESS = "real-success"
GATE_SKIPPED = "gate-skipped"
UNVERIFIED = "unverified"
NOT_SUCCESSFUL = "not-successful"

RULE_PREVIOUS_RUN_MISSING = "previous-run-missing"
RULE_SHARED_HEAD_BRANCH = "shared-head-branch"
RULE_PREVIOUS_RUN_NOT_FINISHED = "previous-run-not-finished"
RULE_PREVIOUS_RUN_NOT_SUCCESSFUL = "previous-run-not-successful"
RULE_PREVIOUS_RUN_UNVERIFIED = "previous-run-unverified"
RULE_CHAIN_TOO_LONG = "chain-too-long"
RULE_PREVIOUS_RUN_SUCCEEDED = "previous-run-succeeded"
CHAIN_RULES = (
    RULE_PREVIOUS_RUN_MISSING,
    RULE_SHARED_HEAD_BRANCH,
    RULE_PREVIOUS_RUN_NOT_FINISHED,
    RULE_PREVIOUS_RUN_NOT_SUCCESSFUL,
    RULE_PREVIOUS_RUN_UNVERIFIED,
    RULE_CHAIN_TOO_LONG,
    RULE_PREVIOUS_RUN_SUCCEEDED,
)


@dataclass(frozen=True)
class JobQuery:
    workflow_file: str
    branch: str
    job_name: str
    os_name: str
    run_number: int
    target_sha: str


@dataclass(frozen=True)
class Decision:
    skip: bool
    rule: str
    detail: str = ""

    def line(self) -> str:
        text = f"bookkeeping-gate: decision={'SKIP' if self.skip else 'RUN'} rule={self.rule}"
        # why: details quote API answers, so a non-printable character must never reach the log.
        detail = "".join(char if char.isprintable() else "?" for char in self.detail)
        return f"{text} detail={detail}" if detail else text


@dataclass(frozen=True)
class ChainResult:
    real_sha: str | None
    rule: str
    detail: str = ""


# why: GitHub names a matrix job with its matrix values, as unit (ubuntu-latest) or unit (ubuntu-latest, 120).
# why: a value that an include entry adds is left out of the name.
def _is_match(name: str, job_name: str, os_name: str) -> bool:
    if name == job_name:
        return True
    prefix = f"{job_name} ("
    if not (name.startswith(prefix) and name.endswith(")")):
        return False
    values = [value.strip() for value in name[len(prefix) : -1].split(",")]
    return not os_name or os_name in values


def match_job(jobs: Sequence[dict[str, object]], job_name: str, os_name: str) -> dict[str, object] | None:
    matches = [job for job in jobs if _is_match(str(job.get("name", "")), job_name, os_name)]
    return matches[0] if len(matches) == 1 else None


# why: green shards alone never prove that the tests they ran add up to the full collection; only the roll-up checks it.
def match_rollup_job(jobs: Sequence[dict[str, object]], shard_job_name: str) -> dict[str, object] | None:
    rollup = SHARD_JOB_TO_ROLLUP.get(shard_job_name)
    return match_job(jobs, *rollup) if rollup is not None else None


def classify_job(job: dict[str, object]) -> str:
    # why: a job skipped at job level has no steps, so only the gate job's marker step can prove the skip.
    if job.get(SKIPPED_BY_GATE_JOB) is True:
        return GATE_SKIPPED
    if job.get("status") != "completed" or job.get("conclusion") != "success":
        return NOT_SUCCESSFUL
    steps = job.get("steps")
    steps = [step for step in steps if isinstance(step, dict)] if isinstance(steps, list) else []
    conclusions = {step.get("conclusion") for step in steps if step.get("name") == FULL_RUN_STEP}
    if not conclusions:
        return UNVERIFIED
    if conclusions == {"success"}:
        return REAL_SUCCESS
    if conclusions == {"skipped"}:
        return GATE_SKIPPED
    return NOT_SUCCESSFUL


def _untrusted(run: RunRef) -> ChainResult | None:
    where = f"run {run.run_number}"
    if run.pull_request_count > 1:
        return ChainResult(None, RULE_SHARED_HEAD_BRANCH, f"{where} names {run.pull_request_count} pull requests")
    if run.status != "completed":
        return ChainResult(None, RULE_PREVIOUS_RUN_NOT_FINISHED, where)
    return None


def _missing_run_result(
    client: GateClient,
    run: RunRef,
    target_sha: str,
    walk_cancelled: bool,
    diff_rule: Callable[[GateClient, str, str], tuple[Decision | None, int]] | None,
) -> ChainResult | None:
    where = f"run {run.run_number} is on another commit"
    if not walk_cancelled or diff_rule is None:
        return ChainResult(None, RULE_PREVIOUS_RUN_MISSING, where)
    blocked = verify_bookkeeping_chain(client, run.head_sha, target_sha, diff_rule)
    if blocked is not None:
        return ChainResult(None, RULE_PREVIOUS_RUN_MISSING, f"{where} ({blocked.rule})")
    return None


def find_real_success(
    client: GateClient,
    query: JobQuery,
    walk_cancelled: bool = False,
    *,
    diff_rule: Callable[[GateClient, str, str], tuple[Decision | None, int]] | None = None,
) -> ChainResult:
    runs = list_earlier_runs(client, query.workflow_file, query.branch, query.run_number)
    if not runs:
        return ChainResult(None, RULE_PREVIOUS_RUN_MISSING, "no earlier run of this workflow on the branch")
    if runs[0].head_sha != query.target_sha:
        missing = _missing_run_result(client, runs[0], query.target_sha, walk_cancelled, diff_rule)
        if missing is not None:
            return missing
    return _walk_runs(client, runs, query, walk_cancelled)[0]


@dataclass(frozen=True)
class MergeChain:
    merge: CommitRef
    post_shas: tuple[str, ...]


def find_merge_chain(
    client: GateClient, head_sha: str, diff_rule: Callable[[GateClient, str, str], tuple[Decision | None, int]]
) -> MergeChain | Decision | None:
    cursor = head_sha
    visited: list[str] = []
    for _ in range(MAX_CHAIN_HOPS):
        try:
            commit = commit_ref(client, cursor)
        except Exception:
            if cursor == head_sha:
                return None
            raise
        if len(commit.parents) == 2:
            return MergeChain(commit, tuple(visited))
        if len(commit.parents) > 2:
            return Decision(False, "merge-push-not-two-parents", f"{len(commit.parents)} parents")
        if not commit.parents:
            return None
        parent = commit.parents[0]
        blocked = diff_rule(client, parent, cursor)[0]
        if blocked is not None:
            return None if cursor == head_sha else blocked
        visited.append(cursor)
        cursor = parent
    return None


def verify_bookkeeping_chain(
    client: GateClient,
    ancestor_sha: str,
    tip_sha: str,
    diff_rule: Callable[[GateClient, str, str], tuple[Decision | None, int]],
) -> Decision | None:
    if ancestor_sha == tip_sha:
        return None
    cursor = tip_sha
    for _ in range(MAX_CHAIN_HOPS):
        commit = commit_ref(client, cursor)
        if len(commit.parents) != 1:
            return Decision(False, "force-push-or-diverged", f"{cursor[:12]} has {len(commit.parents)} parents")
        parent = commit.parents[0]
        blocked = diff_rule(client, parent, cursor)[0]
        if blocked is not None:
            return blocked
        cursor = parent
        if cursor == ancestor_sha:
            return None
    return Decision(False, RULE_CHAIN_TOO_LONG, f"more than {MAX_CHAIN_HOPS} commits since {ancestor_sha[:12]}")


def _is_cancelled_job(job: dict[str, object]) -> bool:
    return job.get("status") == "completed" and job.get("conclusion") == "cancelled"


def _has_pre_matrix_cancelled_job(jobs: Sequence[dict[str, object]], job_name: str) -> bool:
    prefix = f"{job_name} ("
    for job in jobs:
        name = str(job.get("name", ""))
        if _is_cancelled_job(job) and name.startswith(prefix) and "${{" in name:
            return True
    return False


def _missing_job_result(jobs: Sequence[dict[str, object]], job_name: str, where: str) -> tuple[ChainResult, bool]:
    if _has_pre_matrix_cancelled_job(jobs, job_name):
        return ChainResult(None, RULE_PREVIOUS_RUN_NOT_SUCCESSFUL, f"cancelled in {where}"), True
    return ChainResult(None, RULE_PREVIOUS_RUN_MISSING, f"no single matching job in {where}"), False


def _failed_shards_result(resolved: Sequence[dict[str, object]], where: str) -> tuple[ChainResult, bool] | None:
    failed = [entry for entry in resolved if classify_job(entry) == NOT_SUCCESSFUL]
    if not failed:
        return None
    outcome = failed[0].get("conclusion") or failed[0].get("status") or "unknown"
    return (
        ChainResult(None, RULE_PREVIOUS_RUN_NOT_SUCCESSFUL, f"{outcome} in {where}"),
        all(_is_cancelled_job(entry) for entry in failed),
    )


def _rollup_result(jobs: Sequence[dict[str, object]], run: RunRef, query: JobQuery) -> tuple[ChainResult, bool]:
    where = f"run {run.run_number}"
    rollup = match_rollup_job(jobs, query.job_name)
    if rollup is None:
        return ChainResult(None, RULE_PREVIOUS_RUN_MISSING, f"no single roll-up job in {where}"), False
    if rollup.get("status") != "completed" or rollup.get("conclusion") != "success":
        outcome = rollup.get("conclusion") or rollup.get("status") or "unknown"
        detail = f"{outcome} roll-up in {where}"
        return ChainResult(None, RULE_PREVIOUS_RUN_NOT_SUCCESSFUL, detail), _is_cancelled_job(rollup)
    return ChainResult(run.head_sha, RULE_PREVIOUS_RUN_SUCCEEDED, where), False


def _visit_sharded(
    jobs: Sequence[dict[str, object]],
    run: RunRef,
    query: JobQuery,
    labels: tuple[str, ...],
) -> tuple[ChainResult | None, bool]:
    where = f"run {run.run_number}"
    if not labels:
        return _missing_job_result(jobs, query.job_name, where)
    matched = [match_job(jobs, query.job_name, label) for label in labels]
    if any(entry is None for entry in matched):
        return _missing_job_result(jobs, query.job_name, where)
    resolved = [entry for entry in matched if entry is not None]
    kinds = [classify_job(entry) for entry in resolved]
    if all(kind == REAL_SUCCESS for kind in kinds):
        return _rollup_result(jobs, run, query)
    if all(kind == GATE_SKIPPED for kind in kinds):
        return None, False
    failed_result = _failed_shards_result(resolved, where)
    if failed_result is not None:
        return failed_result
    return ChainResult(None, RULE_PREVIOUS_RUN_UNVERIFIED, f"incomplete shard evidence in {where}"), False


def _visit_single(jobs: Sequence[dict[str, object]], run: RunRef, query: JobQuery) -> tuple[ChainResult | None, bool]:
    where = f"run {run.run_number}"
    job = match_job(jobs, query.job_name, query.os_name)
    if job is None:
        return _missing_job_result(jobs, query.job_name, where)
    kind = classify_job(job)
    if kind == REAL_SUCCESS:
        return ChainResult(run.head_sha, RULE_PREVIOUS_RUN_SUCCEEDED, where), False
    if kind == GATE_SKIPPED:
        return None, False
    if kind == UNVERIFIED:
        return ChainResult(None, RULE_PREVIOUS_RUN_UNVERIFIED, f"no '{FULL_RUN_STEP}' step in {where}"), False
    outcome = job.get("conclusion") or job.get("status") or "unknown"
    return ChainResult(None, RULE_PREVIOUS_RUN_NOT_SUCCESSFUL, f"{outcome} in {where}"), _is_cancelled_job(job)


def _visit_or_cancelled(client: GateClient, run: RunRef, query: JobQuery) -> tuple[ChainResult | None, bool]:
    untrusted = _untrusted(run)
    if untrusted is not None:
        walkable = untrusted.rule == RULE_PREVIOUS_RUN_NOT_FINISHED and run.status in ACTIVE_RUN_STATUSES
        return untrusted, walkable
    jobs = list_jobs(client, run.run_id)
    labels = required_shard_labels(query.job_name, query.os_name)
    if labels is not None:
        return _visit_sharded(jobs, run, query, labels)
    return _visit_single(jobs, run, query)


def _walk_runs(
    client: GateClient, runs: Sequence[RunRef], query: JobQuery, walk_cancelled: bool
) -> tuple[ChainResult, bool]:
    walked_cancelled = False
    first_cancelled: ChainResult | None = None
    for run in runs[:MAX_CHAIN_HOPS]:
        result, cancelled = _visit_or_cancelled(client, run, query)
        if walk_cancelled and cancelled:
            walked_cancelled = True
            first_cancelled = first_cancelled or result
            continue
        if result is not None:
            return result, walked_cancelled
    if len(runs) > MAX_CHAIN_HOPS:
        return (
            ChainResult(None, RULE_CHAIN_TOO_LONG, f"the newest {MAX_CHAIN_HOPS} runs were all skipped"),
            walked_cancelled,
        )
    if first_cancelled is not None:
        return first_cancelled, True
    return ChainResult(None, RULE_PREVIOUS_RUN_MISSING, "only gate-skipped runs on the branch"), False


def find_real_success_for_merge_chain(
    client: GateClient, query: JobQuery, start_shas: Collection[str]
) -> tuple[ChainResult, bool]:
    runs = list_earlier_runs(client, query.workflow_file, query.branch, query.run_number)
    if not runs:
        return ChainResult(None, RULE_PREVIOUS_RUN_MISSING, "no earlier run of this workflow on the branch"), False
    if runs[0].head_sha not in set(start_shas) | {query.target_sha}:
        return ChainResult(None, RULE_PREVIOUS_RUN_MISSING, f"run {runs[0].run_number} is on another commit"), False
    return _walk_runs(client, runs, query, True)
