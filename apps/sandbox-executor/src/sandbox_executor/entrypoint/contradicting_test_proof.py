from __future__ import annotations

import logging
import subprocess
from collections.abc import Iterable, Sequence

from sandbox_executor.entrypoint.base_snapshot import RerunResult
from sandbox_executor.entrypoint.review_loop_commit_status import parse_porcelain_z_paths
from sandbox_executor.entrypoint.test_failure_classify import (
    BaseSnapshot,
    _merge_base,
    base_check_of,
    file_of_test_node,
)
from sandbox_executor.env_resolve import env_value
from sandbox_executor.git import run_git
from sandbox_executor.out_of_touch_set_evidence import (
    collect_requests,
    is_test_file_path,
    is_unchanged_since,
    remove_contradicting_test_proof,
    write_contradicting_test_proof,
)
from sandbox_executor.review_report_dispositions import FindingDisposition
from sandbox_executor.touch_set import TouchSet, out_of_set_files

logger = logging.getLogger(__name__)

MAX_PROVEN_FILES = 5
_TESTS_FAILED = 1
_RUN_INTERRUPTED = 2


def _named_files(
    repo_dir: str, touch_set: TouchSet, dispositions: Iterable[FindingDisposition], failed_tests: Iterable[str]
) -> list[str]:
    request = collect_requests(dispositions)
    status = run_git(["status", "--porcelain", "-z", "--untracked-files=all"], cwd=repo_dir, check=False)
    # why: a file that cannot be imported is reported by its path alone, without the id of a test.
    named = [*(file_of_test_node(test) or test for test in failed_tests), *(request.paths if request else ())]
    refused = out_of_set_files(touch_set, [*named, *parse_porcelain_z_paths(status.stdout or "")])
    return [path for path in dict.fromkeys(refused) if is_test_file_path(path)]


def _ran_a_test(run: RerunResult) -> bool:
    records = run.records
    return records is not None and records.readable and not records.ended_early and records.tests > records.skipped


def _cannot_be_collected(run: RerunResult) -> bool:
    records = run.records
    if run.exit_code != _RUN_INTERRUPTED or records is None or not records.readable or not records.records:
        return False
    return all(record.outcome == "error" and record.phase == "collect" for record in records.records)


def _passes_on_main_and_fails_at_head(repo_dir: str, target_branch: str, head_sha: str, path: str) -> bool:
    on_main = BaseSnapshot(repo_dir, target_branch, records=True)((path,))
    if base_check_of(on_main) != "passed" or not _ran_a_test(on_main):
        return False
    # why: the merge base of HEAD and its own commit is that commit, so this measures the committed branch head.
    at_head = BaseSnapshot(repo_dir, head_sha, records=True)((path,))
    if not at_head.ran:
        return False
    # why: the file passed on main, so an error in its import, set-up or teardown comes from the branch as well.
    return _cannot_be_collected(at_head) or (at_head.exit_code == _TESTS_FAILED and _ran_a_test(at_head))


def _prove(repo_dir: str, iteration: int, candidates: Sequence[str]) -> None:
    target_branch = env_value("HOLON_TARGET_BRANCH") or "main"
    merge_base = _merge_base(repo_dir, target_branch)
    head = run_git(["rev-parse", "HEAD"], cwd=repo_dir, check=False)
    head_sha = head.stdout.strip()
    if merge_base is None or head.returncode != 0 or not head_sha:
        return
    unchanged = [path for path in candidates if is_unchanged_since(repo_dir, merge_base, path)][:MAX_PROVEN_FILES]
    proven = [path for path in unchanged if _passes_on_main_and_fails_at_head(repo_dir, target_branch, head_sha, path)]
    if proven:
        logger.info("Resolver: %s pass(es) on main and fail(s) with the branch.", ", ".join(proven))
        write_contradicting_test_proof(repo_dir, iteration, head_sha, proven)


def record_contradicting_tests(
    repo_dir: str,
    iteration: int,
    touch_set_paths: Sequence[str],
    dispositions: Iterable[FindingDisposition],
    failed_tests: Iterable[str],
) -> None:
    try:
        # why: only the runs below may prove a file, so whatever the agent left at this path is dropped first.
        remove_contradicting_test_proof(repo_dir)
        touch_set = TouchSet.from_row(list(touch_set_paths))
        if touch_set is None or not touch_set.entries:
            return
        if candidates := _named_files(repo_dir, touch_set, dispositions, failed_tests):
            _prove(repo_dir, iteration, candidates)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Resolver: contradicting tests could not be measured (%s).", type(exc).__name__)
