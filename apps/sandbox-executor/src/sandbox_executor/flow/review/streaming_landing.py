from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sandbox_executor.flow.github.stage5_test_failure import _RERUN_COMMAND, check_log_failures
from sandbox_executor.flow.review import local_tests
from sandbox_executor.flow.review.consolidated_verification import (
    _TARGETED_STEP,
    _ConsolidatedTreeVerdict,
    _failed_lint,
    _frozen_env,
    _short_summary_env,
)
from sandbox_executor.flow.review.streaming_drops import _DroppedPatch
from sandbox_executor.flow.review.streaming_patches import _try_apply_patch
from sandbox_executor.git import run_git
from sandbox_executor.resolver_result import bounded_output_tail

if TYPE_CHECKING:
    from sandbox_executor.flow.context import FlowContext

_CombinedVerifier = Callable[[str, tuple[str, ...]], _ConsolidatedTreeVerdict]
_ALREADY_FAILING_REASON = "already failing before the round"
_COLLECT_ERROR_RE = re.compile(r"ERROR collecting (.+?)(?:\s+_|$)")
_NOT_FOUND_FILE_RE = re.compile(r"^ERROR:\s+file or directory not found:\s+(.+?)\s*$")
_NOT_FOUND_ID_RE = re.compile(r"^ERROR:\s+not found:\s+(.+?)\s*$")
_NO_TESTS_RAN_RE = re.compile(r"\bno tests ran\b|\bcollected 0 items\b", re.IGNORECASE)
_COLLECT_TIMEOUT_CAP_SECONDS = 60.0
_PYTEST_COLLECT_ERROR_EXIT = 2
_PYTEST_USAGE_ERROR_EXIT = 4
_PYTEST_NO_TESTS_EXIT = 5


@dataclass(frozen=True)
class _CollectionResult:
    collected: frozenset[str] = frozenset()
    errored_files: frozenset[str] = frozenset()
    unreadable_files: frozenset[str] = frozenset()
    unattributed_unreadable: bool = False
    collection_error_output: str = ""


def _reconcile_unlanded_patches(
    input_keys: Sequence[str],
    landed_keys: Sequence[str],
    existing_drops: Sequence[_DroppedPatch],
    finding_ids_by_key: Mapping[str, tuple[str, ...]],
    fallback: tuple[str, str],
) -> list[_DroppedPatch]:
    fallback_reason, fallback_detail = fallback
    skip = set(landed_keys) | {drop.issue_key for drop in existing_drops}
    reconciled = list(existing_drops)
    for key in input_keys:
        if key not in skip:
            reconciled.append(_DroppedPatch(key, finding_ids_by_key.get(key, ()), fallback_reason, fallback_detail))
            skip.add(key)
    return reconciled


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


def _tree_run_context(worktree: str) -> tuple[str, dict[str, str]]:
    root = os.path.realpath(worktree)
    return root, _short_summary_env(_frozen_env(root))


def _match_requested_file(path: str, normalized: set[str]) -> str | None:
    clean = path.strip().replace("\\", "/").removeprefix("./")
    if clean in normalized:
        return clean
    matches = [req for req in normalized if req.endswith(f"/{clean}")]
    return matches[0] if len(matches) == 1 else None


def _record_collection_line(
    line: str, normalized: set[str], sets: tuple[set[str], set[str], set[str], set[str]]
) -> bool:
    collected, collected_files, errored, not_found = sets
    if "::" in line and not line.startswith(("ERROR", "FAILED", "WARNING")):
        file_part, node_part = line.split("::", 1)
        matched = _match_requested_file(file_part, normalized)
        if matched is not None and node_part and not node_part[0].isspace():
            collected.add(f"{matched}::{node_part}")
            collected_files.add(matched)
        return False
    if (match := _COLLECT_ERROR_RE.search(line)) is not None:
        matched = _match_requested_file(match.group(1), normalized)
        if matched is None:
            return True
        errored.add(matched)
        return False
    if (match := _NOT_FOUND_FILE_RE.match(line)) is not None:
        matched = _match_requested_file(match.group(1), normalized)
        if matched is not None:
            not_found.add(matched)
    return False


def _parse_collection_output(output: str, normalized: set[str]) -> tuple[set[str], set[str], set[str], set[str], bool]:
    sets: tuple[set[str], set[str], set[str], set[str]] = (set(), set(), set(), set())
    unattributed = False
    for raw in output.splitlines():
        unattributed = _record_collection_line(raw.strip(), normalized, sets) or unattributed
    return (*sets, unattributed)


def _collect_test_ids(worktree: str, files: Sequence[str], extra_args: Sequence[str] = ()) -> _CollectionResult:
    normalized = {f.replace("\\", "/").removeprefix("./") for f in files}
    root, env = _tree_run_context(worktree)
    timeout = min(float(local_tests.configured_timeout()), _COLLECT_TIMEOUT_CAP_SECONDS)
    cmd = [*_RERUN_COMMAND, "--collect-only", "--verbosity=-1", *extra_args, *files]
    try:
        result = subprocess.run(cmd, cwd=root, env=env, capture_output=True, text=True, check=False, timeout=timeout)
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


def _has_unclosed_bracket(node_id: str) -> bool:
    return "[" in node_id and node_id.count("[") > node_id.count("]")


def _resolve_candidate_id(tid: str, rel: str, norm: str, collection: _CollectionResult) -> list[str]:
    unreadable = (
        collection.unattributed_unreadable or rel in collection.unreadable_files or rel in collection.errored_files
    )
    if _has_unclosed_bracket(norm):
        return [norm.split("[", 1)[0]] if unreadable else sorted(c for c in collection.collected if c.startswith(norm))
    matched = (
        unreadable
        or norm in collection.collected
        or any(c.startswith((f"{norm}::", f"{norm}[")) for c in collection.collected)
    )
    return [tid] if matched else []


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
    collection = _collect_test_ids(worktree, files)
    resolved = [item for tid, rel, norm in candidates for item in _resolve_candidate_id(tid, rel, norm, collection)]
    return tuple(dict.fromkeys(resolved)), collection


def _existing_test_ids_in_tree(worktree: str, test_ids: Sequence[str]) -> tuple[str, ...]:
    resolved, _collection = _resolve_extra_ids(worktree, test_ids)
    return resolved


def _test_id_exists_in_tree(worktree: str, test_id: str) -> bool:
    rel = test_id.split("::", 1)[0].strip().replace("\\", "/").removeprefix("./")
    if not rel or not os.path.isfile(os.path.join(os.path.realpath(worktree), rel)):
        return False
    resolved, _collection = _resolve_extra_ids(worktree, (test_id,))
    return bool(resolved)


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


def _run_extra_ids(worktree: str, existing: tuple[str, ...]) -> tuple[str, float] | None:
    root, env = _tree_run_context(worktree)
    rerun = local_tests.run_failing_ids(existing, env, root)
    elapsed = rerun.seconds or 0.0
    if not rerun.passed and rerun.ran:
        missing = _not_found_rerun_ids(rerun.output, root)
        if missing:
            remaining = tuple(tid for tid in existing if not _matches_not_found(tid, missing))
            if not remaining:
                return None
            if len(remaining) < len(existing):
                rerun = local_tests.run_failing_ids(remaining, env, root)
                elapsed += rerun.seconds or 0.0
    if rerun.ran and rerun.passed and not _NO_TESTS_RAN_RE.search(rerun.output):
        return None
    detail = bounded_output_tail(rerun.output) if rerun.output else "extra test rerun ran no tests"
    return detail, elapsed


def _merge_extra_rerun(
    verdict: _ConsolidatedTreeVerdict, extra_tail: str, extra_seconds: float
) -> _ConsolidatedTreeVerdict:
    tail = extra_tail if verdict.tests_passed else bounded_output_tail(f"{verdict.output_tail}\n{extra_tail}".strip())
    step = _TARGETED_STEP if verdict.tests_passed else (verdict.step or _TARGETED_STEP)
    mode = verdict.test_mode or "targeted"
    return _ConsolidatedTreeVerdict(
        verdict.lint_passed, False, step, tail, True, mode, (verdict.test_seconds or 0.0) + extra_seconds
    )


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
    extra_failure = _run_extra_ids(worktree, existing)
    if extra_failure is None:
        return verdict
    return _merge_extra_rerun(verdict, extra_failure[0], extra_failure[1])


class _CombinedTreeVerifier:
    def __init__(self, target_branch: str, finding_paths_by_key: Mapping[str, tuple[str, ...]]) -> None:
        self.target_branch = target_branch
        self.finding_paths_by_key = dict(finding_paths_by_key)
        self.named = sorted({path for paths in self.finding_paths_by_key.values() for path in paths})

    def __call__(self, worktree: str, extra_ids: tuple[str, ...]) -> _ConsolidatedTreeVerdict:
        changed = sorted(local_tests.changed_paths_since_merge_base(worktree, self.target_branch) or ())
        return _measure_lint_and_targeted(
            lambda tree: local_tests.run_measurement(tree, targeted=(changed, self.named)),
            worktree,
            extra_ids=extra_ids,
        )


def _combined_tree_verifier(context: FlowContext, issues: Sequence[Any]) -> _CombinedVerifier:
    by_key = {issue.issue_key: tuple(sorted({row.path for row in issue.findings if row.path})) for issue in issues}
    target_branch = str(context.intent_data.get("target_branch") or "main")
    return _CombinedTreeVerifier(target_branch, by_key)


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
