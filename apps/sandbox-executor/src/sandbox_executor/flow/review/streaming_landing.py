from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from sandbox_executor.flow.github.stage5_test_failure import (
    _MAX_RECORDED_IDS,
    _RERUN_COMMAND,
    _UNIT_TEST_MARKER_SELECTION,
    check_log_failures,
)
from sandbox_executor.flow.review import local_tests
from sandbox_executor.flow.review.consolidated_verification import (
    _TARGETED_STEP,
    _ConsolidatedTreeVerdict,
    _failed_lint,
    _frozen_env,
    _short_summary_env,
    _unmeasured_fix_refusal,
)
from sandbox_executor.flow.review.streaming_drops import _DroppedPatch
from sandbox_executor.flow.review.streaming_patches import _parse_collection_output, _try_apply_patch
from sandbox_executor.flow.review.targeted_local_tests import _measured_fix
from sandbox_executor.flow.review.whole_tree_landing import _join_whole_tree_verdict
from sandbox_executor.git import run_git
from sandbox_executor.resolver_result import bounded_output_tail

if TYPE_CHECKING:
    from sandbox_executor.flow.context import FlowContext

_CombinedVerifier = Callable[[str, tuple[str, ...]], _ConsolidatedTreeVerdict]
_ALREADY_FAILING_REASON = "already failing before the round"
_PYTEST_FAILED_COUNT_RE = re.compile(r"\b(\d+)\s+failed\b")
_PYTEST_ERROR_COUNT_RE = re.compile(r"\b(\d+)\s+errors?\b")
_NOT_FOUND_ID_RE = re.compile(r"^ERROR:\s+not found:\s+(.+?)\s*$")
_NO_TESTS_RAN_RE = re.compile(r"\bno tests ran\b|\bcollected 0 items\b", re.IGNORECASE)
_COLLECT_TIMEOUT_CAP_SECONDS = 60.0
_PYTEST_COLLECT_ERROR_EXIT = 2
_PYTEST_USAGE_ERROR_EXIT = 4
_PYTEST_NO_TESTS_EXIT = 5


@dataclass(frozen=True)
class _JoinedRunsVerdict(_ConsolidatedTreeVerdict):
    ids_incomplete: bool = False


@dataclass(frozen=True)
class _CollectionResult:
    collected: frozenset[str] = frozenset()
    errored_files: frozenset[str] = frozenset()
    unreadable_files: frozenset[str] = frozenset()
    unattributed_unreadable: bool = False
    collection_error_output: str = ""


def _is_lint_verdict(verdict: _ConsolidatedTreeVerdict) -> bool:
    return not verdict.lint_passed and "lint" in (verdict.step or "").lower()


def _verdict_lint_failed(verdict: _ConsolidatedTreeVerdict) -> bool:
    if _is_lint_verdict(verdict):
        return True
    if not verdict.lint_passed and verdict.tests_passed:
        return True
    return not verdict.lint_passed and bool(verdict.test_mode)


def _failed_test_ids(verdict: _ConsolidatedTreeVerdict) -> tuple[str, ...]:
    if verdict.tests_passed or _is_lint_verdict(verdict):
        return ()
    return check_log_failures(verdict.output_tail or "")[0]


def _has_unreadable_test_failure(verdict: _ConsolidatedTreeVerdict) -> bool:
    return not verdict.tests_passed and not _is_lint_verdict(verdict) and not _failed_test_ids(verdict)


def _reported_failure_count(output: str) -> int:
    for line in reversed(output.splitlines()):
        failed = _PYTEST_FAILED_COUNT_RE.search(line)
        errored = _PYTEST_ERROR_COUNT_RE.search(line)
        if failed or errored:
            return (int(failed.group(1)) if failed else 0) + (int(errored.group(1)) if errored else 0)
    return 0


def _output_ids_incomplete(output: str) -> bool:
    ids = check_log_failures(output)[0]
    if not ids or len(ids) >= _MAX_RECORDED_IDS:
        return True
    reported = _reported_failure_count(output)
    return reported > len(ids) or (output.startswith("…") and reported == 0)


def _failing_ids_incomplete(verdict: _ConsolidatedTreeVerdict) -> bool:
    if verdict.tests_passed or _is_lint_verdict(verdict):
        return False
    if isinstance(verdict, _JoinedRunsVerdict):
        return verdict.ids_incomplete
    return _output_ids_incomplete(verdict.output_tail or "")


def _tree_run_context(worktree: str) -> tuple[str, dict[str, str]]:
    root = os.path.realpath(worktree)
    return root, _short_summary_env(_frozen_env(root))


def _collect_test_ids(worktree: str, files: Sequence[str], extra_args: Sequence[str] = ()) -> _CollectionResult:
    normalized = {f.replace("\\", "/").removeprefix("./") for f in files}
    root, env = _tree_run_context(worktree)
    timeout = min(float(local_tests.configured_timeout()), _COLLECT_TIMEOUT_CAP_SECONDS)
    cmd = [*_RERUN_COMMAND, "--collect-only", "--verbosity=-1", *extra_args, *files]
    try:
        result = local_tests.run_in_process_group(cmd, root, timeout, env)
    except (subprocess.TimeoutExpired, OSError):
        return _CollectionResult(unattributed_unreadable=True)
    output = f"{result.stdout}\n{result.stderr}"
    collected, collected_files, errored, not_found, unattributed_error = _parse_collection_output(output, normalized)
    if errored or unattributed_error or result.returncode == _PYTEST_COLLECT_ERROR_EXIT:
        err_out = bounded_output_tail(output.strip())
        return _CollectionResult(
            frozenset(collected), frozenset(errored), frozenset(), unattributed_error or not errored, err_out
        )
    if result.returncode == _PYTEST_NO_TESTS_EXIT:
        return _CollectionResult(frozenset(collected))
    if result.returncode == _PYTEST_USAGE_ERROR_EXIT and not_found:
        unreadable = normalized - not_found - collected_files
        return _CollectionResult(frozenset(collected), frozenset(), frozenset(unreadable), False)
    if result.returncode == 0:
        unreadable = normalized - collected_files
        return _CollectionResult(frozenset(collected), frozenset(), frozenset(unreadable), False)
    return _CollectionResult(frozenset(collected), unattributed_unreadable=True)


def _collect_unit_test_ids(worktree: str, files: Sequence[str]) -> _CollectionResult:
    collection = _collect_test_ids(worktree, files, _UNIT_TEST_MARKER_SELECTION)
    if not collection.unreadable_files:
        return collection
    # why: a file whose tests are all deselected lists no id either; the listing without markers tells the two apart.
    unmarked = _collect_test_ids(worktree, sorted(collection.unreadable_files))
    deselected = {test_id.split("::", 1)[0] for test_id in unmarked.collected}
    return replace(collection, unreadable_files=collection.unreadable_files - deselected)


def _has_unclosed_bracket(node_id: str) -> bool:
    return "[" in node_id and node_id.count("[") > node_id.count("]")


def _resolve_candidate_id(tid: str, rel: str, norm: str, collection: _CollectionResult) -> list[str]:
    unreadable = (
        collection.unattributed_unreadable or rel in collection.unreadable_files or rel in collection.errored_files
    )
    if _has_unclosed_bracket(norm):
        return [norm.split("[", 1)[0]] if unreadable else sorted(c for c in collection.collected if c.startswith(norm))
    if unreadable or norm in collection.collected:
        return [tid]
    # why: running the file or test by its bare name would also start the tests that the marker selection leaves out.
    return sorted(c for c in collection.collected if c.startswith((f"{norm}::", f"{norm}[")))


def _resolve_extra_ids(worktree: str, test_ids: Sequence[str]) -> tuple[tuple[str, ...], _CollectionResult]:
    root = os.path.realpath(worktree)
    candidates: list[tuple[str, str, str]] = []
    for tid in sorted(set(test_ids)):
        rel = tid.split("::", 1)[0].strip().replace("\\", "/").removeprefix("./")
        if rel and os.path.isfile(os.path.join(root, rel)):
            candidates.append((tid, rel, tid.strip().replace("\\", "/").removeprefix("./")))
    files = list(dict.fromkeys(rel for _, rel, _ in candidates))
    if not files:
        return (), _CollectionResult()
    collection = _collect_unit_test_ids(worktree, files)
    resolved = [item for tid, rel, norm in candidates for item in _resolve_candidate_id(tid, rel, norm, collection)]
    return tuple(dict.fromkeys(resolved)), collection


def _not_found_rerun_ids(output: str, root: str) -> frozenset[str]:
    prefix = root.replace("\\", "/").rstrip("/") + "/"
    missing: set[str] = set()
    for raw in output.splitlines():
        if (match := _NOT_FOUND_ID_RE.match(raw.strip())) is not None:
            path = match.group(1).strip().replace("\\", "/")
            if path.startswith(prefix):
                path = path[len(prefix) :]
            missing.add(path.removeprefix("./"))
    return frozenset(missing)


def _matches_not_found(test_id: str, missing: frozenset[str]) -> bool:
    norm = test_id.strip().replace("\\", "/").removeprefix("./")
    return norm in missing or any(nf.endswith(f"/{norm}") for nf in missing)


def _run_extra_ids(worktree: str, existing: tuple[str, ...], collection: _CollectionResult) -> tuple[str, float] | None:
    root, env = _tree_run_context(worktree)
    unreadable = collection.unattributed_unreadable or bool(collection.unreadable_files)
    markers = _UNIT_TEST_MARKER_SELECTION if unreadable else ()
    rerun = local_tests.run_failing_ids((*markers, *existing), env, root)
    elapsed = rerun.seconds or 0.0
    if not rerun.passed and rerun.ran:
        missing = _not_found_rerun_ids(rerun.output, root)
        remaining = tuple(tid for tid in existing if not _matches_not_found(tid, missing))
        if not remaining:
            return None
        if len(remaining) < len(existing):
            rerun = local_tests.run_failing_ids((*markers, *remaining), env, root)
            elapsed += rerun.seconds or 0.0
    if rerun.ran and rerun.passed and not _NO_TESTS_RAN_RE.search(rerun.output):
        return "", elapsed
    return bounded_output_tail(rerun.output) or "extra test rerun ran no tests", elapsed


def _merge_extra_rerun(
    verdict: _ConsolidatedTreeVerdict, extra_tail: str, extra_seconds: float
) -> _ConsolidatedTreeVerdict:
    mode = verdict.test_mode or "targeted"
    seconds = (verdict.test_seconds or 0.0) + extra_seconds
    if not extra_tail:
        if verdict.tests_measured:
            return verdict
        # why: the selection held no test, yet the rerun of earlier failures ran and passed on this tree.
        return _JoinedRunsVerdict(verdict.lint_passed, True, verdict.step, verdict.output_tail, True, mode, seconds)
    runs = [extra_tail] if verdict.tests_passed else [verdict.output_tail, extra_tail]
    tail = bounded_output_tail("\n".join(runs).strip())
    named = {test_id for run in runs for test_id in check_log_failures(run)[0]}
    # why: the joined text ends with the count of the last run only, so each run is judged before the join.
    incomplete = any(map(_output_ids_incomplete, runs)) or not named <= set(check_log_failures(tail)[0])
    step = _TARGETED_STEP if verdict.tests_passed else (verdict.step or _TARGETED_STEP)
    return _JoinedRunsVerdict(verdict.lint_passed, False, step, tail, True, mode, seconds, incomplete)


def _measure_lint_and_targeted(
    measure: Callable[[str], Any],
    worktree: str,
    extra_ids: Sequence[str] = (),
) -> _ConsolidatedTreeVerdict:
    lint_failed = _failed_lint(worktree)
    measurement = measure(worktree)
    mode = measurement.mode or "targeted"
    tests_failed = measurement.exit_code != 0 or (measurement.rate is not None and measurement.rate < 1.0)
    if tests_failed:
        detail = bounded_output_tail(measurement.run_error or measurement.output_excerpt or "")
        verdict = _ConsolidatedTreeVerdict(
            lint_failed is None, False, _TARGETED_STEP, detail, True, mode, measurement.seconds
        )
    elif lint_failed is not None:
        measured = measurement.rate is not None
        verdict = _ConsolidatedTreeVerdict(
            False, True, lint_failed.step, lint_failed.output_tail, measured, mode, measurement.seconds
        )
    else:
        verdict = _ConsolidatedTreeVerdict(
            True, True, tests_measured=measurement.rate is not None, test_mode=mode, test_seconds=measurement.seconds
        )
    if not extra_ids:
        return verdict
    existing, collection = _resolve_extra_ids(worktree, extra_ids)
    if collection.collection_error_output:
        return _merge_extra_rerun(verdict, collection.collection_error_output, 0.0)
    if not existing:
        return verdict
    extra_run = _run_extra_ids(worktree, existing, collection)
    return verdict if extra_run is None else _merge_extra_rerun(verdict, *extra_run)


class _CombinedTreeVerifier:
    def __init__(self, target_branch: str, named_by_key: Mapping[str, Sequence[str]]) -> None:
        self.target_branch = target_branch
        self.named_by_key = named_by_key
        self.named = sorted({path for paths in named_by_key.values() for path in paths})

    def __call__(self, worktree: str, extra_ids: tuple[str, ...]) -> _ConsolidatedTreeVerdict:
        changed = sorted(local_tests.changed_paths_since_merge_base(worktree, self.target_branch) or ())
        select = local_tests.select_targeted_tests
        verdict = _measure_lint_and_targeted(
            lambda tree: _measured_fix(local_tests.run_measurement, select, tree, changed, self.named),
            worktree,
            extra_ids=extra_ids,
        )
        return _join_whole_tree_verdict(worktree, verdict, self.target_branch)


def _combined_tree_verifier(context: FlowContext, issues: Sequence[Any]) -> _CombinedVerifier:
    named_by_key = {issue.issue_key: [row.path for row in issue.findings if row.path] for issue in issues}
    target_branch = str(context.intent_data.get("target_branch") or "main")
    return _CombinedTreeVerifier(target_branch, named_by_key)


def _verdict_improved(previous: _ConsolidatedTreeVerdict, candidate: _ConsolidatedTreeVerdict) -> bool:
    if candidate.lint_passed and candidate.tests_passed:
        return True
    if _has_unreadable_test_failure(candidate):
        return False
    prev_lint, cand_lint = _verdict_lint_failed(previous), _verdict_lint_failed(candidate)
    if cand_lint and not prev_lint:
        return False
    prev_ids, cand_ids = set(_failed_test_ids(previous)), set(_failed_test_ids(candidate))
    return cand_ids <= prev_ids and ((prev_lint and not cand_lint) or (cand_ids < prev_ids))


def _restore_clean_snapshot(worktree: str, expected: str, snapshot: str) -> None:
    run_git(["reset", "--hard", expected], cwd=worktree)
    run_git(["read-tree", "--reset", "-u", snapshot], cwd=worktree)
    run_git(["clean", "-fd"], cwd=worktree, check=False)


def _refuse_unmeasured_landing(
    ctx: Any,
    landed: tuple[str, tuple[str, ...], tuple[_DroppedPatch, ...], str | None, _ConsolidatedTreeVerdict | None],
    measured: bool,
    first_failure: str,
) -> tuple[str, tuple[str, ...], tuple[_DroppedPatch, ...], str | None, _ConsolidatedTreeVerdict | None]:
    _sha, keys, drops, _error, verdict = landed
    if verdict is None or (measured and verdict.tests_measured):
        return landed
    refusal = _unmeasured_fix_refusal(ctx.worktree)
    if not refusal:
        return landed
    refused = (
        _DroppedPatch(key, ctx.finding_ids_by_key.get(key, ()), "failed_verification", refusal, check=_TARGETED_STEP)
        for key in keys
    )
    return ctx.expected, (), (*drops, *refused), f"{refusal}: {first_failure}", None


def _build_subset_snapshot(
    worktree: str,
    expected: str,
    patches: Sequence[tuple[str, str]],
    finding_ids_by_key: Mapping[str, tuple[str, ...]],
) -> tuple[str, list[tuple[str, str]], list[_DroppedPatch]]:
    run_git(["reset", "--hard", expected], cwd=worktree)
    run_git(["clean", "-fd"], cwd=worktree, check=False)
    snapshot = run_git(["rev-parse", "HEAD^{tree}"], cwd=worktree).stdout.strip()
    kept: list[tuple[str, str]] = []
    drops: list[_DroppedPatch] = []
    for key, text in patches:
        new_snapshot, paths = _try_apply_patch(worktree, text, snapshot)
        if new_snapshot is None:
            drops.append(_DroppedPatch(key, finding_ids_by_key.get(key, ()), "conflict", ", ".join(paths), paths=paths))
            continue
        snapshot = new_snapshot
        kept.append((key, text))
    return snapshot, kept, drops
