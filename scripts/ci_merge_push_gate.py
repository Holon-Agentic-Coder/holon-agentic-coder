# why: standard library only and Python 3.9 syntax, so the gate runs on the runner's own python3.
from __future__ import annotations

import posixpath
import urllib.error
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass

from scripts.ci_bookkeeping_api import (
    CommitRef,
    GateClient,
    GateContext,
    commit_ref,
    list_jobs,
    list_push_runs,
    merge_base,
    tree_entries,
)
from scripts.ci_bookkeeping_chain import (
    FULL_RUN_STEP,
    NOT_SUCCESSFUL,
    REAL_SUCCESS,
    Decision,
    JobQuery,
    MergeChain,
    classify_job,
    find_merge_chain,
    find_real_success_for_merge_chain,
    match_job,
    match_rollup_job,
    verify_bookkeeping_chain,
)
from scripts.ci_bookkeeping_gate_job import required_shard_labels
from scripts.ci_merge_push_imports import related_pair
from scripts.ci_merge_push_relations import (
    filter_related_paths,
    find_unanalysable_path,
    load_imports_for_entries,
    resolve_side_entries,
)

HYGIENE_JOB = "hygiene"
HYGIENE_WORKFLOW = "test-hygiene.yml"
# why: one pool, because tests under apps/ import scripts.*.
RELATED_ROOTS = ("apps", "scripts")
# why: these files change how every job installs, configures or runs the code, so one couples with any other change.
CONFIG_FILES = ("pyproject.toml", "uv.lock", "Makefile", ".python-version")
CONFIG_DIRECTORY = ".github/workflows"
MAX_BASE_RUNS = 5
SYMLINK_MODE = "120000"

RULE_HYGIENE_NEVER_SKIPPED = "merge-push-hygiene-never-skipped"
RULE_NOT_TWO_PARENTS = "merge-push-not-two-parents"
RULE_FIRST_PARENT_NOT_PREVIOUS_HEAD = "merge-push-first-parent-not-previous-head"
RULE_INCOMPLETE_EVENT = "merge-push-incomplete-event"
RULE_BASE_RUN_MISSING = "merge-push-base-run-missing"
RULE_BASE_RUN_NOT_FINISHED = "merge-push-base-run-not-finished"
RULE_BASE_RUN_NOT_SUCCESSFUL = "merge-push-base-run-not-successful"
RULE_BASE_RUN_UNVERIFIED = "merge-push-base-run-unverified"
RULE_NO_MERGE_BASE = "merge-push-no-merge-base"
RULE_TREE_TRUNCATED = "merge-push-tree-truncated"
RULE_CONFLICT_RESOLUTION = "merge-push-conflict-resolution"
RULE_OVERLAPPING_CHANGE = "merge-push-overlapping-change"
RULE_CONFIG_CHANGE = "merge-push-config-change"
RULE_UNANALYSABLE_CHANGE = "merge-push-unanalysable-change"
RULE_SCAN_TOO_LARGE = "merge-push-scan-too-large"
RULE_RELATED_CHANGE = "merge-push-related-change"
RULE_API_ERROR = "merge-push-api-error"
RULE_CLEAN_MAIN_MERGE = "merge-push-clean-main-merge"
MERGE_PUSH_RUN_RULES = (
    RULE_HYGIENE_NEVER_SKIPPED,
    RULE_NOT_TWO_PARENTS,
    RULE_FIRST_PARENT_NOT_PREVIOUS_HEAD,
    RULE_INCOMPLETE_EVENT,
    RULE_BASE_RUN_MISSING,
    RULE_BASE_RUN_NOT_FINISHED,
    RULE_BASE_RUN_NOT_SUCCESSFUL,
    RULE_BASE_RUN_UNVERIFIED,
    RULE_NO_MERGE_BASE,
    RULE_TREE_TRUNCATED,
    RULE_CONFLICT_RESOLUTION,
    RULE_OVERLAPPING_CHANGE,
    RULE_CONFIG_CHANGE,
    RULE_UNANALYSABLE_CHANGE,
    RULE_SCAN_TOO_LARGE,
    RULE_RELATED_CHANGE,
    RULE_API_ERROR,
)
MERGE_PUSH_SKIP_RULES = (RULE_CLEAN_MAIN_MERGE,)

# why: CONFLICT never equals a real (mode, type, sha) entry or an absent path, so a conflict never matches the head.
Entry = tuple[str, str, str]
CONFLICT = ("", "conflict", "")


# why: the gate passes its own rules in, so this module never imports the gate.
@dataclass(frozen=True)
class GateRules:
    diff_rule: Callable[[GateClient, str, str], tuple[Decision | None, int]]
    is_bookkeeping_path: Callable[[str], bool]


@dataclass(frozen=True)
class MergeTrees:
    base: Mapping[str, Entry]
    previous: Mapping[str, Entry]
    merged_in: Mapping[str, Entry]
    merged: Mapping[str, Entry]


def expected_entry(base: Entry | None, previous: Entry | None, merged_in: Entry | None) -> Entry | None:
    if previous == base:
        return merged_in
    if merged_in in (base, previous):
        return previous
    return CONFLICT


def conflict_path(trees: MergeTrees) -> str | None:
    paths = set(trees.base) | set(trees.previous) | set(trees.merged_in) | set(trees.merged)
    for path in sorted(paths):
        expected = expected_entry(trees.base.get(path), trees.previous.get(path), trees.merged_in.get(path))
        if expected == CONFLICT or expected != trees.merged.get(path):
            return path
    return None


def overlap(pr_paths: Iterable[str], base_paths: Iterable[str]) -> str | None:
    pr_set, base_set = set(pr_paths), set(base_paths)
    shared = sorted(pr_set & base_set)
    if shared:
        return shared[0]
    directories = sorted({posixpath.dirname(path) for path in pr_set} & {posixpath.dirname(path) for path in base_set})
    return f"{directories[0] or '.'}/" if directories else None


def is_config_path(path: str) -> bool:
    parts = path.split("/")
    app_project = len(parts) == 3 and parts[0] == "apps" and parts[2] == "pyproject.toml"
    return path in CONFIG_FILES or app_project or posixpath.dirname(path) == CONFIG_DIRECTORY


def config_coupling(pr_paths: Sequence[str], base_paths: Sequence[str]) -> str | None:
    for own, other in ((pr_paths, base_paths), (base_paths, pr_paths)):
        found = next((path for path in own if is_config_path(path)), None)
        if found is not None and other:
            return found
    return None


# why: a coupling other than a direct import or a test name goes unseen here.
# why: the daily full runs and the flow's final-head CI check remain the backstop for it.
def _relation_check(trees: MergeTrees, pr: list[str], base: list[str], client: GateClient) -> Decision | None:
    pr_paths = filter_related_paths(pr, RELATED_ROOTS)
    base_paths = filter_related_paths(base, RELATED_ROOTS)
    if not pr_paths or not base_paths:
        return None
    entries = {
        **resolve_side_entries(pr_paths, trees.merged, trees.previous, trees.base),
        **resolve_side_entries(base_paths, trees.merged, trees.merged_in, trees.base),
    }
    odd = find_unanalysable_path(entries)
    if odd is not None:
        return Decision(False, RULE_UNANALYSABLE_CHANGE, odd)
    imports = load_imports_for_entries(entries, client, RULE_SCAN_TOO_LARGE, RULE_UNANALYSABLE_CHANGE)
    if isinstance(imports, Decision):
        return imports
    pair = related_pair(pr_paths, base_paths, imports)
    return Decision(False, RULE_RELATED_CHANGE, f"{pair[0]} and {pair[1]}") if pair else None


def _tree_rules(trees: MergeTrees, is_bookkeeping_path: Callable[[str], bool], client: GateClient) -> Decision | None:
    conflict = conflict_path(trees)
    if conflict is not None:
        return Decision(False, RULE_CONFLICT_RESOLUTION, conflict)
    # why: every flow pull request adds bookkeeping siblings in the same directories, which cannot change a test result.
    # why: the conflict rule and the hygiene job still check bookkeeping paths.
    pr_paths, base_paths = (
        sorted({path for path, _ in trees.base.items() ^ side.items() if not is_bookkeeping_path(path)})
        for side in (trees.previous, trees.merged_in)
    )
    shared = overlap(pr_paths, base_paths)
    if shared is not None:
        return Decision(False, RULE_OVERLAPPING_CHANGE, shared)
    config = config_coupling(pr_paths, base_paths)
    if config is not None:
        return Decision(False, RULE_CONFIG_CHANGE, config)
    return _relation_check(trees, pr_paths, base_paths, client)


def _merge_parents(context: GateContext, client: GateClient, found: MergeChain, rules: GateRules) -> Decision | None:
    pr_parent, merged_in = found.merge.parents
    if merged_in == context.before:
        return Decision(False, RULE_FIRST_PARENT_NOT_PREVIOUS_HEAD, f"first parent {pr_parent[:12]}")
    if (
        context.before not in (pr_parent, found.merge.sha, *found.post_shas)
        and verify_bookkeeping_chain(client, context.before, pr_parent, rules.diff_rule) is not None
    ):
        return Decision(False, RULE_FIRST_PARENT_NOT_PREVIOUS_HEAD, f"first parent {pr_parent[:12]}")
    if not context.base_ref:
        return Decision(False, RULE_INCOMPLETE_EVENT, "no base branch")
    return None


def _previous_head_check(
    context: GateContext, client: GateClient, found: MergeChain, rules: GateRules
) -> str | Decision:
    pr_parent = found.merge.parents[0]
    query = JobQuery(
        context.workflow_file, context.branch, context.job_name, context.os_name, context.run_number, pr_parent
    )
    start_shas = (context.before, pr_parent, found.merge.sha, *found.post_shas)
    chain, walked_cancelled = find_real_success_for_merge_chain(client, query, start_shas)
    if chain.real_sha is None:
        return Decision(False, chain.rule, chain.detail)
    if chain.real_sha != pr_parent:
        if walked_cancelled or found.post_shas:
            blocked = verify_bookkeeping_chain(client, chain.real_sha, pr_parent, rules.diff_rule)
        else:
            blocked = rules.diff_rule(client, chain.real_sha, pr_parent)[0]
        if blocked is not None:
            return blocked
    return chain.real_sha


def _required_base_jobs(context: GateContext, run_jobs: list[dict[str, object]]) -> list[dict[str, object]]:
    labels = required_shard_labels(context.job_name, context.os_name)
    matched = [
        match_job(run_jobs, context.job_name, label) for label in ((context.os_name,) if labels is None else labels)
    ]
    resolved = [entry for entry in matched if entry is not None]
    return resolved if len(resolved) == len(matched) else []


def _base_rollup_check(context: GateContext, run_jobs: list[dict[str, object]], where: str) -> Decision | None:
    if required_shard_labels(context.job_name, context.os_name) is None:
        return None
    rollup = match_rollup_job(run_jobs, context.job_name)
    if rollup is None:
        return Decision(False, RULE_BASE_RUN_MISSING, f"no single roll-up job in {where}")
    if rollup.get("status") != "completed":
        return Decision(False, RULE_BASE_RUN_NOT_FINISHED, f"{rollup.get('status') or 'unknown'} roll-up in {where}")
    if rollup.get("conclusion") != "success":
        outcome = rollup.get("conclusion") or "unknown"
        return Decision(False, RULE_BASE_RUN_NOT_SUCCESSFUL, f"{outcome} roll-up in {where}")
    return None


def _base_jobs_check(required: list[dict[str, object]], where: str) -> Decision | None:
    unfinished = next((job for job in required if job.get("status") != "completed"), None)
    if unfinished is not None:
        return Decision(False, RULE_BASE_RUN_NOT_FINISHED, f"{unfinished.get('status') or 'unknown'} in {where}")
    failed = next((job for job in required if classify_job(job) == NOT_SUCCESSFUL), None)
    if failed is not None:
        return Decision(False, RULE_BASE_RUN_NOT_SUCCESSFUL, f"{failed.get('conclusion') or 'unknown'} in {where}")
    kind = next((kind for kind in map(classify_job, required) if kind != REAL_SUCCESS), None)
    if kind is not None:
        return Decision(False, RULE_BASE_RUN_UNVERIFIED, f"{kind}, no successful '{FULL_RUN_STEP}' in {where}")
    return None


def _base_run_check(context: GateContext, client: GateClient, sha: str) -> Decision | None:
    runs = list_push_runs(client, context.workflow_file, context.base_ref, sha)[:MAX_BASE_RUNS]
    listed = ((run.run_number, list_jobs(client, run.run_id)) for run in runs)
    found = next((entry for entry in listed if match_job(entry[1], context.job_name, context.os_name)), None)
    if found is None:
        return Decision(False, RULE_BASE_RUN_MISSING, f"no single matching job on {sha[:12]}")
    where = f"run {found[0]} on {sha[:12]}"
    required = _required_base_jobs(context, found[1])
    if not required:
        return Decision(False, RULE_BASE_RUN_MISSING, f"missing shard job in {where}")
    return _base_jobs_check(required, where) or _base_rollup_check(context, found[1], where)


def _trees(client: GateClient, head: CommitRef) -> MergeTrees | Decision:
    previous, merged_in = head.parents
    found = merge_base(client, previous, merged_in)
    if found is None:
        return Decision(False, RULE_NO_MERGE_BASE, f"{previous[:12]}...{merged_in[:12]}")
    entries = []
    for tree_sha in (found.tree_sha, found.base_tree_sha, commit_ref(client, merged_in).tree_sha, head.tree_sha):
        tree = tree_entries(client, tree_sha)
        if tree.truncated:
            return Decision(False, RULE_TREE_TRUNCATED, f"tree {tree_sha[:12]}")
        entries.append(tree.entries)
    return MergeTrees(*entries)


def _evidence(context: GateContext, client: GateClient, found: MergeChain, rules: GateRules) -> Decision:
    merged_in = found.merge.parents[1]
    previous = _previous_head_check(context, client, found, rules)
    if isinstance(previous, Decision):
        return previous
    blocked = _base_run_check(context, client, merged_in)
    if blocked is not None:
        return blocked
    trees = _trees(client, found.merge)
    if isinstance(trees, Decision):
        return trees
    blocked = _tree_rules(trees, rules.is_bookkeeping_path, client)
    if blocked is not None:
        return blocked
    count = len({path for path, _ in trees.base.items() ^ trees.merged_in.items()})
    proof = f"real successes on {previous[:12]} and {merged_in[:12]}"
    return Decision(True, RULE_CLEAN_MAIN_MERGE, f"{count} base-side paths merged from {merged_in[:12]}; {proof}")


def decide_merge_push(context: GateContext, client: GateClient, rules: GateRules) -> Decision | None:
    # why: answered before any request, so a non-merge hygiene push also reports merge-push-hygiene-never-skipped.
    if context.job_name == HYGIENE_JOB or context.workflow_file == HYGIENE_WORKFLOW:
        return Decision(False, RULE_HYGIENE_NEVER_SKIPPED, context.job_name)
    found = find_merge_chain(client, context.head_sha, rules.diff_rule)
    if not isinstance(found, MergeChain):
        return found
    try:
        blocked = _merge_parents(context, client, found, rules)
        return _evidence(context, client, found, rules) if blocked is None else blocked
    except Exception as error:
        # why: an error's text may quote an API answer, so only its class name and HTTP status reach the log.
        status = f" {error.code}" if isinstance(error, urllib.error.HTTPError) else ""
        return Decision(False, RULE_API_ERROR, f"{type(error).__name__}{status}")
